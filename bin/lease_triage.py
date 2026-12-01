#!/usr/bin/env python3
"""
Funnel-first queue profiler, Step-0 PR/statement triage, and lease-ownership tracker
for 100%-compliant Left to Solve (`open-math-agents`) prover fleets.

Built from empirical lessons across 106 compliant PRs (4,240 pts in 16.6h):
  1. `profile`   : Audit problem supply by (kind, source, level) + recent upstream merge mix
                   so fleets never fly blind into empty slices or live-event hijacks (`weakBSD.*`).
  2. `check <id>`: Instant (<2s) REST-only Step-0 triage on a leased problem:
                   - Detects same-session redraws (`state/triaged_dead_ends.json`).
                   - Verifies `statements/<id>.lean` exists (auto-extracting from `upstream/main`
                     if local `main` lagged, or flagging `UNFORMALIZED` if still unmerged).
                   - Distinguishes blocking open PRs (`SELF_OPEN_PR`, active `Lease:` PRs, or
                     CI-passing PRs) from dead `Lease: none` / `@lefttosolve-merger[bot]` REJECTED PRs
                     that never merge — recovering solvable problems that naive `gh pr list` skips!
  3. `pull`      : Smart wrapper around `tools/oma.sh next` that automatically drops `--level solid`
                   on MathOverflow (diff 55+), records per-chat ownership (`state/lease_owners.json`),
                   and runs Step-0 `check` immediately.
  4. `mark-dead` : Record a triaged hopeless problem so redraws are released in <1s.
  5. `owners`    : Show or prune per-chat active lease ownership (`2 + 2 + 1` split).
"""
import argparse
import collections
import fcntl
import json
import os
import pathlib
import re
import subprocess
import sys
import time

ROOT_DIR = pathlib.Path(__file__).resolve().parent.parent


def load_dotenv(env_path: pathlib.Path) -> None:
    if not env_path.exists():
        return
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(
            k.strip(),
            v.strip().strip('"').strip("'").replace("$HOME", str(pathlib.Path.home())),
        )


load_dotenv(ROOT_DIR / ".env")


def _abs(val: str) -> str:
    p = pathlib.Path(val).expanduser()
    return str(p if p.is_absolute() else (ROOT_DIR / p).resolve())


OMA_REPO = _abs(os.environ.get("OMA_REPO", "~/open-math-agents"))
STATE_DIR = _abs(os.environ.get("HARNESS_STATE_DIR", "./state"))
UPSTREAM = os.environ.get("UPSTREAM_REPO", "lefttosolve2/open-math-agents")
HANDLE = os.environ.get("GITHUB_HANDLE", "")
DEAD_ENDS_FILE = os.path.join(STATE_DIR, "triaged_dead_ends.json")
OWNERS_FILE = os.path.join(STATE_DIR, "lease_owners.json")
DEAD_END_TTL_SEC = int(os.environ.get("DEAD_END_TTL_SEC", str(12 * 3600)))


def run(cmd, cwd=None, timeout=15):
    try:
        return subprocess.run(cmd, cwd=cwd, text=True, capture_output=True, check=False, timeout=timeout)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(cmd, 124, "", "timeout")


def _read_json_locked(path: str) -> dict:
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            fcntl.flock(f, fcntl.LOCK_SH)
            try:
                data = json.load(f)
                return data if isinstance(data, dict) else {}
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)
    except Exception:
        return {}


def _update_json_locked(path: str, mutator) -> dict:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    lock_path = path + ".lock"
    with open(lock_path, "w", encoding="utf-8") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            cur = {}
            if os.path.exists(path):
                try:
                    cur = json.load(open(path, encoding="utf-8"))
                    if not isinstance(cur, dict):
                        cur = {}
                except Exception:
                    cur = {}
            nxt = mutator(cur)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as wf:
                json.dump(nxt, wf, indent=2, sort_keys=True)
            os.replace(tmp, path)
            return nxt
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)


def gh_rest_json(endpoint: str, timeout: int = 12):
    r = run(["gh", "api", endpoint], timeout=timeout)
    if r.returncode != 0:
        return None, (r.stderr or r.stdout or "gh_err").strip()[:160]
    try:
        return json.loads(r.stdout), None
    except Exception:
        return None, "json_err"


def extract_lease_token(pr_body: str) -> str:
    """Return lease token from PR body ('none' or '' if unleased, else token string)."""
    if not pr_body:
        return ""
    m = re.search(r"(?im)^\s*Lease\s*:\s*([^\s(]+)", pr_body)
    if not m:
        return ""
    tok = m.group(1).strip()
    return "" if tok.lower() in ("none", "n/a", "null", "-") else tok


def classify_open_pr(pr: dict, handle: str, check_files=None, comments=None, check_runs=None) -> str:
    """
    Pure classification helper (unit-tested) for a candidate open PR on `<pid>`:
      - 'IGNORE'               : closed, draft, statement-only PR, failed CI, or bot-REJECTED PR
      - 'SELF_OPEN_PR'         : already opened by `@handle`
      - 'COMPETING_ACTIVE_PR'  : carries a real desk `Lease:` token OR has completed passing CI
      - 'STALE_UNLEASED_PR'    : `Lease: none` (or missing) with zero completed passing checks
                                 (never merges while desk issues valid leases -> safe to solve!)
    """
    if pr.get("state") != "open" or pr.get("draft"):
        return "IGNORE"
    author = ((pr.get("user") or {}).get("login") or "").strip()
    if handle and author.lower() == handle.lower():
        return "SELF_OPEN_PR"

    if isinstance(check_files, list) and check_files:
        fnames = [f.get("filename", "") for f in check_files]
        if not any(fn.startswith(("proofs/", "disproofs/", "reductions/")) for fn in fnames):
            return "IGNORE"

    if isinstance(comments, list) and comments:
        bot_cs = [
            c for c in comments
            if "bot" in ((c.get("user") or {}).get("login") or "").lower()
            or "lefttosolve" in ((c.get("user") or {}).get("login") or "").lower()
        ]
        if bot_cs:
            last_body = bot_cs[-1].get("body") or ""
            if "**REJECTED**" in last_body or "Not merged:" in last_body:
                return "IGNORE"

    if isinstance(check_runs, list) and check_runs:
        concs = [c.get("conclusion") for c in check_runs]
        statuses = [c.get("status") for c in check_runs]
        if any(c in ("failure", "timed_out", "cancelled") for c in concs):
            return "IGNORE"
        if "success" in concs and all(s == "completed" for s in statuses):
            return "COMPETING_ACTIVE_PR"

    lease_tok = extract_lease_token(pr.get("body") or "")
    if lease_tok:
        return "COMPETING_ACTIVE_PR"
    return "STALE_UNLEASED_PR"


def ensure_statement_available(pid: str, auto_sync: bool = True) -> tuple[bool, str]:
    """Verify problem has a compiled/merged Lean target (catalogue, reduction step, or statements/<id>.lean)."""
    cat_path = os.path.join(OMA_REPO, "data", "catalog.json")
    if os.path.exists(cat_path):
        try:
            cat = json.load(open(cat_path, encoding="utf-8"))
            if any(p.get("id") == pid for p in cat.get("problems", [])):
                return True, "catalog"
        except Exception:
            pass

    step_m = re.match(r"^(.+)\.R(\d{1,2})\.H([1-4])$", pid)
    if step_m:
        rfile = os.path.join(OMA_REPO, "reductions", f"{step_m.group(1)}.R{step_m.group(2)}.lean")
        if os.path.exists(rfile):
            return True, rfile

    local_stmt = os.path.join(OMA_REPO, "statements", f"{pid}.lean")
    if os.path.exists(local_stmt):
        return True, local_stmt

    staged_stmt = os.path.join(STATE_DIR, "statements", f"{pid}.lean")
    if os.path.exists(staged_stmt):
        return True, staged_stmt

    if auto_sync:
        run(["git", "fetch", "-q", "upstream", "main"], cwd=OMA_REPO, timeout=20)
        r = run(["git", "show", f"upstream/main:statements/{pid}.lean"], cwd=OMA_REPO, timeout=10)
        if r.returncode == 0 and r.stdout.strip():
            os.makedirs(os.path.dirname(staged_stmt), exist_ok=True)
            pathlib.Path(staged_stmt).write_text(r.stdout, encoding="utf-8")
            return True, staged_stmt

    return False, "missing"


def check_target(pid: str, auto_sync_stmt: bool = True) -> dict:
    now = time.time()
    dead = _read_json_locked(DEAD_ENDS_FILE)
    if pid in dead and now - dead[pid].get("ts", 0) < DEAD_END_TTL_SEC:
        return {
            "pid": pid,
            "verdict": "SKIP",
            "reason": "SAME_SESSION_DEAD_END",
            "detail": dead[pid].get("reason", ""),
        }

    # Check if already solved on upstream/main
    if run(["git", "cat-file", "-e", f"upstream/main:proofs/{pid}.lean"], cwd=OMA_REPO, timeout=5).returncode == 0:
        return {"pid": pid, "verdict": "SKIP", "reason": "ALREADY_ON_MAIN", "detail": f"proofs/{pid}.lean"}

    has_stmt, stmt_loc = ensure_statement_available(pid, auto_sync=auto_sync_stmt)
    if not has_stmt:
        return {
            "pid": pid,
            "verdict": "SKIP",
            "reason": "UNFORMALIZED",
            "detail": f"statements/{pid}.lean not yet on upstream/main (task: formalize)",
        }

    # Fast check for our own branch PR first (5,000/hr quota)
    if HANDLE:
        br = "oma/" + re.sub(r"[^A-Za-z0-9._-]", "-", pid)[:80]
        prs, err = gh_rest_json(f"repos/{UPSTREAM}/pulls?state=open&head={HANDLE}:{br}", timeout=10)
        if not err and isinstance(prs, list) and prs:
            return {
                "pid": pid,
                "verdict": "SKIP",
                "reason": "SELF_OPEN_PR",
                "detail": f"#{prs[0]['number']} ({prs[0].get('html_url', '')})",
            }

    data, err = gh_rest_json(
        f"search/issues?q=repo:{UPSTREAM}+is:pr+is:open+{pid}+in:title&per_page=15",
        timeout=12,
    )
    if err or not isinstance(data, dict):
        return {
            "pid": pid,
            "verdict": "GO",
            "reason": "CLEAN_SEARCH_UNAVAILABLE",
            "statement": stmt_loc,
            "detail": err or "",
        }

    pid_pat = re.compile(rf"(?<![A-Za-z0-9_.-]){re.escape(pid)}(?![A-Za-z0-9_.-])", re.I)
    stale_unleased = []
    for it in data.get("items") or []:
        if not pid_pat.search(it.get("title") or ""):
            continue
        num = it["number"]
        pr, perr = gh_rest_json(f"repos/{UPSTREAM}/pulls/{num}", timeout=10)
        if perr or not isinstance(pr, dict):
            continue
        files, _ = gh_rest_json(f"repos/{UPSTREAM}/pulls/{num}/files", timeout=10)
        comments = None
        if (pr.get("comments") or 0) > 0:
            comments, _ = gh_rest_json(f"repos/{UPSTREAM}/issues/{num}/comments", timeout=10)
        cruns = None
        sha = (pr.get("head") or {}).get("sha")
        if sha:
            cr_obj, _ = gh_rest_json(f"repos/{UPSTREAM}/commits/{sha}/check-runs", timeout=10)
            if isinstance(cr_obj, dict):
                cruns = cr_obj.get("check_runs")

        cls = classify_open_pr(pr, HANDLE, check_files=files, comments=comments, check_runs=cruns)
        if cls in ("SELF_OPEN_PR", "COMPETING_ACTIVE_PR"):
            return {
                "pid": pid,
                "verdict": "SKIP",
                "reason": cls,
                "detail": f"#{num} by @{(pr.get('user') or {}).get('login', '?')}",
            }
        if cls == "STALE_UNLEASED_PR":
            stale_unleased.append(f"#{num}")

    return {
        "pid": pid,
        "verdict": "GO",
        "reason": "STALE_UNLEASED_PR_ONLY" if stale_unleased else "CLEAN",
        "statement": stmt_loc,
        "stale_unleased_prs": stale_unleased,
    }


def level_bucket(diff) -> str:
    if diff is None:
        return "unrated"
    if diff <= 30:
        return "warmup"
    if diff <= 50:
        return "solid"
    if diff <= 75:
        return "hard"
    return "legendary"


def cmd_profile(_args) -> int:
    """Profile problem supply across catalogue + merged statements + recent upstream activity."""
    solved = set()
    proofs_dir = os.path.join(OMA_REPO, "proofs")
    if os.path.isdir(proofs_dir):
        solved = {fn[:-5] for fn in os.listdir(proofs_dir) if fn.endswith(".lean")}

    stmts = set()
    stmts_dir = os.path.join(OMA_REPO, "statements")
    if os.path.isdir(stmts_dir):
        stmts = {fn[:-5] for fn in os.listdir(stmts_dir) if fn.endswith(".lean")}

    cat_counts = collections.Counter()
    cat_path = os.path.join(OMA_REPO, "data", "catalog.json")
    if os.path.exists(cat_path):
        cat = json.load(open(cat_path, encoding="utf-8"))
        for p in cat.get("problems", []):
            pid = p.get("id", "")
            if pid in solved:
                continue
            cat_counts[(p.get("kind", "?"), p.get("source", "catalog"), level_bucket(p.get("difficulty")))] += 1

    unproved_stmts = stmts - solved
    prefix_counts = collections.Counter(pid.split("-", 1)[0] if "-" in pid else "other" for pid in unproved_stmts)

    recent_log = run(["git", "log", "--oneline", "-n", "40", "upstream/main"], cwd=OMA_REPO, timeout=10).stdout
    event_hits = len(re.findall(r"weakBSD|BSD", recent_log, re.I))

    print("=== Left to Solve Queue & Supply Profile ===")
    print(f"Merged statements unproved on disk : {len(unproved_stmts):,}")
    for pref, cnt in prefix_counts.most_common(8):
        note = ""
        if pref == "mo":
            note = "  [TIP: drop --level solid on MathOverflow (items are diff 55+)]"
        elif pref == "oeis":
            note = "  [TIP: --kind open --source 'OEIS conjectures (not formalized)' --level solid]"
        print(f"  - {pref + '-*':10s}: {cnt:6,d}{note}")

    print("\nTop catalogue (kind, source, level) slices:")
    for (k, src, lvl), cnt in cat_counts.most_common(10):
        print(f"  - kind={k:6s} | level={lvl:9s} | {src:34s}: {cnt:5,d}")

    if event_hits >= 5:
        print(
            f"\n[WARNING] Detected live-event activity ({event_hits}/40 recent upstream commits match BSD). "
            "Plain `oma.sh next`, `--kind known`, and `--kind step` may redirect to event steps; "
            "pin explicit `--source` flags!"
        )
    return 0


def sync_owners() -> dict:
    leases_dir = os.path.join(OMA_REPO, ".oma", "leases")
    live = set(os.listdir(leases_dir)) if os.path.isdir(leases_dir) else set()

    def _prune(cur: dict) -> dict:
        return {k: v for k, v in cur.items() if k in live}

    return _update_json_locked(OWNERS_FILE, _prune)


def assign_owner(pid: str, chat: str) -> None:
    def _set(cur: dict) -> dict:
        cur[pid] = {"chat": chat, "assigned_at": int(time.time())}
        return cur

    _update_json_locked(OWNERS_FILE, _set)


def cmd_pull(args) -> int:
    """Pull a compliant lease via tools/oma.sh next with automatic MO fallback + Step-0 check."""
    sync_owners()
    before_dir = os.path.join(OMA_REPO, ".oma", "leases")
    before = set(os.listdir(before_dir)) if os.path.isdir(before_dir) else set()

    if args.source == "mo":
        # Never pass --level solid on MathOverflow (diff 55+ -> avoids wasted nothing_matches roundtrip)
        cmd = ["bash", "tools/oma.sh", "next", "--kind", "open", "--source", "MathOverflow (not formalized)"]
    elif args.source == "oeis":
        cmd = ["bash", "tools/oma.sh", "next", "--kind", "open", "--source", "OEIS conjectures (not formalized)", "--level", "solid"]
    elif args.source == "known":
        cmd = ["bash", "tools/oma.sh", "next", "--kind", "known"]
    else:
        cmd = ["bash", "tools/oma.sh", "next", "--kind", "step"]

    env = os.environ.copy()
    env["PATH"] = f"{ROOT_DIR / 'bin'}:/opt/homebrew/bin:{os.path.expanduser('~/.local/bin')}:{env.get('PATH', '')}"
    r = subprocess.run(cmd, cwd=OMA_REPO, env=env, text=True, capture_output=True)
    out = (r.stdout or "") + (r.stderr or "")
    if "nothing_matches" in out and args.source == "oeis":
        cmd_fb = ["bash", "tools/oma.sh", "next", "--kind", "open", "--source", "OEIS conjectures (not formalized)"]
        r = subprocess.run(cmd_fb, cwd=OMA_REPO, env=env, text=True, capture_output=True)
        out = (r.stdout or "") + (r.stderr or "")

    sys.stdout.write(out)
    after = set(os.listdir(before_dir)) if os.path.isdir(before_dir) else set()
    new_ids = sorted((after - before) - {".DS_Store"})
    if not new_ids:
        return r.returncode

    pid = new_ids[0]
    if args.chat:
        assign_owner(pid, args.chat)
    res = check_target(pid, auto_sync_stmt=True)
    print(f"\n[lease_triage] {pid} (owner={args.chat or 'unassigned'}): {res['verdict']} ({res['reason']}) {res.get('detail', '')}")
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Funnel profiler & Step-0 lease triage for Left to Solve")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("profile", help="Profile unproved problem supply and live-event activity")

    p_chk = sub.add_parser("check", help="Run fast REST Step-0 check on a problem ID")
    p_chk.add_argument("pid")
    p_chk.add_argument("--no-sync", action="store_true")
    p_chk.add_argument("--json", action="store_true")

    p_dead = sub.add_parser("mark-dead", help="Record a same-session dead-end problem ID")
    p_dead.add_argument("pid")
    p_dead.add_argument("--reason", default="too_hard")
    p_dead.add_argument("--chat", default="")

    p_own = sub.add_parser("owners", help="Show active lease ownership by chat")
    p_own.add_argument("--assign", metavar="PID")
    p_own.add_argument("--chat", default="")

    p_pull = sub.add_parser("pull", help="Compliant oma.sh next wrapper + automatic Step-0 check")
    p_pull.add_argument("--source", choices=["mo", "oeis", "known", "step"], default="mo")
    p_pull.add_argument("--chat", default="chat1")

    args = p.parse_args(argv)

    if args.cmd == "profile":
        return cmd_profile(args)
    if args.cmd == "check":
        res = check_target(args.pid, auto_sync_stmt=not args.no_sync)
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            extra = f" (stale unleased PRs ignored: {','.join(res.get('stale_unleased_prs', []))})" if res.get("stale_unleased_prs") else ""
            print(f"{res['verdict']}: {res['reason']} — {res.get('detail') or res.get('statement', '')}{extra}")
        return 0 if res["verdict"] == "GO" else 1
    if args.cmd == "mark-dead":
        def _mark(cur: dict) -> dict:
            cur[args.pid] = {"reason": args.reason, "chat": args.chat, "ts": int(time.time())}
            return cur
        _update_json_locked(DEAD_ENDS_FILE, _mark)
        print(f"Marked {args.pid} as dead-end ({DEAD_END_TTL_SEC // 3600}h TTL): {args.reason}")
        return 0
    if args.cmd == "owners":
        if args.assign and args.chat:
            assign_owner(args.assign, args.chat)
        owners = sync_owners()
        print(json.dumps(owners, indent=2))
        return 0
    if args.cmd == "pull":
        return cmd_pull(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
