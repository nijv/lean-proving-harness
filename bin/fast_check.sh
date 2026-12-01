#!/usr/bin/env bash
# Fast, RAM-safe Lean 4 verifier with automatic N-remote + M-local spillover load-balancing.
#
# Usage:
#   bin/fast_check.sh <proof_file.lean> <problem_id> [scratch|final|lint]
#   bin/fast_check.sh --status
#
# Battle-tested across 350+ PRs (including 106 compliant PRs / 4,240 pts in 16.6h):
#   1. Isolated zero-RAM static lint (tools/lint.py) + 256 KiB cap + early scratch warnings (>180 KiB / lint syntax).
#   2. Exact parity with upstream tools/check.sh:
#      - Statement/reduction type-guard injection + #print axioms audit.
#      - `autoImplicit = true` on OMAStatements/OMAReductions libraries + strict `-DautoImplicit=false` on reductions/statements.
#      - Auto-extracts newly merged `statements/<id>.lean` from `upstream/main` when local `main` lags.
#   3. Dual-route homeserver auto-detection (LAN IP first for zero 12h expiry, Tailscale fallback, 60s cached probe).
#   4. 5-slot spillover scheduler with `REMOTE_WAIT_SEC` preference (waits up to 8s for a 10–20x faster remote slot
#      before spilling over to local Mac Lean) + stale-PID recovery.
#   5. Process-group-safe `portable_timeout.py` (kills both `lake` and child `lean`, zero 18-min runaway orphans)
#      + wall-clock / queue-wait telemetry and >90s kernel `decide`/`whnf` bottleneck warnings.

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
export PATH="$SCRIPT_DIR:/opt/homebrew/bin:$HOME/.local/bin:$HOME/.elan/bin:$PATH"

# Load optional .env without clobbering explicit environment overrides
if [ -f "$ROOT_DIR/.env" ]; then
  while IFS='=' read -r _k _v; do
    [[ -z "$_k" || "$_k" =~ ^[[:space:]]*# ]] && continue
    _k="$(echo "$_k" | xargs)"
    _v="${_v%\"}" ; _v="${_v#\"}"
    _v="${_v%\'}" ; _v="${_v#\'}"
    _v="${_v//\$HOME/$HOME}"
    if [ -z "${!_k+x}" ]; then
      export "$_k=$_v"
    fi
  done < "$ROOT_DIR/.env"
fi

OMA_REPO="${OMA_REPO:-$HOME/open-math-agents}"
STATE_DIR="${HARNESS_STATE_DIR:-$ROOT_DIR/state}"
[[ "$STATE_DIR" != /* ]] && STATE_DIR="$ROOT_DIR/$STATE_DIR"
REMOTE_OMA_REPO="${REMOTE_OMA_REPO:-~/open-math-agents}"
REMOTE_HOSTS_STR="${REMOTE_HOSTS:-}"
REMOTE_SLOTS="${REMOTE_SLOTS:-3}"
LOCAL_SLOTS="${LOCAL_SLOTS:-2}"
REMOTE_WAIT_SEC="${REMOTE_WAIT_SEC:-8}"
REMOTE_CACHE_TTL="${REMOTE_CACHE_TTL:-60}"
MAX_PROOF_BYTES="${MAX_PROOF_BYTES:-262144}"
WARN_PROOF_BYTES="${WARN_PROOF_BYTES:-184320}"
SCRATCH_TIMEOUT_SEC="${SCRATCH_TIMEOUT_SEC:-180}"
FINAL_TIMEOUT_SEC="${FINAL_TIMEOUT_SEC:-420}"
SLOT_PREFIX="${SLOT_PREFIX:-/tmp/oma}"

CTL="/tmp/lph-ssh-ctl-%C"
SSH_OPTS=(-o BatchMode=yes -o ConnectTimeout=3 -o ServerAliveInterval=15 -o ControlMaster=auto -o "ControlPath=$CTL" -o ControlPersist=10m)
REMOTE_CACHE="/tmp/lph_remote_host"

prune_stale_slots() {
  local prefix="$1" count="$2" _s _cand _opid
  for _s in $(seq 0 $((count + 2))); do
    _cand="${prefix}_${_s}"
    if [ -d "$_cand" ] && [ -f "$_cand/pid" ]; then
      _opid=$(cat "$_cand/pid" 2>/dev/null || echo "")
      if [ -n "$_opid" ] && ! kill -0 "$_opid" 2>/dev/null; then
        rm -rf "$_cand"
      fi
    fi
  done
}

if [ "${1:-}" = "--status" ]; then
  prune_stale_slots "${SLOT_PREFIX}_remote_slot" "$REMOTE_SLOTS"
  prune_stale_slots "${SLOT_PREFIX}_lean_slot" "$LOCAL_SLOTS"
  echo "=== Lean Proving Harness — Slot & Host Status ==="
  echo "Cached remote host : $(cat "$REMOTE_CACHE" 2>/dev/null || echo "(unprobed)")"
  echo "Remote slots (0..$((REMOTE_SLOTS - 1))): $(ls -d ${SLOT_PREFIX}_remote_slot_* 2>/dev/null | wc -l | tr -d ' ')/$REMOTE_SLOTS active (wait=${REMOTE_WAIT_SEC}s before spillover)"
  echo "Local slots  (0..$((LOCAL_SLOTS - 1))): $(ls -d ${SLOT_PREFIX}_lean_slot_* 2>/dev/null | wc -l | tr -d ' ')/$LOCAL_SLOTS active"
  exit 0
fi

if [ $# -lt 2 ]; then
  echo "Usage: $0 <proof_file.lean> <problem_id> [scratch|final|lint]"
  exit 2
fi

FILE="$1"
PID="$2"
MODE="${3:-scratch}"
[ "$MODE" = "--lint-only" ] && MODE="lint"

if [ ! -f "$FILE" ]; then
  echo "ERROR: file not found: $FILE"
  exit 2
fi

BYTES=$(wc -c < "$FILE" | tr -d ' ')
HEADROOM=$((MAX_PROOF_BYTES - BYTES))
if [ "$BYTES" -gt "$MAX_PROOF_BYTES" ]; then
  echo "ERROR: file too large (${BYTES} bytes > ${MAX_PROOF_BYTES} limit; over by $((-HEADROOM)) B). Compact before checking."
  exit 1
fi

# Auto-fetch newly merged statement from upstream/main if missing in working tree
if [ ! -f "$OMA_REPO/statements/${PID}.lean" ] && [ ! -f "$STATE_DIR/statements/${PID}.lean" ]; then
  if git -C "$OMA_REPO" cat-file -e "upstream/main:statements/${PID}.lean" 2>/dev/null; then
    mkdir -p "$STATE_DIR/statements"
    git -C "$OMA_REPO" show "upstream/main:statements/${PID}.lean" > "$STATE_DIR/statements/${PID}.lean" 2>/dev/null || true
  fi
fi

# 1. Static lint locally in an isolated temp dir (instant, 0 RAM, parallel-safe)
TMP_LINT_DIR="$(mktemp -d /tmp/lph_lint.XXXXXX)"
mkdir -p "$TMP_LINT_DIR/proofs" "$TMP_LINT_DIR/reductions" "$TMP_LINT_DIR/statements"
ln -s "$OMA_REPO/data" "$TMP_LINT_DIR/data"
ln -s "$OMA_REPO/tools" "$TMP_LINT_DIR/tools"
if [ -f "$OMA_REPO/statements/${PID}.lean" ]; then
  ln -s "$OMA_REPO/statements/${PID}.lean" "$TMP_LINT_DIR/statements/${PID}.lean"
elif [ -f "$STATE_DIR/statements/${PID}.lean" ]; then
  ln -s "$STATE_DIR/statements/${PID}.lean" "$TMP_LINT_DIR/statements/${PID}.lean"
fi
if [[ "$PID" =~ ^(.+)\.R[0-9]+\.H[1-4]$ ]]; then
  _RID="${PID%.H*}"
  [ -f "$OMA_REPO/reductions/${_RID}.lean" ] && ln -s "$OMA_REPO/reductions/${_RID}.lean" "$TMP_LINT_DIR/reductions/${_RID}.lean"
fi
if [[ "$PID" =~ \.R[0-9]+$ ]]; then
  LINT_REL="reductions/${PID}.lean"
else
  LINT_REL="proofs/${PID}.lean"
fi
cp "$FILE" "$TMP_LINT_DIR/$LINT_REL"
LINT_OUT=$(cd "$TMP_LINT_DIR" && python3 -I tools/lint.py "$LINT_REL" data/catalog.json 2>&1)
LINT_RC=$?
rm -rf "$TMP_LINT_DIR"

if [ "$MODE" = "lint" ]; then
  if [ $LINT_RC -ne 0 ]; then
    echo "LINT_FAILED (${BYTES}/${MAX_PROOF_BYTES} B, headroom ${HEADROOM} B): $LINT_OUT"
    exit 1
  fi
  echo "LINT_OK (${BYTES}/${MAX_PROOF_BYTES} B, headroom ${HEADROOM} B): $LINT_OUT"
  exit 0
fi

if [ "$MODE" = "final" ] && [ $LINT_RC -ne 0 ]; then
  echo "LINT_FAILED (${BYTES}/${MAX_PROOF_BYTES} B): $LINT_OUT"
  exit 1
elif [ "$MODE" = "scratch" ]; then
  if [ "$BYTES" -ge "$WARN_PROOF_BYTES" ]; then
    echo "[size warning] ${BYTES}/${MAX_PROOF_BYTES} B (headroom: ${HEADROOM} B — keep <256 KiB before final!)"
  fi
  if [ $LINT_RC -ne 0 ]; then
    echo "[lint warning] $LINT_OUT"
  fi
fi

MODULE=""
THM=""
FTYPE=""
GUARD=""
if [ $LINT_RC -eq 0 ]; then
  read -r MODULE THM FTYPE <<< "$(python3 -c 'import json,sys; d=json.loads(sys.argv[1]); print(d.get("imports",""), d.get("theorem",""), d.get("type",""))' "$LINT_OUT")"
  GUARD=$(python3 -c '
import json, sys
d = json.loads(sys.argv[1]); t = d.get("target") or ""; th = d.get("theorem") or ""; ty = d.get("type")
if not t or not th or ty == "statement": sys.exit()
root = ("type_of% @_root_." + t[len("type_of% @"):]) if t.startswith("type_of% @") else ("_root_." + t)
if ty == "reduction":
    ns = th[: -len(".main")]
    chain = "".join("_root_.%s.H%d → " % (ns, i) for i in range(1, len(d.get("hypotheses") or []) + 1))
    print("example : %s%s := _root_.%s" % (chain, root, th))
elif d.get("skipAxiomsOf"):
    print("example : _root_.%s = _root_.OMA.answer → %s := _root_.%s" % (d["skipAxiomsOf"][0], root, th))
elif th.endswith(".disproof"):
    print("example : ¬ (%s) := _root_.%s" % (root, th))
else:
    print("example : %s := _root_.%s" % (root, th))
' "$LINT_OUT")
else
  # Fallback module extraction for scratch drafts that do not pass full lint yet
  MODULE=$(awk '/^import /{print $2; exit}' "$FILE")
fi

# 2. Cached dual-route homeserver reachability probe (LAN first, Tailscale fallback)
USE_REMOTE=0
REMOTE=""
if [ "${OMA_USE_REMOTE:-1}" = "1" ] && [ -n "$REMOTE_HOSTS_STR" ]; then
  CACHED_HOST=""
  if [ -f "$REMOTE_CACHE" ]; then
    NOW_S=$(date +%s)
    MTIME_S=$(stat -f %m "$REMOTE_CACHE" 2>/dev/null || stat -c %Y "$REMOTE_CACHE" 2>/dev/null || echo 0)
    if [ $((NOW_S - MTIME_S)) -lt "$REMOTE_CACHE_TTL" ]; then
      CACHED_HOST=$(cat "$REMOTE_CACHE" 2>/dev/null || echo "")
    fi
  fi
  if [ -n "$CACHED_HOST" ]; then
    if [ "$CACHED_HOST" != "LOCAL" ]; then
      REMOTE="$CACHED_HOST"
      USE_REMOTE=1
    fi
  else
    FOUND_HOST="LOCAL"
    for _cand in $REMOTE_HOSTS_STR; do
      if timeout 4 ssh "${SSH_OPTS[@]}" "$_cand" true 2>/dev/null; then
        FOUND_HOST="$_cand"
        break
      fi
    done
    printf '%s\n' "$FOUND_HOST" > "$REMOTE_CACHE" 2>/dev/null || true
    if [ "$FOUND_HOST" != "LOCAL" ]; then
      REMOTE="$FOUND_HOST"
      USE_REMOTE=1
    fi
  fi
fi

# Build wrapped file with guard + axiom print in final mode
WRAPPED="$(mktemp /tmp/lph_chk.XXXXXX)"
cp "$FILE" "$WRAPPED"
if [ "$MODE" = "final" ] && [ -n "$THM" ]; then
  printf '\n%s\n#print axioms %s\n' "$GUARD" "$THM" >> "$WRAPPED"
fi

# Locate imported statement or reduction source for conditional sync
SYNC_SRC=""
SYNC_DEST_REL=""
if [[ "$MODULE" == OMAStatements.S_* ]]; then
  if [ -f "$OMA_REPO/statements/${PID}.lean" ]; then
    SYNC_SRC="$OMA_REPO/statements/${PID}.lean"
  elif [ -f "$STATE_DIR/statements/${PID}.lean" ]; then
    SYNC_SRC="$STATE_DIR/statements/${PID}.lean"
  fi
  SYNC_DEST_REL="OMAStatements/${MODULE#OMAStatements.}.lean"
elif [[ "$MODULE" == OMAReductions.R_* ]]; then
  RED_ID="${PID%.H*}"
  SYNC_SRC="$OMA_REPO/reductions/${RED_ID}.lean"
  SYNC_DEST_REL="OMAReductions/${MODULE#OMAReductions.}.lean"
fi

TIMEOUT_SEC="$SCRATCH_TIMEOUT_SEC"
[ "$MODE" = "final" ] && TIMEOUT_SEC="$FINAL_TIMEOUT_SEC"

LEAN_EXTRA_OPTS=()
case "$FTYPE" in
  reduction|statement) LEAN_EXTRA_OPTS=(-DautoImplicit=false -DrelaxedAutoImplicit=false) ;;
esac
LEAN_EXTRA_STR="${LEAN_EXTRA_OPTS[*]:-}"

# 3. Unified spillover scheduler (waits up to REMOTE_WAIT_SEC for fast homeserver before local spillover)
SLOT_DIR=""
EXEC_TARGET=""
T_QUEUE_START=$(date +%s)

try_acquire_slot() {
  local prefix="$1"
  local count="$2"
  [ "$count" -le 0 ] && return 1
  local _s _cand _opid
  for _s in $(seq 0 $((count - 1))); do
    _cand="${prefix}_${_s}"
    if mkdir "$_cand" 2>/dev/null; then
      echo $$ > "$_cand/pid"
      SLOT_DIR="$_cand"
      return 0
    elif [ -f "$_cand/pid" ]; then
      _opid=$(cat "$_cand/pid" 2>/dev/null || echo "")
      if [ -n "$_opid" ] && ! kill -0 "$_opid" 2>/dev/null; then
        rm -rf "$_cand"
        if mkdir "$_cand" 2>/dev/null; then
          echo $$ > "$_cand/pid"
          SLOT_DIR="$_cand"
          return 0
        fi
      fi
    fi
  done
  return 1
}

trap '[ -n "$SLOT_DIR" ] && rm -rf "$SLOT_DIR"; rm -f "$WRAPPED"' EXIT

for _try in $(seq 1 600); do
  if [ $USE_REMOTE -eq 1 ] && try_acquire_slot "${SLOT_PREFIX}_remote_slot" "$REMOTE_SLOTS"; then
    EXEC_TARGET="REMOTE"
    break
  fi
  if { [ $USE_REMOTE -eq 0 ] || [ "$_try" -gt "$REMOTE_WAIT_SEC" ]; } && try_acquire_slot "${SLOT_PREFIX}_lean_slot" "$LOCAL_SLOTS"; then
    EXEC_TARGET="LOCAL"
    break
  fi
  sleep 1
done

if [ -z "$EXEC_TARGET" ]; then
  echo "ERROR: timed out waiting for any Lean slot (${REMOTE_SLOTS} remote + ${LOCAL_SLOTS} local)"
  exit 1
fi

T_COMPILE_START=$(date +%s)
QUEUE_WAIT_S=$((T_COMPILE_START - T_QUEUE_START))

ensure_lakefile_libs_py='
import sys
for lib in ("OMAStatements", "OMAReductions"):
    opts = "leanOptions = { autoImplicit = true, relaxedAutoImplicit = true }"
    globs = "globs = [\"%s.+\"]" % lib
    text = open("lakefile.toml", encoding="utf-8").read()
    if "name = \"%s\"" % lib not in text:
        text += "\n[[lean_lib]]\nname = \"%s\"\n%s\n%s\n" % (lib, globs, opts)
        open("lakefile.toml", "w", encoding="utf-8").write(text)
    elif globs + "\n" + opts not in text:
        text = text.replace(globs + "\n", globs + "\n" + opts + "\n", 1)
        open("lakefile.toml", "w", encoding="utf-8").write(text)
'

if [ "$EXEC_TARGET" = "REMOTE" ]; then
  echo "[fast_check] target=HOMESERVER ($REMOTE, slot=$(basename "$SLOT_DIR"), qwait=${QUEUE_WAIT_S}s, size=${BYTES}/${MAX_PROOF_BYTES}B) mode=$MODE mod=$MODULE"
  REM_SUB="/tmp/lph_sub_$$.lean"
  scp -q "${SSH_OPTS[@]}" "$WRAPPED" "$REMOTE:$REM_SUB"
  if [ -n "$SYNC_SRC" ] && [ -f "$SYNC_SRC" ]; then
    REM_DEST="${REMOTE_OMA_REPO}/.oma/formal-conjectures/${SYNC_DEST_REL}"
    LOCAL_HASH=$(shasum -a 256 "$SYNC_SRC" | awk '{print $1}')
    REM_HASH=$(ssh "${SSH_OPTS[@]}" "$REMOTE" "sha256sum $REM_DEST 2>/dev/null | awk '{print \$1}'" 2>/dev/null || echo "")
    if [ "$LOCAL_HASH" != "$REM_HASH" ]; then
      ssh "${SSH_OPTS[@]}" "$REMOTE" "mkdir -p \$(dirname $REM_DEST)"
      scp -q "${SSH_OPTS[@]}" "$SYNC_SRC" "$REMOTE:$REM_DEST"
    fi
  fi
  OUT=$(ssh "${SSH_OPTS[@]}" "$REMOTE" "export PATH=\"\$HOME/.elan/bin:\$PATH\"; cd ${REMOTE_OMA_REPO}/.oma/formal-conjectures && \
    python3 -c $(printf '%q' "$ensure_lakefile_libs_py") && \
    if [ -n '$MODULE' ] && [ '$MODULE' != 'Mathlib' ]; then \
      MOD_PATH=\$(printf '%s' '$MODULE' | tr '.' '/'); \
      OLEAN=\".lake/build/lib/lean/\${MOD_PATH}.olean\"; \
      SRC_MOD=\"\${MOD_PATH}.lean\"; \
      if [ ! -f \"\$OLEAN\" ] || [ \"\$SRC_MOD\" -nt \"\$OLEAN\" ]; then \
        timeout 300 lake build '$MODULE' 2>&1 || exit 2; \
      fi; \
    fi; \
    timeout $TIMEOUT_SEC lake env lean $LEAN_EXTRA_STR '$REM_SUB' 2>&1; RC=\$?; rm -f '$REM_SUB'; exit \$RC" 2>&1)
  RC=$?
else
  echo "[fast_check] target=LOCAL (slot=$(basename "$SLOT_DIR"), qwait=${QUEUE_WAIT_S}s, size=${BYTES}/${MAX_PROOF_BYTES}B) mode=$MODE mod=$MODULE"
  FC="$OMA_REPO/.oma/formal-conjectures"
  if [ -n "$SYNC_SRC" ] && [ -f "$SYNC_SRC" ]; then
    DEST="$FC/$SYNC_DEST_REL"
    mkdir -p "$(dirname "$DEST")"
    cmp -s "$SYNC_SRC" "$DEST" 2>/dev/null || cp "$SYNC_SRC" "$DEST"
  fi
  OUT=$(cd "$FC" && \
    python3 -c "$ensure_lakefile_libs_py" && \
    if [ -n "$MODULE" ] && [ "$MODULE" != "Mathlib" ]; then \
      MOD_PATH=$(printf '%s' "$MODULE" | tr '.' '/'); \
      OLEAN=".lake/build/lib/lean/${MOD_PATH}.olean"; \
      SRC_MOD="${MOD_PATH}.lean"; \
      if [ ! -f "$OLEAN" ] || [ "$SRC_MOD" -nt "$OLEAN" ]; then \
        timeout 300 lake build "$MODULE" 2>&1 || exit 2; \
      fi; \
    fi; \
    timeout "$TIMEOUT_SEC" lake env lean "${LEAN_EXTRA_OPTS[@]}" "$WRAPPED" 2>&1)
  RC=$?
fi

COMPILE_S=$(( $(date +%s) - T_COMPILE_START ))
[ -n "$SLOT_DIR" ] && rm -rf "$SLOT_DIR" && SLOT_DIR=""
rm -f "$WRAPPED"

if [ "$COMPILE_S" -ge 90 ]; then
  echo "[perf warning] compile took ${COMPILE_S}s (>90s). Avoid >100k-step unchunked \`decide +kernel\` (superlinear m_whnf wall) or `[Field F]` `MvPolynomial` diamonds."
fi

if [ $RC -eq 124 ]; then
  echo "COMPILE_TIMEOUT (exceeded ${TIMEOUT_SEC}s on $EXEC_TARGET; process group killed cleanly):"
  echo "$OUT" | tail -n 40
  exit 124
fi

if [ $RC -ne 0 ]; then
  echo "COMPILE_FAILED (rc=$RC, ${COMPILE_S}s on $EXEC_TARGET):"
  echo "$OUT" | head -n 60
  exit $RC
fi

if [ "$MODE" = "final" ]; then
  if printf '%s\n' "$OUT" | grep -aE "(^|:)[0-9]+:[0-9]+: error" >/dev/null; then
    echo "COMPILE_ERRORS (${COMPILE_S}s):"
    echo "$OUT" | head -n 60
    exit 1
  fi
  AX_OK=$(printf '%s' "$OUT" | python3 -c '
import re, sys
log, thm = sys.stdin.read(), sys.argv[1]
if re.search(r"'\''%s'\'' does not depend on any axioms" % re.escape(thm), log):
    print("OK"); sys.exit(0)
m = re.search(r"'\''%s'\'' depends on axioms: \[(.*?)\]" % re.escape(thm), log, re.S)
if not m:
    print("NOAX"); sys.exit(1)
ax = {a.strip() for a in m.group(1).replace("\n"," ").split(",") if a.strip()}
bad = ax - {"propext", "Classical.choice", "Quot.sound"}
if bad:
    print("BAD:" + ",".join(sorted(bad))); sys.exit(1)
print("OK"); sys.exit(0)
' "$THM")
  if [ "$AX_OK" != "OK" ]; then
    echo "AXIOM_FAILED ($AX_OK):"
    echo "$OUT" | tail -n 30
    exit 1
  fi
  echo "FINAL_PASS: lint OK, kernel OK, axioms OK ($THM) [${COMPILE_S}s on $EXEC_TARGET, ${BYTES}B]"
  exit 0
else
  echo "SCRATCH_PASS [${COMPILE_S}s on $EXEC_TARGET, ${BYTES}/${MAX_PROOF_BYTES}B]"
  echo "$OUT" | head -n 30
  exit 0
fi
