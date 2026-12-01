# Lean 4 Distributed Proving Playbook (Lessons from 350+ Verified PRs)

This playbook distills every operational, architectural, and Lean 4 formalization lesson gathered across two live runs on [`lefttosolve.com`](https://lefttosolve.com) (`@nijv`):
- **Phase 1 (Throughput & Context Hygiene Audit):** 252 verified PRs in 14.3h (`10.3×` token efficiency jump over unbounded chats, `0` Lean/lint/axiom failures).
- **Phase 2 (100% Desk-Lease-Compliant 5-Lease Fleet):** **106 compliant PRs (`4,240 pts`) in 16.6h (~6.4 PRs/hr)** across 3 parallel coordinator chats (`2 + 2 + 1` leases), `0` unleased violations, `0` verification failures.

---

## 1. Funnel-First Queue Engineering (The #1 Throughput Lever)

A bug-free harness pointed at an empty or event-hijacked queue produces **0 PRs/hr**. Always run `python3 bin/lease_triage.py profile` before launching workers:

1. **Watch for Live-Event Redirects:** During site-wide events (e.g. BSD Live Event `weakBSD.*`), plain `tools/oma.sh next`, `--kind known`, and `--kind step` redirect to deep research steps. Pin explicit `--source` flags to bypass event queues cleanly.
2. **Drop `--level solid` on MathOverflow:** MathOverflow problems are rated difficulty `55+` (`hard`), so `--level solid` always returns `nothing_matches` and wastes a roundtrip on every pull. `bin/lease_triage.py pull --source mo` handles this automatically.
3. **Open-PR Triage Nuance (`Lease:` vs `Lease: none`):**
   - Naive `gh pr list` filtering skips every problem with *any* open PR — costing Chat 1 two hours (29 skipped solvable problems) when older unleased PRs sat in the backlog.
   - **Actual upstream merger rule:** Open PRs with `Lease: none` and `0` check-runs **never merge** while the desk still issues valid leases, and PRs with `**REJECTED**` from `@lefttosolve-merger[bot]` stay `OPEN` on GitHub forever.
   - `bin/lease_triage.py check <id>` skips *only* `SELF_OPEN_PR` and `COMPETING_ACTIVE_PR` (valid `Lease:` token or completed passing CI), marking stale `Lease: none` / bot-rejected PRs as **`GO`**.
4. **Asymmetric Time-Boxing:**
   - `--kind open` mixes solvable algebraic/combinatorial/disprovable gems with famous open conjectures (Goldbach, Twin Primes, Bunyakovsky, Zhi-Wei Sun, Collatz).
   - Spend **1–5 minutes** on C/Python/SymPy + StackExchange/OEIS screening. Enforce a hard **<=10–15 min cap** with signed bounds on C sieves, record hopeless targets via `lease_triage.py mark-dead <id>`, release with a helpful `DEAD END:` note, and reserve 30–90 min parallel Lean proving exclusively for verified blueprints.

---

## 2. Distributed Verification & Submission Hardening

| Failure Mode Observed Under Overnight Load | Root Cause | Harness v2 Fix |
| :--- | :--- | :--- |
| `tools/check.sh` fails on macOS (`timeout: command not found` or `OPTS[@]: unbound variable`) | macOS lacks GNU `timeout` (`rc=124`) and ships Apple Bash 3.2 (`set -u` breaks empty `"${OPTS[@]}"`) | [`bin/portable_timeout.py`](../bin/portable_timeout.py) (`bin/timeout`) + Homebrew Bash 5.3 auto-selection in [`bin/oma_check.sh`](../bin/oma_check.sh) |
| Orphaned `lean` processes running 18+ min at 100% CPU | `perl -e 'alarm N; exec ...' lake env lean` kills `lake` without signaling its child `lean` process | `start_new_session=True` + `os.killpg(SIGTERM -> SIGKILL)` in `portable_timeout.py` |
| Local spillover 10–20× slower when remote slots saturate for 3s | Immediate fallback to local Mac slots on first busy poll | `REMOTE_WAIT_SEC=8` in [`bin/fast_check.sh`](../bin/fast_check.sh) waits up to 8s for a fast homeserver slot first |
| Official `tools/oma.sh check` takes 3–9.5 min per submission on Mac | Upstream `prepare_library` rewrites mtimes on 17k `.lean` files and builds on laptop CPU | `OMA_REMOTE_CHECK=1` in [`bin/oma_check.sh`](../bin/oma_check.sh) offloads official `tools/check.sh` to homeserver (~15–25s) with automatic local fallback |
| Homeserver `OMAStatements` fails on undeclared `universe u` | Upstream `4832778d87` added `autoImplicit = true` on `OMAStatements`/`OMAReductions` in `lakefile.toml` | Exact `lakefile.toml` + `-DautoImplicit=false` parity in `fast_check.sh` |
| BSD `mktemp /tmp/oma_sub_XXXXXX.lean` fails (`File exists`) | BSD `mktemp` ignores non-trailing `X`s | `mktemp /tmp/oma_sub.XXXXXX` in `submit_leased.sh` & `fast_check.sh` |
| `git checkout -B` fails during submission | Untracked local `proofs/<old>.lean` from an earlier PR that since merged onto `upstream/main` | `submit_leased.sh` archives merged untracked collisions into `state/archive_merged_untracked/` under `git.lock` |
| Duplicate commits (`3–4×`) & false failures on GitHub HTTP 502 | GraphQL 502 outages + async PR creation taking >5s on GitHub's backend | Pure REST `POST /pulls`, `origin/oma/<id>` byte-equality skip, and `3 × 6s` post-502 confirmation loop |
| `disproofs/<id>.lean` rejected by linter | Upstream `tools/lint.py` requires *both* `OMA.solution` and `OMA.disproof` inside `proofs/<id>.lean` | Auto-normalized in `submit_leased.sh` and fixed in `pr_submitter.py` |

---

## 3. High-Yield Lean 4 Formalization Patterns

1. **Subtype Domains Over `dite` (`Classical.dec` vs `Finset.decidableMem`):**
   - Defining maps via `if h : x ∈ F then ... else ...` on `Finset` triggers `Decidable` instance mismatches during `split_ifs`/`dif_pos`. Define `f : F → G` on the subtype `F` directly and apply `Fintype.card_le_of_injective` (`rfl` closes projections cleanly).
2. **Isolate `MvPolynomial` Ring Helpers (`[CommRing F] [IsDomain F]`):**
   - Combining `[Field F]` with `MvPolynomial` powers `A ^ 2` causes typeclass diamond `whnf` timeouts. Prove polynomial identities over `[CommRing F] [IsDomain F]` using explicit `A * A`, then instantiate at your field.
3. **Respect the ~100k-Step `decide +kernel` Ceiling:**
   - Lean's kernel `m_whnf` exhibits superlinear slowdown past ~120k–150k reduction steps (e.g. `oeis-a081829` at 177,228 steps passed syntax/lint at 259 KB but exceeded the 30-min CI timeout).
   - Keep `decide +kernel` chunks under ~80k steps using tail-recursive `Block256` evaluators, binary primorial `Nat.gcd` trees (`countPow2` with `P139`/`P193` counts primes to 25k in seconds with zero `native_decide`), or sparse witness certificates (`BTree Nat`, `Z23Cert`).
4. **Decoupled Two-Prover Splitting vs Byte Cap (`262,144 B`):**
   - Merging two large subagent files can breach the 256 KiB cap (`mo-437980`, `mo-501598`). Either split along a tiny clean interface lemma (**Algebraic Half + Combinatorial Half**, e.g. 2,731-line `oeis-a069269` merged on try 1) or consolidate into a single standalone family architecture once `[size warning]` fires at `180 KiB`.
5. **Check Formalization Hypotheses for Exact Edge Disproofs:**
   - Always compare the Lean statement line-by-line against the informal MO/OEIS post — omitted side conditions (e.g. `{0} ∈ G` in `mo-76481`, `ratio 0 = -1`, or boundary `k = 4` / `n = 2`) frequently yield 3-minute, 150-line kernel-verified `OMA.disproof` wins!
