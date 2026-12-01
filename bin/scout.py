#!/usr/bin/env python3
"""
Zero-token target scout for Lean 4 theorem-proving agents.

Modes:
  upstream : Find shortest unproved statements ALREADY merged on `upstream/main` with 0 open PRs.
  open-prs : Find newest open statement-only PRs with 0 competing proof PRs and stage them locally.
"""
import argparse
import json
import os
import pathlib
import subprocess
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
PROOFS_DIR = _abs(os.environ.get("PROOFS_DIR", "./proofs"))
UPSTREAM = os.environ.get("UPSTREAM_REPO", "lefttosolve2/open-math-agents")
SEARCH_INTERVAL = float(os.environ.get("SEARCH_MIN_INTERVAL_SEC", "2.3"))


def git_ls_stems(tree: str) -> set:
    r = subprocess.run(["git", "-C", OMA_REPO, "ls-tree", "--name-only", tree], capture_output=True, text=True)
    return {os.path.splitext(x)[0] for x in r.stdout.splitlines() if x.endswith(".lean")}


def local_claimed_pids() -> set:
    claimed = set()
    for d in (
        PROOFS_DIR,
        os.path.join(STATE_DIR, "watch_ready"),
        os.path.join(STATE_DIR, "watch_done"),
    ):
        if not os.path.isdir(d):
            continue
        for fn in os.listdir(d):
            if fn.endswith(".lean"):
                claimed.add(fn.split(".", 1)[0])
    return claimed


def count_open_prs(pid: str) -> int:
    r = subprocess.run(
        ["gh", "api", f"search/issues?q=repo:{UPSTREAM}+is:pr+is:open+{pid}+in:title"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if r.returncode != 0:
        return 99
    try:
        return int(json.loads(r.stdout).get("total_count", 99))
    except Exception:
        return 99


def scout_upstream(prefixes, min_bytes, max_bytes, limit, out_dir):
    subprocess.run(["git", "-C", OMA_REPO, "fetch", "-q", "upstream", "main"], check=False)
    solved = git_ls_stems("upstream/main:proofs") | git_ls_stems("upstream/main:disproofs")
    claimed = local_claimed_pids()

    r = subprocess.run(["git", "-C", OMA_REPO, "ls-tree", "-l", "upstream/main:statements"], capture_output=True, text=True)
    cands = []
    for line in r.stdout.splitlines():
        parts = line.split()
        if len(parts) < 5 or not parts[4].endswith(".lean"):
            continue
        sz = int(parts[3])
        pid = parts[4][:-5]
        if pid in solved or pid in claimed:
            continue
        if not (min_bytes <= sz <= max_bytes):
            continue
        for pri, pref in enumerate(prefixes):
            if pid.startswith(pref + "-"):
                cands.append((pri, sz, pid))
                break

    cands.sort()
    os.makedirs(out_dir, exist_ok=True)
    found = []
    for _, sz, pid in cands:
        cnt = count_open_prs(pid)
        time.sleep(SEARCH_INTERVAL)
        if cnt != 0:
            continue
        content = subprocess.run(
            ["git", "-C", OMA_REPO, "show", f"upstream/main:statements/{pid}.lean"],
            capture_output=True,
            text=True,
        ).stdout
        dst = os.path.join(out_dir, f"{pid}.lean")
        pathlib.Path(dst).write_text(content, encoding="utf-8")
        found.append({"pid": pid, "bytes": sz, "path": dst})
        print(f"ZERO_PR_UPSTREAM {pid:22s} ({sz:4d} B) -> {dst}", flush=True)
        if len(found) >= limit:
            break
    print(f"Total zero-PR upstream targets found: {len(found)}")


def scout_open_prs(limit, out_dir, pages):
    subprocess.run(["git", "-C", OMA_REPO, "fetch", "-q", "upstream", "main"], check=False)
    solved = git_ls_stems("upstream/main:proofs") | git_ls_stems("upstream/main:disproofs")
    claimed = local_claimed_pids()
    os.makedirs(out_dir, exist_ok=True)
    found = []

    for page in range(1, pages + 1):
        r = subprocess.run(
            ["gh", "api", f"repos/{UPSTREAM}/pulls?state=open&sort=created&direction=desc&per_page=100&page={page}"],
            capture_output=True,
            text=True,
            timeout=20,
        )
        if r.returncode != 0:
            break
        for pr in json.loads(r.stdout):
            num = pr["number"]
            rf = subprocess.run(["gh", "api", f"repos/{UPSTREAM}/pulls/{num}/files"], capture_output=True, text=True, timeout=15)
            if rf.returncode != 0:
                continue
            files = json.loads(rf.stdout)
            stmts = [f for f in files if f["filename"].startswith("statements/") and f["filename"].endswith(".lean")]
            proofs = [f for f in files if f["filename"].startswith(("proofs/", "disproofs/"))]
            if not stmts or proofs:
                continue
            sf = stmts[0]
            pid = os.path.basename(sf["filename"])[:-5]
            if pid in solved or pid in claimed:
                continue
            cnt = count_open_prs(pid)
            time.sleep(SEARCH_INTERVAL)
            if cnt > 1:
                continue
            patch = sf.get("patch", "")
            if sf.get("status") == "added" and "@@ -0,0 +" in patch:
                content = "\n".join(ln[1:] for ln in patch.splitlines() if ln.startswith("+") and not ln.startswith("+++")) + "\n"
            else:
                rc = subprocess.run(["curl", "-fsSL", sf["raw_url"]], capture_output=True, text=True, timeout=15)
                if rc.returncode != 0:
                    continue
                content = rc.stdout
            dst = os.path.join(out_dir, f"{pid}.lean")
            pathlib.Path(dst).write_text(content, encoding="utf-8")
            found.append({"pr": num, "pid": pid, "bytes": len(content), "path": dst})
            print(f"FRESH_STMT_PR #{num} {pid:22s} ({len(content):4d} B) -> {dst}", flush=True)
            if len(found) >= limit:
                print(f"Total fresh zero-competition statement PRs: {len(found)}")
                return
    print(f"Total fresh zero-competition statement PRs: {len(found)}")


def main():
    p = argparse.ArgumentParser(description="Zero-token Lean 4 uncontested target scout")
    p.add_argument("--mode", choices=["upstream", "open-prs"], default="upstream")
    p.add_argument("--prefixes", default="mse,mo,oeis,arxiv", help="Priority-ordered prefixes for upstream mode")
    p.add_argument("--min-bytes", type=int, default=350)
    p.add_argument("--max-bytes", type=int, default=2200)
    p.add_argument("--limit", type=int, default=15)
    p.add_argument("--pages", type=int, default=2, help="Open PR pages to scan in open-prs mode")
    p.add_argument("--out-dir", default="/tmp/lph_scout")
    args = p.parse_args()

    if args.mode == "upstream":
        scout_upstream([x.strip() for x in args.prefixes.split(",") if x.strip()], args.min_bytes, args.max_bytes, args.limit, args.out_dir)
    else:
        scout_open_prs(args.limit, args.out_dir, args.pages)


if __name__ == "__main__":
    main()
