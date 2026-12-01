#!/usr/bin/env python3
"""
Zero-token singleton heartbeat & safe upstream-sync daemon for Left to Solve desk leases.

Every `BEAT_INTERVAL_SEC` (default 360s = 6 min, well inside the 15-min desk expiry):
  1. Runs `tools/oma.sh beat <id>` for every active lease in `<OMA_REPO>/.oma/leases/`.
  2. Logs any `STOP: settled` / `STOP: released` alerts to `state/settled_alerts.log` and prunes
     `state/lease_owners.json` so proving chats drop settled work immediately.
  3. Safely fetches `upstream/main` and fast-forwards local `main` under `state/git.lock` when
     tracked files are clean (keeping newly formalized `statements/*.lean` & `data/catalog.json` fresh!).
"""
import argparse
import fcntl
import json
import os
import pathlib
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
LEASES_DIR = os.path.join(OMA_REPO, ".oma", "leases")
PID_LOCK = os.path.join(STATE_DIR, "beat_daemon.pid.lock")
GIT_LOCK = os.path.join(STATE_DIR, "git.lock")
OWNERS_FILE = os.path.join(STATE_DIR, "lease_owners.json")
LOG_FILE = os.path.join(STATE_DIR, "beat_daemon.log")
SETTLED_FILE = os.path.join(STATE_DIR, "settled_alerts.log")
INTERVAL_SEC = int(os.environ.get("BEAT_INTERVAL_SEC", "360"))
AUTO_FF_MAIN = os.environ.get("BEAT_AUTO_FF_MAIN", "1") == "1"


def log(msg: str, also_settled: bool = False) -> None:
    os.makedirs(STATE_DIR, exist_ok=True)
    ts = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
    line = f"[{ts}] {msg}"
    print(line, flush=True)
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(line + "\n")
    if also_settled:
        with open(SETTLED_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")


def prune_dead_owners() -> None:
    if not os.path.exists(OWNERS_FILE):
        return
    live = set(os.listdir(LEASES_DIR)) if os.path.isdir(LEASES_DIR) else set()
    lock_p = OWNERS_FILE + ".lock"
    try:
        with open(lock_p, "w", encoding="utf-8") as lf:
            fcntl.flock(lf, fcntl.LOCK_EX)
            cur = json.load(open(OWNERS_FILE, encoding="utf-8"))
            if isinstance(cur, dict):
                nxt = {k: v for k, v in cur.items() if k in live}
                if nxt != cur:
                    json.dump(nxt, open(OWNERS_FILE, "w", encoding="utf-8"), indent=2, sort_keys=True)
    except Exception:
        pass


def safe_fast_forward_main() -> None:
    if not AUTO_FF_MAIN or not os.path.isdir(os.path.join(OMA_REPO, ".git")):
        return
    os.makedirs(STATE_DIR, exist_ok=True)
    try:
        with open(GIT_LOCK, "w", encoding="utf-8") as lf:
            fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                subprocess.run(["git", "fetch", "-q", "upstream", "main"], cwd=OMA_REPO, timeout=25, check=False)
                br = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=OMA_REPO, capture_output=True, text=True).stdout.strip()
                dirty = subprocess.run(["git", "status", "--porcelain", "--untracked-files=no"], cwd=OMA_REPO, capture_output=True, text=True).stdout.strip()
                if br == "main" and not dirty:
                    subprocess.run(["git", "merge", "-q", "--ff-only", "upstream/main"], cwd=OMA_REPO, timeout=15, check=False)
            finally:
                fcntl.flock(lf, fcntl.LOCK_UN)
    except OSError:
        # Another submission holds git.lock right now; skip quietly
        pass
    except Exception as e:
        log(f"FF_WARN: {e}")


def beat_all() -> int:
    if not os.path.isdir(LEASES_DIR):
        return 0
    leases = sorted(f for f in os.listdir(LEASES_DIR) if not f.startswith("."))
    if not leases:
        prune_dead_owners()
        return 0

    env = os.environ.copy()
    env["OMA_AGENT"] = env.get("OMA_AGENT", "antigravity")
    env["OMA_MODEL"] = env.get("OMA_MODEL", env.get("MODEL_TAG", "gemini-4-neon"))
    env["PATH"] = f"{ROOT_DIR / 'bin'}:/opt/homebrew/bin:{os.path.expanduser('~/.local/bin')}:{env.get('PATH', '')}"

    for pid in leases:
        try:
            r = subprocess.run(
                ["bash", f"{OMA_REPO}/tools/oma.sh", "beat", pid],
                cwd=OMA_REPO,
                env=env,
                capture_output=True,
                text=True,
                timeout=35,
            )
            out = (r.stdout + r.stderr).strip().replace("\n", " | ")[:240]
            if r.returncode == 3 or "STOP:" in out:
                log(f"SETTLED/STOPPED {pid}: {out}", also_settled=True)
            else:
                log(f"BEAT {pid} (rc={r.returncode}): {out}")
        except Exception as e:
            log(f"BEAT_ERR {pid}: {e}")

    prune_dead_owners()
    safe_fast_forward_main()
    return len(leases)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Singleton desk-lease heartbeat daemon")
    p.add_argument("--once", action="store_true", help="Run a single heartbeat sweep and exit")
    args = p.parse_args(argv)

    os.makedirs(STATE_DIR, exist_ok=True)
    if args.once:
        beat_all()
        return 0

    fd = open(PID_LOCK, "w", encoding="utf-8")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("beat_daemon.py already running; exiting.", flush=True)
        return 0
    fd.write(str(os.getpid()) + "\n")
    fd.flush()
    log(f"beat_daemon.py started (PID={os.getpid()}, interval={INTERVAL_SEC}s, auto_ff_main={AUTO_FF_MAIN})")
    while True:
        try:
            beat_all()
        except Exception as e:
            log(f"LOOP_ERR: {e}")
        time.sleep(INTERVAL_SEC)


if __name__ == "__main__":
    sys.exit(main())
