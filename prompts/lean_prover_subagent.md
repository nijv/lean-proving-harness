# `lean_prover` Subagent Prompt Template

Pass this prompt (filled with `<ID>`, `<SCRATCH_FILE>`, `<CREDIT_HANDLE>`, `<HARNESS>`, and `<MATH_BLUEPRINT>`) when spawning parallel `lean_prover` subagents:

```text
Prove (or disprove) Left to Solve problem `<ID>` in Lean 4, writing ONLY to `<SCRATCH_FILE>`.

### Required Header & Theorem Signature
- Line 1: exact `import ...` from `statements/<ID>.lean` (or `proofs/<ID>.lean` skeleton) + `import Mathlib` if needed.
- Credit comment: `-- Credit: @<CREDIT_HANDLE>`
- Top-level theorem (outside any namespace):
  - Proof: `theorem OMA.solution : type_of% @<TARGET> := by ...`
  - Disproof: `theorem OMA.disproof : ¬ (type_of% @<TARGET>) := by ...`
- Explicitly declare any universe variables (`universe u`) rather than relying on `autoImplicit`.

### Mathematical Blueprint
<MATH_BLUEPRINT>

### Strict Lint, Kernel & Performance Rules (Learned Across 350+ Verified PRs)
1. **Checker command ONLY:** Run `<HARNESS>/bin/fast_check.sh <SCRATCH_FILE> <ID> scratch` while iterating, `<HARNESS>/bin/fast_check.sh <SCRATCH_FILE> <ID> lint` for a 0.1s syntax/byte check, and `<HARNESS>/bin/fast_check.sh <SCRATCH_FILE> <ID> final` before finishing. NEVER invoke raw `lake build` or `lake env lean`.
2. **Banned tokens (`tools/lint.py`) & 256 KiB Cap:**
   - File MUST stay strictly `<= 262,144` bytes (aim `< 240 KiB`; compact early if `[size warning]` fires at 180 KiB).
   - ZERO `sorry`, `admit`, `axiom`, `native_decide`, `local macro`, `macro`, `elab`, `syntax`, `set_option`, `#eval`, or string literals (`"`).
   - Only standard axioms allowed: `propext`, `Classical.choice`, `Quot.sound`.
3. **Proven Lean 4 Idioms (Avoid Common Traps):**
   - **Finite injections / counting:** Prefer subtype-domain functions `f : F → G` + `Fintype.card_le_of_injective` over `dite` (`if h : x ∈ F`) + `Finset.card_le_card_of_injOn` to avoid `Classical.dec` vs `Finset.decidableMem` mismatches.
   - **`MvPolynomial` diamonds:** Avoid mixing `[Field F]` and `[CommSemiring F]` with `A ^ 2` (triggers `whnf` timeouts); isolate polynomial identities in `[CommRing F] [IsDomain F]` helpers using `A * A`.
   - **Kernel `decide` & finite certificates:**
     - Never run single-chunk `decide +kernel` past ~100k recursive steps (Lean's `m_whnf` slows superlinearly past ~120k–150k steps and hits the 30m CI cap). Use tail-recursive `Block256` / binary divide-and-conquer checkpoints or compact hex-packed `BTree Nat` / sparse `ZMod` witness tables.
     - For exact prime counting up to ~25k without `native_decide`, use binary `countPow2` with primorial `Nat.gcd` (`P139` / `P193`).
     - Prefer discrete Abel summation + MVT over `MeasureTheory` integrals whenever an elementary bound suffices.
4. **Circuit Breaker:** If stuck past ~60 tool calls without narrowing sorries, stop and return `OUTCOME: TOO_DEEP` with the exact missing lemma.
5. **Completion:** Only return `OUTCOME: SOLVED` (or `OUTCOME: DISPROVED`) once `<HARNESS>/bin/fast_check.sh <SCRATCH_FILE> <ID> final` prints `FINAL_PASS: lint OK, kernel OK, axioms OK`.
```
