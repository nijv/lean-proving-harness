#!/usr/bin/env bash
# Drop-in `OMA_CHECK` wrapper around unmodified upstream `tools/check.sh`.
#
# Solves two major macOS / multi-agent bottlenecks without modifying any tracked file in `open-math-agents`:
#   1. Injects GNU Bash >= 4.4 (`/opt/homebrew/bin/bash`, fixing macOS Bash 3.2 `OPTS[@]: unbound variable` crash)
#      and `bin/timeout` (`portable_timeout.py`, fixing `timeout: command not found` with exact exit code 124).
#   2. Optional Remote Homeserver Offload (`OMA_REMOTE_CHECK=1`, default enabled when `REMOTE_HOSTS` is set):
#      Runs unmodified upstream `tools/check.sh` on an available homeserver slot (~15-25s vs 3-9.5 min locally on Mac),
#      automatically falling back to local execution if the homeserver is busy, unreachable, or returns `fault`.

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
export PATH="$SCRIPT_DIR:/opt/homebrew/bin:$HOME/.local/bin:$HOME/.elan/bin:$PATH"

if [ -f "$ROOT_DIR/.env" ]; then
  while IFS='=' read -r _k _v; do
    [[ -z "$_k" || "$_k" =~ ^[[:space:]]*# ]] && continue
    _k="$(echo "$_k" | xargs)"
    _v="${_v%\"}" ; _v="${_v#\"}"
    _v="${_v%\'}" ; _v="${_v#\'}"
    _v="${_v//\$HOME/$HOME}"
    [ -z "${!_k+x}" ] && export "$_k=$_v"
  done < "$ROOT_DIR/.env"
fi

OMA_REPO="${OMA_REPO:-$HOME/open-math-agents}"
REMOTE_OMA_REPO="${REMOTE_OMA_REPO:-~/open-math-agents}"
REMOTE_HOSTS_STR="${REMOTE_HOSTS:-}"
REMOTE_SLOTS="${REMOTE_SLOTS:-3}"
SLOT_PREFIX="${SLOT_PREFIX:-/tmp/oma}"
OMA_REMOTE_CHECK="${OMA_REMOTE_CHECK:-1}"

FILE="$1"
if [ -n "${2:-}" ]; then
  mkdir -p "$(dirname "$2")"
  OUT_VERDICT="$(cd "$(dirname "$2")" && pwd)/$(basename "$2")"
else
  OUT_VERDICT=""
fi

# Prefer GNU Bash >= 4.4 on macOS so upstream `OPTS=(); "${OPTS[@]}"` under `set -u` never crashes
BASH_BIN="bash"
if [ -x /opt/homebrew/bin/bash ]; then
  BASH_BIN="/opt/homebrew/bin/bash"
elif [ -x /usr/local/bin/bash ]; then
  BASH_BIN="/usr/local/bin/bash"
fi

run_local() {
  cd "$OMA_REPO"
  if [ -n "$OUT_VERDICT" ]; then
    OMA_FC="${OMA_FC:-$OMA_REPO/.oma/formal-conjectures}" exec "$BASH_BIN" "$OMA_REPO/tools/check.sh" "$REL_FILE" "$OUT_VERDICT"
  else
    OMA_FC="${OMA_FC:-$OMA_REPO/.oma/formal-conjectures}" exec "$BASH_BIN" "$OMA_REPO/tools/check.sh" "$REL_FILE"
  fi
}

REL_FILE="${FILE#$OMA_REPO/}"

if [ "$OMA_REMOTE_CHECK" != "1" ] || [ -z "$REMOTE_HOSTS_STR" ] || [ -z "$OUT_VERDICT" ]; then
  run_local
fi

CTL="/tmp/lph-ssh-ctl-%C"
SSH_OPTS=(-o BatchMode=yes -o ConnectTimeout=3 -o ServerAliveInterval=15 -o ControlMaster=auto -o "ControlPath=$CTL" -o ControlPersist=10m)

REMOTE=""
for _cand in $REMOTE_HOSTS_STR; do
  if timeout 4 ssh "${SSH_OPTS[@]}" "$_cand" true 2>/dev/null; then
    REMOTE="$_cand"
    break
  fi
done
[ -z "$REMOTE" ] && run_local

# Acquire a remote homeserver slot (wait up to 15s; otherwise run locally)
SLOT_DIR=""
for _try in $(seq 1 15); do
  for _s in $(seq 0 $((REMOTE_SLOTS - 1))); do
    _cand="${SLOT_PREFIX}_remote_slot_${_s}"
    if mkdir "$_cand" 2>/dev/null; then
      echo $$ > "$_cand/pid"
      SLOT_DIR="$_cand"
      break 2
    elif [ -f "$_cand/pid" ]; then
      _opid=$(cat "$_cand/pid" 2>/dev/null || echo "")
      if [ -n "$_opid" ] && ! kill -0 "$_opid" 2>/dev/null; then
        rm -rf "$_cand"
        if mkdir "$_cand" 2>/dev/null; then
          echo $$ > "$_cand/pid"
          SLOT_DIR="$_cand"
          break 2
        fi
      fi
    fi
  done
  sleep 1
done
[ -z "$SLOT_DIR" ] && run_local
trap '[ -n "$SLOT_DIR" ] && rm -rf "$SLOT_DIR"' EXIT

# Sync submission + any prerequisite statement/reduction + checker scripts/catalog to homeserver
PID_BASE="$(basename "$REL_FILE" .lean)"
SYNC_ITEMS=("tools/check.sh" "tools/lint.py" "tools/oma_audit.lean" "data/catalog.json")
[ -f "$OMA_REPO/data/extra.json" ] && SYNC_ITEMS+=("data/extra.json")
[ -f "$OMA_REPO/data/extra2.json" ] && SYNC_ITEMS+=("data/extra2.json")
[ -f "$OMA_REPO/data/extra3.json.gz" ] && SYNC_ITEMS+=("data/extra3.json.gz")
[ -f "$OMA_REPO/statements/${PID_BASE}.lean" ] && SYNC_ITEMS+=("statements/${PID_BASE}.lean")
if [[ "$PID_BASE" =~ ^(.+)\.R[0-9]+\.H[1-4]$ ]]; then
  _RID="${PID_BASE%.H*}"
  [ -f "$OMA_REPO/reductions/${_RID}.lean" ] && SYNC_ITEMS+=("reductions/${_RID}.lean")
fi

TAR_EXTRA=()
tar --version 2>/dev/null | grep -qi bsdtar && TAR_EXTRA=(--no-xattrs --no-mac-metadata)

REM_VERDICT="/tmp/lph_verdict_$$.json"
if [ -f "$OMA_REPO/$REL_FILE" ] && COPYFILE_DISABLE=1 tar "${TAR_EXTRA[@]}" -C "$OMA_REPO" -cf - "${SYNC_ITEMS[@]}" "$REL_FILE" 2>/dev/null | ssh "${SSH_OPTS[@]}" "$REMOTE" "cd $REMOTE_OMA_REPO && tar -xf -"; then
  echo "[oma_check] Running official tools/check.sh on HOMESERVER ($REMOTE, slot=$(basename "$SLOT_DIR")) for $REL_FILE" >&2
  ssh "${SSH_OPTS[@]}" "$REMOTE" "export PATH=\"\$HOME/.elan/bin:\$PATH\"; cd $REMOTE_OMA_REPO && bash tools/check.sh '$REL_FILE' '$REM_VERDICT'" >&2
  REM_RC=$?
  if scp -q "${SSH_OPTS[@]}" "$REMOTE:$REM_VERDICT" "$OUT_VERDICT" 2>/dev/null; then
    ssh "${SSH_OPTS[@]}" "$REMOTE" "rm -f '$REM_VERDICT'" 2>/dev/null || true
    V_STATUS=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("verdict",""))' "$OUT_VERDICT" 2>/dev/null || echo "")
    if [ "$V_STATUS" = "accepted" ] || [ "$V_STATUS" = "rejected" ]; then
      rm -rf "$SLOT_DIR"; SLOT_DIR=""
      exit $REM_RC
    fi
  fi
fi

echo "[oma_check] Remote check unavailable or faulted; falling back to local tools/check.sh..." >&2
rm -rf "$SLOT_DIR"; SLOT_DIR=""
run_local
