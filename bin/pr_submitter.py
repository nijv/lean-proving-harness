#!/usr/bin/env python3
"""
Fast, GraphQL-free merge-watcher & instant PR submitter for pre-verified Lean 4 proofs/disproofs.

Watches `<state>/watch_ready/<pid>.lean`. The moment `statements/<pid>.lean` lands on
`upstream/main`, checks for non-failing competing PRs purely via GitHub REST API
(immune to GraphQL HTTP 502 outages and secondary search rate limits), and submits
`proofs/<pid>.lean` or `disproofs/<pid>.lean` with async post-502 confirmation.
"""
import argparse
import calendar
import fcntl
import json
import os
import pathlib
import re
import shutil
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
        k = k.strip()
        v = v.strip().strip('"').strip("'").replace("$HOME", str(pathlib.Path.home()))
        os.environ.setdefault(k, v)


load_dotenv(ROOT_DIR / ".env")


def _abs_path(val: str) -> str:
    p = pathlib.Path(val).expanduser()
    return str(p if p.is_absolute() else (ROOT_DIR / p).resolve())


OMA_REPO = _abs_path(os.environ.get("OMA_REPO", "~/open-math-agents"))
STATE_DIR = _abs_path(os.environ.get("HARNESS_STATE_DIR", "./state"))
WATCH_DIR = os.path.join(STATE_DIR, "watch_ready")
DONE_DIR = os.path.join(STATE_DIR, "watch_done")
STMT_DIR = os.path.join(STATE_DIR, "statements")
LOCK_FILE = os.path.join(STATE_DIR, "git.lock")
PID_LOCK_FILE = os.path.join(STATE_DIR, "pr_submitter.pid.lock")
COOLDOWN_FILE = os.path.join(STATE_DIR, "submitter_cooldowns.json")
LOG_FILE = os.path.join(STATE_DIR, "pr_submitter.log")

UPSTREAM = os.environ.get("UPSTREAM_REPO", "lefttosolve2/open-math-agents")
HANDLE = os.environ.get("GITHUB_HANDLE", "")
MODEL = os.environ.get("MODEL_TAG", "gemini-4-neon")

POLL_INTERVAL_SEC = float(os.environ.get("POLL_INTERVAL_SEC", "20"))
SEARCH_MIN_INTERVAL = float(os.environ.get("SEARCH_MIN_INTERVAL_SEC", "2.3"))
OPEN_COOLDOWN_SEC = int(os.environ.get("OPEN_COOLDOWN_SEC", "2700"))
ERR_COOLDOWN_SEC = int(os.environ.get("ERR_COOLDOWN_SEC", "120"))
MAX_RECHECKS_PER_SWEEP = int(os.environ.get("MAX_RECHECKS_PER_SWEEP", "20"))

_LAST_SEARCH_TS = 0.0
COOLDOWNS = {}


def log(msg: str) -> None:
    os.makedirs(STATE_DIR, exist_ok=True)
    ts = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
    line = f"[{ts}] {msg}"
    print(line, flush=True)
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def run(cmd, cwd=None, check=True, timeout=None):
    return subprocess.run(cmd, cwd=cwd, text=True, capture_output=True, check=check, timeout=timeout)


def branch_name(pid: str) -> str:
    return "oma/" + re.sub(r"[^A-Za-z0-9._-]", "-", pid)[:80]


def load_cooldowns(cooldown_file=COOLDOWN_FILE, log_file=LOG_FILE, open_cooldown=OPEN_COOLDOWN_SEC) -> dict:
    data = {}
    if os.path.exists(cooldown_file):
        try:
            with open(cooldown_file, encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                data = raw
        except Exception:
            data = {}
    if not data and os.path.exists(log_file):
        cutoff = time.time() - open_cooldown
        pat = re.compile(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\] BLOCKED ([^:]+): OPEN#(\d+)")
        try:
            with open(log_file, "r", errors="replace") as f:
                for line in f:
                    m = pat.match(line.strip())
                    if not m:
                        continue
                    t_epoch = calendar.timegm(time.strptime(m.group(1), "%Y-%m-%d %H:%M:%S"))
                    if t_epoch >= cutoff:
                        pid = m.group(2).strip()
                        pr_num = int(m.group(3))
                        data[pid] = {
                            "until": t_epoch + open_cooldown,
                            "reason": f"OPEN#{pr_num}",
                            "pr": pr_num,
                            "checked_at": t_epoch,
                        }
        except Exception:
            pass
    return data


def save_cooldowns() -> None:
    os.makedirs(STATE_DIR, exist_ok=True)
    tmp = COOLDOWN_FILE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(COOLDOWNS, f)
        os.replace(tmp, COOLDOWN_FILE)
    except Exception:
        pass


def git_exists(ref_path: str) -> bool:
    r = run(["git", "cat-file", "-e", ref_path], cwd=OMA_REPO, check=False)
    return r.returncode == 0


def gh_rest_json(endpoint: str, timeout: int = 12):
    try:
        r = run(["gh", "api", endpoint], check=False, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, "timeout"
    if r.returncode != 0:
        return None, (r.stderr or r.stdout or "err").strip()[:160]
    try:
        return json.loads(r.stdout), None
    except Exception:
        return None, "json_err"


def inspect_pr_status(num: int):
    """Classify competing PR #num using 5,000 req/hr REST endpoints (zero search quota)."""
    pr, err = gh_rest_json(f"repos/{UPSTREAM}/pulls/{num}", timeout=10)
    if err or not isinstance(pr, dict):
        return ("API_ERR", False)
    if pr.get("state") != "open":
        return (None, False)
    if (pr.get("user") or {}).get("login") == HANDLE:
        return (f"SELF#{num}", True)

    files, ferr = gh_rest_json(f"repos/{UPSTREAM}/pulls/{num}/files", timeout=10)
    if not ferr and isinstance(files, list):
        fnames = [f.get("filename", "") for f in files]
        if fnames and not any(fp.startswith(("proofs/", "disproofs/")) for fp in fnames):
            return (None, False)

    if pr.get("draft"):
        return (None, False)

    # Rejected PRs stay OPEN on GitHub with a **REJECTED** comment from @lefttosolve-merger[bot]
    if (pr.get("comments") or 0) > 0:
        cs, cerr = gh_rest_json(f"repos/{UPSTREAM}/issues/{num}/comments", timeout=10)
        if not cerr and isinstance(cs, list):
            bot_cs = [
                c for c in cs
                if "bot" in ((c.get("user") or {}).get("login") or "").lower()
                or "lefttosolve" in ((c.get("user") or {}).get("login") or "").lower()
            ]
            if bot_cs:
                last_bot = bot_cs[-1]
                body = last_bot.get("body") or ""
                if "**REJECTED**" in body or "Not merged:" in body:
                    comment_ts = last_bot.get("created_at") or ""
                    commits, cmerr = gh_rest_json(f"repos/{UPSTREAM}/pulls/{num}/commits", timeout=10)
                    last_commit_ts = ""
                    if not cmerr and isinstance(commits, list) and commits:
                        last_commit_ts = ((commits[-1].get("commit") or {}).get("committer") or {}).get("date") or ""
                    if not last_commit_ts or last_commit_ts <= comment_ts:
                        return (None, False)

    sha = (pr.get("head") or {}).get("sha")
    if sha:
        cr, cerr = gh_rest_json(f"repos/{UPSTREAM}/commits/{sha}/check-runs", timeout=10)
        if not cerr and isinstance(cr, dict):
            runs = cr.get("check_runs") or []
            concs = [c.get("conclusion") for c in runs]
            statuses = [c.get("status") for c in runs]
            if any(c in ("failure", "timed_out", "cancelled") for c in concs):
                return (None, False)
            if "success" in concs and all(s == "completed" for s in statuses):
                return (f"SUCCESS#{num}", True)

    return (f"OPEN#{num}", False)


def check_self_pr(pid: str):
    """Cheap REST check (5,000/hr) for an existing open PR on our own branch."""
    if not HANDLE:
        return (None, False)
    br = branch_name(pid)
    prs, err = gh_rest_json(f"repos/{UPSTREAM}/pulls?state=open&head={HANDLE}:{br}", timeout=10)
    if not err and isinstance(prs, list) and prs:
        return (f"SELF#{prs[0]['number']}", True)
    return (None, False)


def check_competing(pid: str, prev_pr=None):
    """Return (blocker_or_None, permanent_bool, pr_num_or_None) using REST only."""
    global _LAST_SEARCH_TS

    self_blk, self_perm = check_self_pr(pid)
    if self_blk is not None:
        return (self_blk, self_perm, None)

    if prev_pr is not None:
        blk, perm = inspect_pr_status(prev_pr)
        if blk is not None:
            return (blk, perm, prev_pr if blk.startswith("OPEN#") else None)

    gap = SEARCH_MIN_INTERVAL - (time.time() - _LAST_SEARCH_TS)
    if gap > 0:
        time.sleep(gap)
    _LAST_SEARCH_TS = time.time()

    data, err = gh_rest_json(
        f"search/issues?q=repo:{UPSTREAM}+is:pr+is:open+{pid}+in:title&per_page=20",
        timeout=12,
    )
    if err or not isinstance(data, dict):
        if err and ("403" in err or "rate limit" in err.lower()):
            time.sleep(15)
        return ("API_ERR", False, prev_pr)

    pid_pat = re.compile(rf"(?<![A-Za-z0-9_.-]){re.escape(pid)}(?![A-Za-z0-9_.-])", re.I)
    for it in data.get("items") or []:
        title = it.get("title") or ""
        if not pid_pat.search(title):
            continue
        num = it["number"]
        if (it.get("user") or {}).get("login") == HANDLE:
            return (f"SELF#{num}", True, None)
        blk, perm = inspect_pr_status(num)
        if blk is not None:
            return (blk, perm, num if blk.startswith("OPEN#") else None)

    return (None, False, None)


def _archive_submitted(pid: str, filepath: str) -> None:
    stmt_staged = os.path.join(STMT_DIR, f"{pid}.lean")
    if os.path.exists(stmt_staged):
        try:
            os.remove(stmt_staged)
        except OSError:
            pass
    shutil.move(filepath, os.path.join(DONE_DIR, f"{pid}.submitted.lean"))
    COOLDOWNS.pop(pid, None)
    save_cooldowns()


def submit_one(pid: str, filepath: str) -> bool:
    txt = pathlib.Path(filepath).read_text(encoding="utf-8")
    if HANDLE and f"@{HANDLE}" not in txt:
        log(f"ERROR {pid}: missing @{HANDLE} credit line")
        return False
    is_disproof = "theorem OMA.disproof" in txt
    # Upstream `tools/lint.py` requires BOTH `OMA.solution` and `OMA.disproof` inside `proofs/<id>.lean`
    subdir = "proofs"
    kind = "disproof" if is_disproof else "proof"
    br = branch_name(pid)

    body = (
        f"Lease: none (sent without a desk lease)\n"
        f"Agent: antigravity\n"
        f"Model: {MODEL}\n\n"
        f"Problem: https://lefttosolve.com/p/{pid}\n"
        f"Checked with tools/lint.py, statement guard, Lean kernel, and axiom audit."
    )

    with open(LOCK_FILE, "w", encoding="utf-8") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            if not os.path.exists(filepath):
                return True
            if git_exists(f"upstream/main:proofs/{pid}.lean") or git_exists(f"upstream/main:disproofs/{pid}.lean"):
                log(f"ALREADY_SOLVED_UPSTREAM {pid}")
                shutil.move(filepath, os.path.join(DONE_DIR, f"{pid}.already_solved.lean"))
                COOLDOWNS.pop(pid, None)
                save_cooldowns()
                return True

            run(["git", "checkout", "-q", "-B", br, "upstream/main"], cwd=OMA_REPO)
            os.makedirs(os.path.join(OMA_REPO, subdir), exist_ok=True)
            shutil.copyfile(filepath, os.path.join(OMA_REPO, subdir, f"{pid}.lean"))
            run(["git", "add", "--", f"{subdir}/{pid}.lean"], cwd=OMA_REPO)
            run(["git", "commit", "-q", "-m", f"{kind}: {pid}", "--", f"{subdir}/{pid}.lean"], cwd=OMA_REPO)
            run(["git", "push", "-q", "-u", "origin", br, "--force"], cwd=OMA_REPO)
            run(["git", "checkout", "-q", "main"], cwd=OMA_REPO, check=False)
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)

    pr_rest = run(
        [
            "gh", "api", "-X", "POST", f"repos/{UPSTREAM}/pulls",
            "-f", f"title={pid}",
            "-f", f"head={HANDLE}:{br}",
            "-f", "base=main",
            "-f", f"body={body}",
            "--jq", ".html_url",
        ],
        cwd=OMA_REPO,
        check=False,
        timeout=45,
    )
    url = pr_rest.stdout.strip() if pr_rest.returncode == 0 else ""
    if not url.startswith("http"):
        stderr_txt = (pr_rest.stderr or pr_rest.stdout or "").strip()
        # GitHub's LB may return HTTP 502 after ~25s even when the PR WAS created asynchronously
        time.sleep(4)
        self_blk, _ = check_self_pr(pid)
        if self_blk is not None:
            pr_num = self_blk.split("#", 1)[-1]
            url = f"https://github.com/{UPSTREAM}/pull/{pr_num}"
            log(f"SUBMITTED {pid} ({kind}, confirmed after 502) -> {url}")
            _archive_submitted(pid, filepath)
            return True
        if "A pull request already exists" in stderr_txt:
            log(f"BLOCKED {pid}: SELF_EXISTS")
            shutil.move(filepath, os.path.join(DONE_DIR, f"{pid}.blocked_SELF_EXISTS.lean"))
            COOLDOWNS.pop(pid, None)
            save_cooldowns()
            return True
        log(f"PR_CREATE_FAILED {pid}: REST: {stderr_txt[:200]}")
        return False

    log(f"SUBMITTED {pid} ({kind}) -> {url}")
    _archive_submitted(pid, filepath)
    return True


def fetch_upstream() -> bool:
    with open(LOCK_FILE, "w", encoding="utf-8") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            r = run(["git", "fetch", "-q", "upstream", "main"], cwd=OMA_REPO, check=False, timeout=30)
            if r.returncode != 0:
                log(f"FETCH_WARN: {(r.stderr or '').strip()[:120]}")
                return False
            return True
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)


def prioritize_targets(eligible_items, cooldowns, now, max_rechecks=MAX_RECHECKS_PER_SWEEP):
    """
    Order eligible items into three strict tiers:
      Tier 0: never-checked PIDs (newest mtime first)
      Tier 1: expired transient errors (oldest checked_at first)
      Tier 2: expired OPEN# blockers (oldest checked_at first, capped per sweep)
    """
    tier0, tier1, tier2 = [], [], []
    for pid, fpath, mtime in eligible_items:
        cd = cooldowns.get(pid)
        if cd is None:
            tier0.append((pid, fpath, mtime, None))
        elif cd.get("until", 0) <= now:
            if cd.get("pr"):
                tier2.append((pid, fpath, cd.get("checked_at", 0), cd.get("pr")))
            else:
                tier1.append((pid, fpath, cd.get("checked_at", 0), None))
    tier0.sort(key=lambda x: -x[2])
    tier1.sort(key=lambda x: x[2])
    tier2.sort(key=lambda x: x[2])
    return tier0 + tier1 + tier2[:max_rechecks]


def sweep_once() -> None:
    all_files = [f for f in os.listdir(WATCH_DIR) if f.endswith(".lean")]
    if not all_files:
        return
    if not fetch_upstream():
        return

    eligible = []
    for fname in all_files:
        pid = fname[:-5]
        fpath = os.path.join(WATCH_DIR, fname)
        if not os.path.exists(fpath):
            continue
        if not git_exists(f"upstream/main:statements/{pid}.lean"):
            continue
        if git_exists(f"upstream/main:proofs/{pid}.lean") or git_exists(f"upstream/main:disproofs/{pid}.lean"):
            log(f"ALREADY_SOLVED_UPSTREAM {pid}")
            shutil.move(fpath, os.path.join(DONE_DIR, f"{pid}.already_solved.lean"))
            COOLDOWNS.pop(pid, None)
            save_cooldowns()
            continue
        eligible.append((pid, fpath, os.path.getmtime(fpath)))

    work = prioritize_targets(eligible, COOLDOWNS, time.time(), MAX_RECHECKS_PER_SWEEP)
    for pid, fpath, _, prev_pr in work:
        if not os.path.exists(fpath):
            continue
        blocker, permanent, pr_num = check_competing(pid, prev_pr=prev_pr)
        if blocker is not None:
            log(f"BLOCKED {pid}: {blocker}")
            if permanent:
                shutil.move(fpath, os.path.join(DONE_DIR, f"{pid}.blocked_{blocker}.lean"))
                COOLDOWNS.pop(pid, None)
            elif blocker.startswith("OPEN#"):
                COOLDOWNS[pid] = {
                    "until": time.time() + OPEN_COOLDOWN_SEC,
                    "reason": blocker,
                    "pr": pr_num,
                    "checked_at": time.time(),
                }
            else:
                COOLDOWNS[pid] = {
                    "until": time.time() + ERR_COOLDOWN_SEC,
                    "reason": blocker,
                    "pr": prev_pr,
                    "checked_at": time.time(),
                }
            save_cooldowns()
            continue

        if not submit_one(pid, fpath):
            COOLDOWNS[pid] = {
                "until": time.time() + 180,
                "reason": "PR_CREATE_FAILED",
                "pr": None,
                "checked_at": time.time(),
            }
            save_cooldowns()


def main():
    global COOLDOWNS
    parser = argparse.ArgumentParser(description="REST-only Lean PR merge-watcher & submitter")
    parser.add_argument("--once", action="store_true", help="Run a single sweep and exit")
    args = parser.parse_args()

    if not HANDLE:
        print("ERROR: set GITHUB_HANDLE in .env or environment.", file=sys.stderr)
        sys.exit(2)

    os.makedirs(WATCH_DIR, exist_ok=True)
    os.makedirs(DONE_DIR, exist_ok=True)

    lock_fd = open(PID_LOCK_FILE, "w", encoding="utf-8")
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("pr_submitter.py already running; exiting.", flush=True)
        sys.exit(0)
    lock_fd.write(str(os.getpid()) + "\n")
    lock_fd.flush()

    COOLDOWNS = load_cooldowns()
    save_cooldowns()
    log(f"pr_submitter.py started (REST-only, poll={POLL_INTERVAL_SEC}s, {len(COOLDOWNS)} cooldowns)")
    if args.once:
        sweep_once()
        return

    while True:
        try:
            sweep_once()
        except Exception as e:
            log(f"SWEEP_ERR: {e}")
        time.sleep(POLL_INTERVAL_SEC)


if __name__ == "__main__":
    main()
