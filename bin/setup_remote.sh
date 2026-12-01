#!/usr/bin/env bash
# One-command bootstrap for offloading Lean 4 + Mathlib compilation to a remote Linux homeserver.
#
# Usage:
#   bin/setup_remote.sh user@homeserver-ip [--port 22] [--identity ~/.ssh/id_ed25519] [--remote-dir ~/open-math-agents]

set -euo pipefail

if [ $# -lt 1 ]; then
  echo "Usage: $0 <user@homeserver> [--port 22] [--identity ~/.ssh/id_ed25519] [--remote-dir ~/open-math-agents]"
  exit 1
fi

SSH_HOST="$1"; shift
SSH_PORT=22
SSH_ID=""
REMOTE_OMA="${REMOTE_OMA_REPO:-~/open-math-agents}"
LOCAL_OMA="${OMA_REPO:-$HOME/open-math-agents}"

while [ $# -gt 0 ]; do
  case "$1" in
    --port) SSH_PORT="$2"; shift 2 ;;
    --identity) SSH_ID="$2"; shift 2 ;;
    --remote-dir) REMOTE_OMA="$2"; shift 2 ;;
    --local-oma) LOCAL_OMA="$2"; shift 2 ;;
    *) echo "Unknown flag: $1"; exit 1 ;;
  esac
done

UPSTREAM_COMMIT="$(python3 -c "import json; print(json.load(open('$LOCAL_OMA/data/catalog.json'))['meta']['upstreamCommit'])")"
SSH_OPTS=(-o BatchMode=yes -o ConnectTimeout=10 -p "$SSH_PORT")
[ -n "$SSH_ID" ] && SSH_OPTS+=(-i "$SSH_ID")

echo "==> [1/4] Checking homeserver SSH & hardware ($SSH_HOST)..."
ssh "${SSH_OPTS[@]}" "$SSH_HOST" '
  echo "Host: $(hostname) | OS: $(uname -srm) | CPUs: $(nproc)"
  awk "/MemTotal/{t=\$2} /MemAvailable/{a=\$2} END{printf \"RAM: %d MiB avail / %d MiB total\n\", a/1024, t/1024}" /proc/meminfo
'

echo "==> [2/4] Ensuring elan (Lean 4) is installed..."
ssh "${SSH_OPTS[@]}" "$SSH_HOST" '
  export PATH="$HOME/.elan/bin:$PATH"
  command -v git >/dev/null && command -v curl >/dev/null
  if ! command -v lake >/dev/null 2>&1; then
    curl -sSf https://raw.githubusercontent.com/leanprover/elan/master/elan-init.sh | sh -s -- -y --default-toolchain none
  fi
  echo "elan: $(elan --version)"
'

echo "==> [3/4] Syncing open-math-agents + formal-conjectures (${UPSTREAM_COMMIT:0:12}) & Mathlib .olean cache..."
ssh "${SSH_OPTS[@]}" "$SSH_HOST" "
  set -euo pipefail
  export PATH=\"\$HOME/.elan/bin:\$PATH\"
  OMA=$REMOTE_OMA
  FC=\"\$OMA/.oma/formal-conjectures\"
  if [ ! -d \"\$OMA/.git\" ]; then
    git clone https://github.com/lefttosolve2/open-math-agents \"\$OMA\"
    git -C \"\$OMA\" remote rename origin upstream
  else
    git -C \"\$OMA\" fetch --all --quiet
    git -C \"\$OMA\" merge --ff-only upstream/main --quiet 2>/dev/null || true
  fi
  mkdir -p \"\$OMA/.oma\"
  [ -d \"\$FC/.git\" ] || git clone --filter=blob:none https://github.com/google-deepmind/formal-conjectures \"\$FC\"
  git -C \"\$FC\" fetch --depth 1 origin $UPSTREAM_COMMIT 2>/dev/null || git -C \"\$FC\" fetch origin
  git -C \"\$FC\" checkout -q $UPSTREAM_COMMIT
  cd \"\$FC\"
  lake exe cache get
  mkdir -p OMAReductions OMAStatements
"

echo "==> [4/4] Running live remote Lean 4 sanity check..."
ssh "${SSH_OPTS[@]}" "$SSH_HOST" "
  export PATH=\"\$HOME/.elan/bin:\$PATH\"
  cd $REMOTE_OMA/.oma/formal-conjectures
  printf 'import Mathlib.Data.Nat.Prime.Basic\nexample : Nat.Prime 17 := by decide\n' > /tmp/lph_sanity.lean
  lake env lean /tmp/lph_sanity.lean
  rm -f /tmp/lph_sanity.lean
  echo 'REMOTE_LEAN_SANITY_OK'
"

echo "Done! Add '$SSH_HOST' to REMOTE_HOSTS in .env and run: bin/fast_check.sh --status"
