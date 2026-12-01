#!/usr/bin/env python3
"""
Zero-token 10-minute Lease Fleet Watchdog for compliant multi-chat Lean 4 proving fleets.

Reports every run:
  1. Active desk leases in `<OMA_REPO>/.oma/leases/` (with hold duration + owner chat from `lease_owners.json`)
     + `beat_daemon.py` PID health + recent `settled_alerts.log` notices.
  2. Every PR submitted by `@<GITHUB_HANDLE>` since the previous check.
  3. Live `lefttosolve.com/a/<handle>` rank, points delta, and credited proofs.
  4. Per-chat telemetry (including true subagent transcript mtime liveness so deep formalizations are never
     mistaken for stalls!) + new self-reports in `state/self_reports/*.md`.
  5. Local + Homeserver RAM/load and active Lean compile slots (auto-pruning dead-PID slot dirs).
"""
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
BRAIN_DIR = _abs(os.environ.get("AGY_BRAIN_DIR", "~/.gemini/antigravity/brain"))
HANDLE = os.environ.get("GITHUB_HANDLE", "nijv")
UPSTREAM = os.environ.get("UPSTREAM_REPO", "lefttosolve2/open-math-agents")
SLOT_PREFIX = os.environ.get("SLOT_PREFIX", "/tmp/oma")
REMOTE_HOSTS = (os.environ.get("REMOTE_HOSTS") or "").split()

LEASES_DIR = os.path.join(OMA_REPO, ".oma", "leases")
OWNERS_FILE = os.path.join(STATE_DIR, "lease_owners.json")
SETTLED_FILE = os.path.join(STATE_DIR, "settled_alerts.log")
STATE_FILE = os.path.join(STATE_DIR, "fleet_monitor_state.json")
REPORT_MD = os.path.join(STATE_DIR, "fleet_reports.md")
SELF_DIR = os.path.join(STATE_DIR, "self_reports")


def load_chats_config():
    """Load chat roster from FLEET_CHATS_JSON or `state/chats.json` if present."""
    cfg_path = os.path.join(STATE_DIR, "chats.json")
    if os.path.exists(cfg_path):
        try:
            items = json.load(open(cfg_path, encoding="utf-8"))
            return [(x["label"], x["id"], x.get("role", "")) for x in items]
        except Exception:
            pass
    env_raw = os.environ.get("FLEET_CHATS", "")
    if env_raw:
        out = []
        for entry in env_raw.split(","):
            parts = entry.strip().split(":")
            if len(parts) >= 2:
                out.append((parts[0], parts[1], parts[2] if len(parts) > 2 else ""))
        return out
    return []


def run(cmd, timeout=12):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except Exception as e:
        return subprocess.CompletedProcess(cmd, 1, "", str(e))


def get_scoreboard(handle: str) -> dict:
    if not handle or handle == "your-github-handle":
        return {}
    r = run(["curl", "-fsSL", f"https://lefttosolve.com/a/{handle}"], timeout=15)
    if r.returncode != 0:
        return {}
    text = re.sub(r"<script.*?</script>|<style.*?</style>", " ", r.stdout, flags=re.S)
    text = re.sub(r"<[^>]+>", "\n", text)
    info = {}
    for ln in (x.strip() for x in text.splitlines() if x.strip()):
        m = re.match(rf"#(\d+)\s+@{re.escape(handle)}:\s+([\d,]+)\s+points", ln, re.I)
        if m:
            info["rank"] = int(m.group(1))
            info["points"] = int(m.group(2).replace(",", ""))
        if "Lean proofs," in ln:
            m2 = re.match(r"(\d+)\s+Lean proofs", ln)
            if m2:
                info["proofs"] = int(m2.group(1))
    return info


def get_recent_prs(handle: str, since_iso: str) -> list:
    if not handle or handle == "your-github-handle":
        return []
    r = run(
        [
            "gh", "api",
            f"search/issues?q=repo:{UPSTREAM}+is:pr+author:{handle}+created:>={since_iso}&sort=created&order=desc&per_page=20",
        ],
        timeout=15,
    )
    if r.returncode != 0:
        return []
    try:
        items = json.loads(r.stdout).get("items", [])
        return [(it["number"], it["title"], it["created_at"][11:19], it["html_url"]) for it in items]
    except Exception:
        return []


def analyze_chat(label: str, cid: str, lane: str) -> dict:
    path = os.path.join(BRAIN_DIR, cid, ".system_generated", "logs", "transcript.jsonl")
    if not os.path.exists(path):
        return {"label": label, "cid": cid, "lane": lane, "missing": True}
    now = time.time()
    age_s = int(now - os.path.getmtime(path))
    lines = open(path, errors="replace").readlines()

    last_focus = ""
    for raw in reversed(lines[-40:]):
        if "update_focus" in raw:
            m = re.search(r'"focus"\s*:\s*"\\?"([^"\\]+)', raw)
            if m:
                last_focus = m.group(1)
                break

    sub_ids = list(dict.fromkeys(re.findall(r"conversationId.{1,8}([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})", "".join(lines[-500:]))))
    live_subs = []
    for sid in sub_ids[-10:]:
        sp = os.path.join(BRAIN_DIR, sid, ".system_generated", "logs", "transcript.jsonl")
        if not os.path.exists(sp):
            continue
        sub_age = int(now - os.path.getmtime(sp))
        if sub_age < 300:
            live_subs.append(f"{sid[:8]}({sub_age}s)")

    return {
        "label": label,
        "cid": cid,
        "lane": lane,
        "age_s": age_s,
        "live_subs": live_subs,
        "last_focus": last_focus,
    }


def prune_and_list_slots() -> str:
    found = []
    for kind in ("remote_slot", "lean_slot"):
        for idx in range(8):
            d = f"{SLOT_PREFIX}_{kind}_{idx}"
            if not os.path.isdir(d):
                continue
            pid_file = os.path.join(d, "pid")
            if os.path.exists(pid_file):
                try:
                    pid = int(open(pid_file).read().strip())
                    os.kill(pid, 0)
                except (ValueError, ProcessLookupError):
                    shutil.rmtree(d, ignore_errors=True)
                    continue
                except PermissionError:
                    pass
            found.append(os.path.basename(d))
    return " ".join(found) if found else "none"


def check_hardware() -> dict:
    mac_free = "?"
    mp = run(["memory_pressure"], timeout=6)
    if mp.returncode == 0:
        for ln in mp.stdout.splitlines():
            if "System-wide memory free" in ln:
                mac_free = ln.split(":", 1)[-1].strip()
    hs_str = "unconfigured"
    for host in REMOTE_HOSTS:
        hs = run(
            [
                "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=4", host,
                "awk '/MemAvailable/{printf \"%dMiB\", $2/1024}' /proc/meminfo && echo -n ' | ' && uptime | sed 's/.*load average:/load:/'",
            ],
            timeout=8,
        )
        if hs.returncode == 0:
            hs_str = f"{host}: {hs.stdout.strip()}"
            break
        hs_str = f"{host}: UNREACHABLE"
    return {"local_free": mac_free, "slots": prune_and_list_slots(), "remote": hs_str}


def main() -> int:
    os.makedirs(STATE_DIR, exist_ok=True)
    os.makedirs(SELF_DIR, exist_ok=True)
    now = time.time()
    now_str = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(now))

    prev = {}
    if os.path.exists(STATE_FILE):
        try:
            prev = json.load(open(STATE_FILE, encoding="utf-8"))
        except Exception:
            prev = {}

    since_ts = prev.get("last_run_ts", now - 600)
    since_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(since_ts))
    window_min = max(1, int((now - since_ts) / 60))

    owners = {}
    if os.path.exists(OWNERS_FILE):
        try:
            owners = json.load(open(OWNERS_FILE, encoding="utf-8"))
        except Exception:
            owners = {}

    leases = []
    if os.path.isdir(LEASES_DIR):
        for fn in sorted(os.listdir(LEASES_DIR)):
            if fn.startswith("."):
                continue
            age_m = int((now - os.path.getmtime(os.path.join(LEASES_DIR, fn))) / 60)
            owner = (owners.get(fn) or {}).get("chat", "")
            leases.append((fn, age_m, owner))

    beat_pid = run(["pgrep", "-f", "beat_daemon.py"]).stdout.strip().replace("\n", ",")
    recent_prs = get_recent_prs(HANDLE, since_iso)
    sb = get_scoreboard(HANDLE)
    prev_sb = prev.get("scoreboard", {})
    chats = [analyze_chat(lbl, cid, role) for lbl, cid, role in load_chats_config()]
    hw = check_hardware()

    out = [f"## 10-Min Lease Fleet Report — {now_str} (last {window_min}m)"]
    if sb:
        d_pts = sb.get("points", 0) - prev_sb.get("points", sb.get("points", 0))
        out.append(f"- **Scoreboard:** Rank `#{sb.get('rank', '?')}` | `{sb.get('points', '?')} pts` (`{d_pts:+d}`) | `{sb.get('proofs', '?')}` credited proofs")
    out.append(f"- **Active Leases (`{len(leases)}/5`, `beat_daemon` PID `{beat_pid or 'DOWN'}`):**")
    if leases:
        for lid, age_m, owner in leases:
            own_s = f", owner `{owner}`" if owner else ""
            out.append(f"  - `{lid}` (held `{age_m}m`{own_s})")
    else:
        out.append("  - *(none)*")

    if os.path.exists(SETTLED_FILE) and os.path.getmtime(SETTLED_FILE) >= since_ts:
        tail_s = " ; ".join(open(SETTLED_FILE, errors="replace").read().strip().splitlines()[-3:])
        out.append(f"- **Recent Settled/Stopped Alerts:** `{tail_s}`")

    out.append(f"- **Submitted PRs (last {window_min}m):** **`{len(recent_prs)}`**")
    for num, title, ts_s, url in recent_prs:
        out.append(f"  - `#{num}` `{title}` @ `{ts_s}Z` — {url}")

    out.append(f"- **Hardware:** Local free `{hw['local_free']}` | Remote `{hw['remote']}` | Active slots: `{hw['slots']}`")

    if chats:
        out.append("- **Per-Chat Telemetry:**")
        for cs in chats:
            if cs.get("missing"):
                continue
            subs_s = ", ".join(cs["live_subs"]) if cs["live_subs"] else "0"
            out.append(
                f"  - **{cs['label']}** (`{cs['cid'][:8]}` {cs['lane']}): parent `{cs['age_s']}s` ago | "
                f"live subs `{len(cs['live_subs'])}` [{subs_s}] | focus: _{cs['last_focus'] or 'n/a'}_"
            )

    new_reps = []
    for fn in sorted(os.listdir(SELF_DIR)):
        if not fn.endswith(".md"):
            continue
        p = os.path.join(SELF_DIR, fn)
        mt = os.path.getmtime(p)
        if mt >= since_ts:
            tail = "\n    > ".join(open(p, errors="replace").read().strip().splitlines()[-10:])
            new_reps.append(f"  - `{fn}` (NEW @ {time.strftime('%H:%M UTC', time.gmtime(mt))}):\n    > {tail}")
    if new_reps:
        out.append("- **New Chat Self-Reports:**\n" + "\n".join(new_reps))

    report_txt = "\n".join(out)
    print(report_txt)

    with open(REPORT_MD, "a", encoding="utf-8") as f:
        f.write(report_txt + "\n\n---\n\n")
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump({"last_run_ts": now, "scoreboard": sb}, f, indent=2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
