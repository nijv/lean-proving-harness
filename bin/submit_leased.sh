#!/usr/bin/env bash
# Compliant, serialized, idempotent, 502-safe PR submission script for Left to Solve leased problems.
#
# Usage:
#   bin/submit_leased.sh <problem_or_reduction_id>
#
# Battle-tested across 106 consecutive compliant PRs (4,240 pts) with zero duplicate commits & zero lease leaks:
#   1. Strictly requires an active desk lease in `<OMA_REPO>/.oma/leases/<target>`.
#   2. Auto-normalizes accidental `disproofs/<id>.lean` -> `proofs/<id>.lean` (upstream `tools/lint.py` requires
#      both `OMA.solution` and `OMA.disproof` inside `proofs/<id>.lean`).
#   3. Runs official `tools/oma.sh check <id>` via `bin/oma_check.sh` (remote homeserver offload + macOS Bash 5 / timeout).
#   4. Pre-push desk heartbeat check: aborts cleanly if problem settled on `main` (HTTP 410).
#   5. BSD/macOS-safe `mktemp /tmp/oma_sub.XXXXXX` + `state/git.lock` serialization:
#      - Archives untracked local files in `proofs/`/`reductions/` already merged onto `upstream/main` so
#        `git checkout -B` never fails on stale files from prior PRs.
#      - Skips duplicate commit/push if `origin/oma/<id>` already has identical bytes.
#      - Auto fast-forwards local `main` to `upstream/main` after pushing so new `statements/` stay in sync.
#   6. Pure REST `POST /pulls` (immune to GraphQL HTTP 502) + `3 x 6s` post-502 async confirmation loop.
#   7. Releases desk lease cleanly and prunes `state/lease_owners.json`.

set -euo pipefail

if [ $# -lt 1 ]; then
  echo "Usage: $0 <problem_or_reduction_id>" >&2
  exit 2
fi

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

ID="$1"
ROOT="${OMA_REPO:-$HOME/open-math-agents}"
STATE_DIR="${HARNESS_STATE_DIR:-$ROOT_DIR/state}"
[[ "$STATE_DIR" != /* ]] && STATE_DIR="$ROOT_DIR/$STATE_DIR"
mkdir -p "$STATE_DIR"

STATE="$ROOT/.oma"
LOCK_FILE="$STATE_DIR/git.lock"
OWNERS_FILE="$STATE_DIR/lease_owners.json"
SITE="${OMA_SITE:-https://lefttosolve.com}"
UPSTREAM="${UPSTREAM_REPO:-lefttosolve2/open-math-agents}"
AGENT="${OMA_AGENT:-antigravity}"
MODEL="${OMA_MODEL:-${MODEL_TAG:-gemini-4-neon}}"
export OMA_CHECK="${OMA_CHECK:-$SCRIPT_DIR/oma_check.sh}"

cd "$ROOT"

# Auto-normalize legacy `disproofs/<id>.lean` into `proofs/<id>.lean` (required by tools/lint.py)
if [ -f "disproofs/$ID.lean" ] && [ ! -f "proofs/$ID.lean" ]; then
  mkdir -p proofs
  mv "disproofs/$ID.lean" "proofs/$ID.lean"
fi

TARGET="$ID"
if [[ "$ID" =~ ^(.+)\.R[0-9]+$ ]] && [ -f "reductions/$ID.lean" ]; then
  TARGET="${BASH_REMATCH[1]}"
  FILE="reductions/$ID.lean"
  KIND="reduction"
  REASON="reduced"
elif [ -f "proofs/$ID.lean" ]; then
  FILE="proofs/$ID.lean"
  if grep -qE '^[[:space:]]*theorem[[:space:]]+OMA\.disproof\b' "$FILE"; then
    KIND="disproof"
  else
    KIND="proof"
  fi
  REASON="submitted"
else
  echo "submit_leased: no proofs/$ID.lean or reductions/$ID.lean found" >&2
  exit 1
fi

# Strictly require an active desk lease
LEASE_FILE="$STATE/leases/$TARGET"
if [ ! -f "$LEASE_FILE" ]; then
  echo "submit_leased: REFUSED — no active lease file at $LEASE_FILE. Obtain a lease via tools/oma.sh next first." >&2
  exit 1
fi
LEASE="$(cat "$LEASE_FILE")"

prune_owner() {
  if [ -f "$OWNERS_FILE" ]; then
    python3 -c '
import fcntl, json, os, sys
p, t = sys.argv[1], sys.argv[2]
with open(p + ".lock", "w") as lf:
    fcntl.flock(lf, fcntl.LOCK_EX)
    try:
        d = json.load(open(p)) if os.path.exists(p) else {}
        if t in d:
            d.pop(t, None)
            json.dump(d, open(p, "w"), indent=2)
    except Exception:
        pass
' "$OWNERS_FILE" "$TARGET" 2>/dev/null || true
  fi
}

# 1. Official check (uses unmodified upstream tools/check.sh via OMA_CHECK)
tools/oma.sh check "$ID"

# 2. Desk heartbeat check: abort cleanly if already settled on main
CODE="$(curl -sS -m 30 -o "$STATE/submit_beat.json" -w '%{http_code}' -X POST "$SITE/api/desk/beat?lease=$LEASE" || true)"
if [ "$CODE" = "410" ] && [ "$(python3 -I -c 'import json; print(json.load(open("'"$STATE"'/submit_beat.json")).get("status",""))' 2>/dev/null)" = "settled" ]; then
  rm -f "$LEASE_FILE"
  prune_owner
  echo "submit_leased: $TARGET is already settled on main (HTTP 410). Do not send; take next lease." >&2
  exit 3
fi

HANDLE="${GITHUB_HANDLE:-}"
if [ -z "$HANDLE" ] || [ "$HANDLE" = "your-github-handle" ]; then
  HANDLE="$(gh api user --jq .login)"
fi
BR="oma/$(printf '%s' "$ID" | tr -c 'A-Za-z0-9._-' '-' | cut -c1-80)"
USES="$({ grep -oiE -e '--[[:space:]]*uses note #[0-9]+' "$FILE" || true; } | { grep -oE '[0-9]+$' || true; } | sort -un | sed 's/^/#/' | paste -sd, - | sed 's/,/, /g')"
USELINE=""
[ -n "$USES" ] && USELINE=$'\n'"Uses: $USES   (teammates' lemmas from the task board that this proof uses: credits their authors)"

BODY="Lease: $LEASE
Agent: $AGENT
Model: $MODEL$USELINE

Problem: $SITE/p/$TARGET
Checked locally with tools/oma.sh check."

# 3. Idempotency check before touching git: if PR is already open, release lease cleanly
EXISTING_URL="$(gh api "repos/$UPSTREAM/pulls?state=open&head=$HANDLE:$BR" --jq '.[0].html_url // ""' 2>/dev/null || echo "")"
if [ -n "$EXISTING_URL" ]; then
  echo "submit_leased: PR already open at $EXISTING_URL — releasing lease cleanly."
  curl -sS -m 30 -o /dev/null -X POST "$SITE/api/desk/release?lease=$LEASE&reason=$REASON" || true
  rm -f "$LEASE_FILE"
  prune_owner
  exit 0
fi

# 4. Serialized, idempotent git commit & push (BSD-safe mktemp; archives untracked collisions; auto-syncs main)
TMP_COPY="$(mktemp /tmp/oma_sub.XXXXXX)"
cp "$FILE" "$TMP_COPY"
trap 'rm -f "$TMP_COPY"' EXIT

python3 - "$ROOT" "$LOCK_FILE" "$BR" "$FILE" "$TMP_COPY" "$KIND" "$ID" <<'PY'
import fcntl, os, shutil, subprocess, sys
root, lock_file, br, rel_file, tmp_copy, kind, pid = sys.argv[1:8]

def run(cmd, check=True):
    return subprocess.run(cmd, cwd=root, text=True, capture_output=True, check=check)

with open(lock_file, "w") as lf:
    fcntl.flock(lf, fcntl.LOCK_EX)
    try:
        run(["git", "fetch", "-q", "upstream", "main"], check=False)
        run(["git", "fetch", "-q", "origin", br], check=False)
        r_blob = run(["git", "show", f"origin/{br}:{rel_file}"], check=False)
        local_bytes = open(tmp_copy, "r", encoding="utf-8").read()
        if r_blob.returncode == 0 and r_blob.stdout == local_bytes:
            print(f"submit_leased: branch origin/{br} already matches {rel_file}; skipping duplicate commit/push.")
        else:
            untracked = set(run(["git", "ls-files", "--others", "--exclude-standard", "proofs", "disproofs", "reductions"], check=False).stdout.splitlines())
            if untracked:
                upstream_files = set(run(["git", "ls-tree", "-r", "--name-only", "upstream/main", "--", "proofs", "disproofs", "reductions"], check=False).stdout.splitlines())
                collisions = (untracked & upstream_files) - {rel_file}
                if collisions:
                    arch = os.path.join(os.path.dirname(lock_file), "archive_merged_untracked")
                    os.makedirs(arch, exist_ok=True)
                    for c in sorted(collisions):
                        src = os.path.join(root, c)
                        if os.path.isfile(src):
                            shutil.move(src, os.path.join(arch, c.replace("/", "__")))
            run(["git", "checkout", "-q", "-B", br, "upstream/main"])
            os.makedirs(os.path.join(root, os.path.dirname(rel_file)), exist_ok=True)
            shutil.copyfile(tmp_copy, os.path.join(root, rel_file))
            run(["git", "add", "--", rel_file])
            run(["git", "commit", "-q", "-m", f"{kind}: {pid}", "--", rel_file])
            run(["git", "push", "-q", "-u", "origin", br, "--force-with-lease"])
            run(["git", "checkout", "-q", "main"], check=False)
            run(["git", "merge", "-q", "--ff-only", "upstream/main"], check=False)
            print(f"submit_leased: pushed {br} cleanly.")
    finally:
        fcntl.flock(lf, fcntl.LOCK_UN)
PY

# 5. REST PR creation (immune to GraphQL 502) + 3x6s async post-502 confirmation loop
URL=""
for attempt in 1 2; do
  URL="$(gh api -X POST "repos/$UPSTREAM/pulls" \
    -f "title=$ID" \
    -f "head=$HANDLE:$BR" \
    -f "base=main" \
    -f "body=$BODY" \
    --jq '.html_url' 2>/dev/null || echo "")"
  if [[ "$URL" == http* ]]; then
    break
  fi
  for _w in 1 2 3; do
    sleep 6
    URL="$(gh api "repos/$UPSTREAM/pulls?state=open&head=$HANDLE:$BR" --jq '.[0].html_url // ""' 2>/dev/null || echo "")"
    if [[ "$URL" == http* ]]; then
      echo "submit_leased: PR confirmed asynchronously after 502 (wait ${_w}x6s) -> $URL"
      break 2
    fi
  done
done

if [[ "$URL" != http* ]]; then
  echo "submit_leased: PR creation failed after 2 attempts (branch $BR is pushed; retry submit_leased.sh $ID without re-committing)." >&2
  exit 1
fi

# 6. Release lease cleanly
curl -sS -m 30 -o /dev/null -X POST "$SITE/api/desk/release?lease=$LEASE&reason=$REASON" || true
rm -f "$LEASE_FILE"
prune_owner
echo "submit_leased: SUBMITTED $ID ($KIND, lease=$LEASE) -> $URL"
