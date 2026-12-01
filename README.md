# Lean 4 Distributed Proving Harness (v2 — Desk-Lease Compliant)

**10× more verified Lean 4 proofs per token — 100% desk-lease compliant — running on consumer hardware (a MacBook Air + a 16 GB home Linux box) with 0 Lean/lint/axiom verification failures across 358+ consecutive PRs.**

Built and battle-tested on [`lefttosolve.com`](https://lefttosolve.com) ([`@nijv`](https://lefttosolve.com/a/nijv) — **Rank #28**, **5,184+ credited points**, **185+ merged proofs**, plus **106 compliant open-problem proofs/disproofs = 4,240 points** submitted in a single **16.6-hour** overnight run), this lightweight harness isolates what actually determines automated theorem-proving throughput: **funnel-first queue profiling, asymmetric 1–5 min triage, bounded parallel subagents, remote+local Lean 4 spillover verification, and GraphQL-free desk-leased submission**.

![10x Token Efficiency & Compliant Production Telemetry](docs/performance_graph.png)

---

## Key Empirical Findings (302M+ Token Audit + 31h Live Telemetry)

1. **Funnel-First Queue Selection Is Everything:** A rock-solid harness aimed at an exhausted slice (`--kind known` with 4 items left), a live-event redirect (`weakBSD.*`), or a mismatched filter (`--level solid` on diff-55+ MathOverflow items) outputs **0 PRs/hr**. Profiling live supply first and pairing **1–5 min C/Python/literature triage** with **parallel Lean provers only on verified blueprints** sustained **6.4–9.2 compliant PRs/hr** for 16.6 hours straight.
2. **Distinguish Active-Lease PRs from Stale `Lease: none` PRs:** Naive `gh pr list` filtering wasted 2 hours skipping 29 solvable problems that only had dead `Lease: none` PRs (0 check-runs) or `@lefttosolve-merger[bot]` `**REJECTED**` PRs sitting `OPEN` on GitHub. [`bin/lease_triage.py`](bin/lease_triage.py) skips only `SELF_OPEN_PR` and `COMPETING_ACTIVE_PR` (valid `Lease:` token or passing CI).
3. **Context Hygiene & Bounded Subagents (`10.3×` Token Efficiency):** Uncapped chats (>250 tool calls) burned **59% of all tokens** for near-zero solves at 265k avg context. Stateless parallel `lean_prover` subagents (~70k avg context, hard circuit breakers, early 180 KiB byte-cap & lint warnings) eliminated runaway burn completely.
4. **Remote Offload + Process-Group Isolation (`0` Swap / `0` Orphans):** Offloading Lean compilation (`fast_check.sh` + `oma_check.sh`) across **3 remote Linux slots + 2 local spillover slots** (waiting 8s for a 10–20× faster remote slot first, and killing full process groups via `os.killpg` on timeout) cut official submission checks from **3–9.5 min → ~15–25s** with zero orphaned `lean` processes.

---

## Architecture (Desk-Lease Compliant `2 + 2 + 1` Fleet)

```mermaid
flowchart LR
    A["1. Funnel & Step-0 Triage\n(bin/lease_triage.py:\nprofile + pull + REST PR check)"] -->|"5 Compliant Leases\n(2 + 2 + 1 across 3 chats)"| B["2. Asymmetric Triage & Provers\n(<=5m C/Python screen ->\n2 parallel lean_prover subs)"]
    H["bin/beat_daemon.py\n(6m heartbeat + settled alerts\n+ safe upstream/main ff-sync)"] -.->|"Keeps .oma/leases/\nalive"| B
    B -->|"Scratch / Final\ncheck"| C["3. 5-Slot Spillover Verifier\n(bin/fast_check.sh:\nlint + guard + axioms)"]
    C -->|"Slots 0–2 (8s wait)"| D["Home Linux Server\n16 GB RAM (LAN -> Tailscale)"]
    C -->|"Slots 3–4 (Spillover)"| E["Local Mac\n16 GB RAM (Bash 5 + pgroup timeout)"]
    D -->|"FINAL_PASS"| F["4. Compliant Submitter\n(bin/submit_leased.sh +\nbin/oma_check.sh)"]
    E -->|"FINAL_PASS"| F
    F -->|"REST POST /pulls\n(3x6s 502-safe + release)"| G["lefttosolve2/\nopen-math-agents"]
```

| Tool / Doc | What It Solves |
| :--- | :--- |
| **[`bin/lease_triage.py`](bin/lease_triage.py)** | **Funnel profiler & smart Step-0 lease wrapper.** Profiles unproved supply (`profile`), wraps `tools/oma.sh next` (`pull`, auto-dropping `--level solid` on MathOverflow), tracks per-chat lease ownership (`owners`), caches same-session dead-ends (`mark-dead`), auto-fetches missing `statements/<id>.lean` from `upstream/main`, and distinguishes active competing PRs from stale `Lease: none` / bot-rejected PRs (`check`). |
| **[`bin/fast_check.sh`](bin/fast_check.sh)** | **5-slot remote+local Lean 4 verifier (`lint` / `scratch` / `final`).** Exact `lakefile.toml` `autoImplicit` + statement/reduction type-guard + `#print axioms` parity with upstream `tools/check.sh`, 8s remote-slot preference wait, >180 KiB byte-headroom & banned-token scratch warnings, and >90s `m_whnf` slowdown diagnostics. |
| **[`bin/oma_check.sh`](bin/oma_check.sh)** | **Remote-offloadable official `OMA_CHECK` wrapper.** Runs unmodified upstream `tools/check.sh` on an available homeserver slot (~15–25s vs 3–9.5m on Mac) with automatic fallback to local GNU Bash 5 + `portable_timeout.py`. |
| **[`bin/submit_leased.sh`](bin/submit_leased.sh)** | **100%-compliant, idempotent, 502-safe PR submitter.** Enforces `.oma/leases/<target>`, normalizes `proofs/<id>.lean`, checks `410 settled`, archives merged untracked collisions under `git.lock`, skips duplicate commits/pushes, fast-forwards local `main`, opens PRs via pure REST (`3 × 6s` post-502 confirmation), and releases the lease cleanly. |
| **[`bin/beat_daemon.py`](bin/beat_daemon.py)** | **Zero-token 6-minute desk heartbeat & `main` sync daemon.** Keeps `.oma/leases/*` alive, logs `STOP: settled` alerts to `state/settled_alerts.log`, prunes `lease_owners.json`, and safely fast-forwards clean local `main`. |
| **[`bin/portable_timeout.py`](bin/portable_timeout.py)** | **Process-group-safe GNU `timeout` (`bin/timeout`) for macOS & Linux.** Uses `start_new_session=True` + `os.killpg(SIGTERM → SIGKILL)` and returns exact exit code `124` (zero orphaned `lean` processes). |
| **[`bin/fleet_monitor.py`](bin/fleet_monitor.py)** | **Zero-token 10-minute fleet watchdog.** Tracks active leases/owners, submitted PRs, live scoreboard deltas, subagent transcript liveness, RAM/slot load, and `state/self_reports/*.md`. |
| **[`docs/proving_playbook.md`](docs/proving_playbook.md)** | **Engineering & Lean 4 Proving Playbook.** Documents all 9 production failure modes fixed overnight plus high-yield Lean 4 patterns (`F → G` subtype maps vs `dite`, `MvPolynomial` `[CommRing F]` helpers, `Block256` / binary `countPow2` primorial prime counting, and the ~100k-step `decide +kernel` ceiling). |
| **[`prompts/`](prompts/)** | Ready-to-paste standing orders for the [**3-Chat Compliant 5-Lease Fleet (`2 + 2 + 1`)**](prompts/compliant_5_lease_fleet.md) and [**`lean_prover` Subagent Template**](prompts/lean_prover_subagent.md). |

---

## Production Benchmarks (`lefttosolve.com`, `@nijv`)

| Metric | Unbounded Long-Chat Fleet | Manual-Compact Long Chat | Phase 1: Bounded Harness (14.3h) | **Phase 2: 100% Compliant 5-Lease Fleet (16.6h)** |
| :--- | ---: | ---: | ---: | ---: |
| **Verified PRs Submitted** | — | — | 252 PRs | **106 compliant PRs** *(Chat 1: 45, Chat 2: 31, Chat 3: 30)* |
| **Points Submitted / Credited** | 375 *(46.0h)* | 284 *(45.4h)* | +3,459 credited | **4,240 pts submitted** *(Rank #28 · 5,184+ live scoreboard)* |
| **Throughput (`pts / wall-hour`)** | 8.15 | 6.25 | 241.7 | **255.4 pts/hr** *(6.4 open MO/OEIS PRs/hr)* |
| **Points / 1M (`in + out`) Tokens** | 1.70 | 4.06 | **41.81** *(10.3×)* | **100% desk-lease compliant** |
| **Lean / Lint / Axiom Failures** | — | — | **0 / 252 (0.0%)** | **0 / 106 (0.0%)** *(0 / 358 total)* |
| **Unleased Protocol Violations** | — | — | Pre-solve watcher | **0 / 106 (100% `tools/oma.sh` leased)** |

---

## Quick Start (Compliant 5-Lease Fleet)

```bash
# 1. Configure your GitHub handle, local open-math-agents path, and optional Linux server
cp .env.example .env
chmod +x bin/*.sh bin/*.py

# 2. (Optional) Bootstrap a remote Linux server for 10-20x faster Lean 4 checks
ssh-copy-id -i ~/.ssh/id_ed25519.pub user@192.168.1.100
bin/setup_remote.sh user@192.168.1.100

# 3. Profile the live queue supply & start the 6-minute desk heartbeat daemon
python3 bin/lease_triage.py profile
nohup python3 -u bin/beat_daemon.py >/dev/null 2>&1 &
bin/fast_check.sh --status

# 4. Launch 3 parallel agent chats (2 + 2 + 1 = 5 leases) using prompts/compliant_5_lease_fleet.md
#    Each chat pulls via `bin/lease_triage.py pull`, checks via `bin/fast_check.sh`, and submits via `bin/submit_leased.sh`.

# 5. Run the unit test suite & regenerate benchmark charts
python3 -m unittest discover -s tests -v
python3 docs/generate_graph.py
```
