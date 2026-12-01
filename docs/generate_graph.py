#!/usr/bin/env python3
"""Generate an executive, self-explanatory 3-panel benchmark chart for the v2 README."""
import os
os.environ.setdefault("MPLCONFIGDIR", "/tmp/mpl_cache")

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

plt.rcParams.update({
    "figure.facecolor": "#0d1117",
    "axes.facecolor": "#161b22",
    "axes.edgecolor": "#30363d",
    "axes.labelcolor": "#e6edf3",
    "text.color": "#e6edf3",
    "xtick.color": "#8b949e",
    "ytick.color": "#8b949e",
    "grid.color": "#21262d",
    "font.family": "DejaVu Sans",
    "font.size": 10,
})

fig, axes = plt.subplots(1, 3, figsize=(18.5, 6.2), dpi=200)

fig.suptitle(
    "10× Token Efficiency & 255 pts/hr Compliant Lean 4 Proving via Harness Engineering",
    fontsize=15.5,
    fontweight="bold",
    color="#f0f6fc",
    y=0.975,
)
fig.text(
    0.5, 0.922,
    "Empirical telemetry on lefttosolve.com (@nijv — Rank #28: 5,184+ credited pts + 4,240 compliant pts queued, 0/358 Lean/lint/axiom failures)",
    ha="center",
    fontsize=10.2,
    color="#8b949e",
)

# =========================================================================
# Panel 1: Token Efficiency (Why this matters)
# =========================================================================
ax = axes[0]
labels = [
    "Unbounded\nAgent Fleet\n(No Call Cap)",
    "Long-Context\nChat Agents\n(Manual Compact)",
    "This Harness\n(Realized\nCredited)",
    "This Harness\n(Incl. Queued\nVerified PRs*)",
]
vals = [1.70, 4.06, 41.81, 115.0]
colors = ["#484f58", "#58a6ff", "#3fb950", "#2ea043"]
bars = ax.bar(range(len(labels)), vals, color=colors, edgecolor="#0d1117", linewidth=1.1, width=0.58)
bars[3].set_hatch("//")
bars[3].set_edgecolor("#7ee787")

for i, v in enumerate(vals):
    txt = f"{v:.1f}" if i < 3 else "~115+"
    ax.text(
        i, v + 3.2, txt,
        ha="center", va="bottom", fontweight="bold",
        color="#7ee787" if i >= 2 else "#c9d1d9", fontsize=11,
    )

ax.set_xticks(range(len(labels)))
ax.set_xticklabels(labels, fontsize=8.8)
ax.set_ylabel("Left to Solve Points / 1M (in + out) Tokens", fontsize=9.8)
ax.set_title("1. Token Efficiency (10.3× Realized Gain)", fontweight="bold", pad=12, color="#f0f6fc", fontsize=11.5)
ax.set_ylim(0, 134)
ax.grid(axis="y", linestyle="--", alpha=0.55)
ax.set_axisbelow(True)
ax.annotate(
    "10.3× more points/token\n(23.9k vs. 246k tok/pt)",
    xy=(2, 43.0), xytext=(0.10, 82),
    arrowprops=dict(arrowstyle="->", color="#3fb950", lw=1.8),
    fontsize=9.2, fontweight="bold", color="#7ee787",
    bbox=dict(boxstyle="round,pad=0.4", facecolor="#0d1117", edgecolor="#3fb950", lw=1.1),
)

# =========================================================================
# Panel 2: Why it works — Eliminating runaway subagent token burn
# =========================================================================
ax2 = axes[1]
buckets = ["≤50 calls\n(Fast Solves)", "51–120\ncalls", "121–250\ncalls", "251+ calls\n(Runaway Burn)"]
prior_pct = [66 / 128 * 100, 26 / 128 * 100, 19 / 128 * 100, 17 / 128 * 100]
new_pct = [494 / 552 * 100, 52 / 552 * 100, 6 / 552 * 100, 0.0]

x = np.arange(len(buckets))
w = 0.36
b1 = ax2.bar(x - w / 2, prior_pct, width=w, label="Before: Unbounded Chats (128 workers)", color="#f85149", alpha=0.8)
b2 = ax2.bar(x + w / 2, new_pct, width=w, label="After: Bounded Harness (552 workers)", color="#3fb950")

for bar in b1:
    h = bar.get_height()
    ax2.text(bar.get_x() + bar.get_width() / 2, h + 1.5, f"{h:.1f}%", ha="center", va="bottom", fontsize=8.8, color="#ffa198")
for bar in b2:
    h = bar.get_height()
    ax2.text(bar.get_x() + bar.get_width() / 2, h + 1.5, f"{h:.1f}%", ha="center", va="bottom", fontsize=8.8, fontweight="bold", color="#7ee787")

ax2.set_xticks(x)
ax2.set_xticklabels(buckets, fontsize=8.8)
ax2.set_ylabel("% of Prover Workers Spawned", fontsize=9.8)
ax2.set_title("2. Context Hygiene: Zero Runaway Burn", fontweight="bold", pad=12, color="#f0f6fc", fontsize=11.5)
ax2.set_ylim(0, 108)
ax2.legend(loc="upper right", frameon=True, facecolor="#0d1117", edgecolor="#30363d", fontsize=8.5)
ax2.grid(axis="y", linestyle="--", alpha=0.55)
ax2.set_axisbelow(True)
ax2.text(
    0.97, 0.56,
    "Subagent Circuit-Breaker Impact:\n• Avg worker ctx: 265k → 70k (3.7×)\n• Process-group timeout (0 orphans)\n• 59% of prior waste eliminated",
    transform=ax2.transAxes, ha="right", va="top", fontsize=8.5,
    bbox=dict(boxstyle="round,pad=0.45", facecolor="#0d1117", edgecolor="#30363d"),
    color="#c9d1d9",
)

# =========================================================================
# Panel 3: Overnight 100% Desk-Lease-Compliant 5-Lease Run (106 PRs / 4,240 pts)
# =========================================================================
ax3 = axes[2]
# Hourly cumulative trajectory across the 16.6h compliant 5-lease overnight run (23:00 -> 15:35 UTC)
hours = [f"{h}h" for h in range(1, 18)]
cum_prs = [6, 17, 27, 31, 39, 42, 51, 56, 63, 71, 75, 82, 90, 94, 99, 104, 106]
hourly_prs = [cum_prs[0]] + [cum_prs[i] - cum_prs[i - 1] for i in range(1, len(cum_prs))]

xh = np.arange(len(hours))
ax3.bar(xh, hourly_prs, color="#58a6ff", alpha=0.45, width=0.62, label="Compliant PRs / hr (avg 6.4/hr)")
ax3.plot(xh, cum_prs, color="#3fb950", marker="o", markersize=4.5, lw=2.4, label="Cumulative Compliant PRs (106)")

ax3.set_xticks(xh[::2])
ax3.set_xticklabels(hours[::2], fontsize=8.6)
ax3.set_xlabel("Overnight Compliant Run (23:00–15:35 UTC, 5 Leases: 2+2+1)", fontsize=9.0)
ax3.set_ylabel("Kernel-Verified Open MO/OEIS PRs", fontsize=9.8)
ax3.set_title("3. 100% Lease-Compliant Run (4,240 Pts)", fontweight="bold", pad=12, color="#f0f6fc", fontsize=11.5)
ax3.set_ylim(0, 122)
ax3.legend(loc="upper left", frameon=True, facecolor="#0d1117", edgecolor="#30363d", fontsize=8.3)
ax3.grid(axis="y", linestyle="--", alpha=0.55)
ax3.set_axisbelow(True)
ax3.text(
    0.03, 0.58,
    "3-Chat 5-Lease Breakdown:\n• Chat 1 (2 leases): 45 PRs (1,849 pts)\n• Chat 3 (1 lease):  30 PRs (1,221 pts)\n• Chat 2 (2 leases): 31 PRs (1,170 pts)\n• 0 unleased | 0/358 kernel failures",
    transform=ax3.transAxes, ha="left", va="top", fontsize=8.3,
    bbox=dict(boxstyle="round,pad=0.45", facecolor="#0d1117", edgecolor="#3fb950", lw=1.0),
    color="#e6edf3",
)

fig.text(
    0.5, 0.014,
    "*All 358+ submitted proofs/disproofs passed tools/lint.py, statement type-guard, and Lean 4 kernel axiom audit locally/remotely before PR creation.",
    ha="center", fontsize=8.5, color="#8b949e", style="italic",
)

plt.tight_layout(rect=[0, 0.04, 1, 0.89])
out_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "performance_graph.png")
plt.savefig(out_path, dpi=200)
print(f"Saved {out_path}")
