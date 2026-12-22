"""Regenerate the data figures of the paper (Figs. 3 to 6) from results/runs.

Usage: python figures/make_figures.py [output_dir]      (default: figures/output)
Figs. 1 and 2 are diagrams and are not generated from data.
"""
from __future__ import annotations

import os
import sys
from decimal import ROUND_HALF_UP, Decimal

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "analysis"))

import matplotlib  # noqa: E402

matplotlib.use("Agg")
import matplotlib.patches as mpatches  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402

import failure_families  # noqa: E402
import judge_validation  # noqa: E402
import table7_components  # noqa: E402
import token_consumption  # noqa: E402

SANS = {"font.family": "DejaVu Sans", "mathtext.fontset": "dejavusans", "pdf.fonttype": 42}


def one_decimal(value: float) -> str:
    return str(Decimal(repr(value)).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP))


def fig3_judge_agreement(out: str) -> None:
    rows = []
    for coder, label, arm in judge_validation.CONFIGS:
        pairs = judge_validation.judge_pairs(arm)
        main, second = [m for m, _ in pairs], [s for _, s in pairs]
        agree = 100 * sum(m == s for m, s in pairs) / len(pairs)
        rows.append((coder, label, agree, judge_validation.kappa(main, second)))
    coders = ["Gemini-3.1-Flash-Lite", "GPT-4.1", "GPT-5.4-nano"]
    colors = {"Gemini-3.1-Flash-Lite": "#4c72b0", "GPT-4.1": "#dd8452", "GPT-5.4-nano": "#55a868"}
    ys, y = [], 0.0
    for k, r in enumerate(rows):
        if k and rows[k - 1][0] != r[0]:
            y += 0.6
        ys.append(y)
        y += 1.0
    with plt.rc_context(SANS):
        fig, ax = plt.subplots(figsize=(6.89, 3.8))
        for yy, (coder, _, agree, kap) in zip(ys, rows):
            ax.barh(yy, agree, height=0.72, color=colors[coder], zorder=2)
            ax.text(agree + 1.0, yy, f"{one_decimal(agree)}% (κ = {kap:.2f})", va="center", ha="left", fontsize=8)
        ax.set_yticks(ys)
        ax.set_yticklabels([r[1] for r in rows], fontsize=8.5)
        ax.invert_yaxis()
        ax.set_xlim(0, 115)
        ax.set_xticks(range(0, 101, 20))
        ax.tick_params(axis="x", labelsize=8.5)
        ax.set_xlabel("Agreement between judges (%)", fontsize=9)
        ax.xaxis.grid(True, color="#b0b0b0", linestyle="--", linewidth=0.8, alpha=0.55, zorder=0)
        ax.set_axisbelow(True)
        for side in ("top", "right"):
            ax.spines[side].set_visible(False)
        ax.legend(handles=[mpatches.Patch(facecolor=colors[c], label=c) for c in coders], loc="upper center",
                  bbox_to_anchor=(0.5, -0.14), ncol=3, frameon=False, fontsize=8.5)
        fig.tight_layout()
        fig.savefig(os.path.join(out, "Figure_3.pdf"), bbox_inches="tight")
        plt.close(fig)


def fig4_retrieval_context(out: str) -> None:
    q, tail = table7_components.Q, table7_components.TAIL
    panels = [
        ("(a) Retrieval Mode", [(name, f"ir1rt1rp2_retr_{mode}_ir_{q}_{tail}_ctx3")
                                for name, mode in (("Sparse", "sparse"), ("Dense", "dense"), ("Hybrid", "hybrid"))]),
        ("(b) Context Size", [(f"$c$={c}", f"ir1rt1rp2_retr_hybrid_ir_{q}_{tail}_ctx{c}") for c in (1, 3, 5)]),
    ]
    exec_color, task_color = "#2c7bb6", "#d7191c"
    with plt.rc_context(SANS):
        fig, axes = plt.subplots(1, 2, figsize=(6.89, 3.11))
        fig.subplots_adjust(left=0.075, right=0.986, top=0.91, bottom=0.232, wspace=0.132)
        width = 0.32
        for ax, (title, items) in zip(axes, panels):
            scores = [table7_components.scores(pattern) for _, pattern in items]
            ex = [s["exec_a2"] for s in scores]
            ta = [s["task_a2"] for s in scores]
            x = np.arange(len(items))
            ax.set_axisbelow(True)
            ax.yaxis.grid(True, color="#b0b0b0", linestyle="--", linewidth=0.8, alpha=0.55)
            ax.bar(x - width / 2, ex, width, color=exec_color)
            ax.bar(x + width / 2, ta, width, color=task_color)
            for xpos, v in list(zip(x - width / 2, ex)) + list(zip(x + width / 2, ta)):
                ax.text(xpos, v + 0.25, one_decimal(v), ha="center", va="bottom", fontsize=8)
            ax.set_xticks(x)
            ax.set_xticklabels([i[0] for i in items], fontsize=9)
            ax.set_xlim(-0.45, 2.45)
            ax.set_ylim(44, 62)
            ax.set_yticks(np.arange(44, 63, 2))
            ax.tick_params(axis="y", labelsize=8)
            ax.set_title(title, fontsize=9)
            ax.spines["top"].set_visible(False)
            ax.spines["right"].set_visible(False)
        axes[0].set_ylabel("Score (%)", fontsize=9)
        handles = [mpatches.Patch(facecolor=exec_color, label="Exec. (%)"),
                   mpatches.Patch(facecolor=task_color, label="Task (%)")]
        fig.legend(handles=handles, loc="lower center", ncol=2, frameon=False, fontsize=8, bbox_to_anchor=(0.52, 0.0))
        fig.savefig(os.path.join(out, "Figure_4.pdf"), format="pdf")
        plt.close(fig)


def fig5_failure_families(out: str) -> None:
    attempts, terminal = failure_families.family_counts(failure_families.fig5_runs())
    keys = sorted(failure_families.LABELS, key=lambda k: attempts[k])
    labels = [failure_families.LABELS[k] for k in keys]
    all_counts = [attempts[k] for k in keys]
    terminal_counts = [terminal[k] for k in keys]
    max_count = max(all_counts + terminal_counts)
    style = {"font.family": "serif", "font.size": 8.5, "axes.labelsize": 8.5, "xtick.labelsize": 8.5,
             "ytick.labelsize": 8.5, "legend.fontsize": 8.5, "axes.spines.top": False,
             "axes.spines.right": False, "figure.dpi": 150, "pdf.fonttype": 42}
    with plt.rc_context(style):
        fig, ax = plt.subplots(figsize=(6.5, 4.3))
        y = np.arange(len(labels))
        failed = ax.barh(y + 0.2, all_counts, 0.34, color="#08519c", alpha=0.85, label="Failed attempts", zorder=3)
        term = ax.barh(y - 0.2, terminal_counts, 0.34, color="#b07d54", alpha=0.80, label="Terminal cases", zorder=3)
        ax.set_yticks(y)
        ax.set_yticklabels(labels)
        ax.set_xlabel("Count")
        ax.set_xlim(0, max_count * 1.16)
        ax.legend(loc="lower right", frameon=True, framealpha=0.85, edgecolor="lightgray")
        for bars, values, color in ((failed, all_counts, "#08519c"), (term, terminal_counts, "#b07d54")):
            for bar, value in zip(bars, values):
                ax.text(value + max_count * 0.007, bar.get_y() + bar.get_height() / 2, str(value), va="center",
                        fontsize=8, color=color)
        fig.savefig(os.path.join(out, "Figure_5.pdf"), format="pdf", bbox_inches="tight")
        plt.close(fig)


def fig6_tokens(out: str) -> None:
    ctx = list(token_consumption.CONTEXTS)
    stages = [token_consumption.stage_tokens(p) for p in token_consumption.CONTEXTS.values()]
    n = token_consumption.NS3_TASKS * 1000
    coder = np.array([s["coder"] / n for s in stages])
    raw = np.full(len(ctx), coder[0])
    retrieved = np.maximum(0.0, coder - coder[0])
    repair = np.array([s["repair"] / n for s in stages])
    parsed = np.array([s["parsed_error_postprocess"] / n for s in stages])
    totals = [sum(s.values()) / n for s in stages]
    task = [table7_components.scores(p)["task_a2"] for p in token_consumption.CONTEXTS.values()]
    labels = ["$c$=0\n(Baseline)" if c == 0 else f"$c$={c}\n({c} slot{'s' if c != 1 else ''})" for c in ctx]
    colors = {"raw": "#002366", "retrieved": "#4c72b0", "repair": "#dd8452", "parsed": "#55a868", "task": "#90caf9"}
    x = np.arange(len(ctx))
    tok_x, task_x, tok_w, task_w = x - 0.107, x + 0.263, 0.35, 0.2
    with plt.rc_context(SANS):
        fig, ax = plt.subplots(figsize=(7.886, 4.686))
        fig.subplots_adjust(left=0.083, right=0.917, top=0.967, bottom=0.104)
        seg = dict(width=tok_w, edgecolor="white", linewidth=0.8)
        ax.bar(tok_x, raw, color=colors["raw"], **seg)
        ax.bar(tok_x, retrieved, bottom=raw, color=colors["retrieved"], **seg)
        ax.bar(tok_x, repair, bottom=raw + retrieved, color=colors["repair"], **seg)
        ax.bar(tok_x, parsed, bottom=raw + retrieved + repair, color=colors["parsed"], **seg)
        for xc, c, r0, rv in zip(tok_x, ctx, raw, retrieved):
            for k in range(1, c):
                yk = r0 + rv * k / c
                ax.plot([xc - tok_w / 2, xc + tok_w / 2], [yk, yk], color="#cce0ff", linestyle=":", linewidth=0.7)
        for bottoms, values in ((np.zeros(len(ctx)), raw), (raw, retrieved), (raw + retrieved, repair),
                                (raw + retrieved + repair, parsed)):
            for xc, b, v in zip(tok_x, bottoms, values):
                if v >= 1.0:
                    ax.text(xc, b + v / 2, f"{one_decimal(v)}K", ha="center", va="center", fontsize=8.5, color="white")
        for xc, top, total in zip(tok_x, raw + retrieved + repair + parsed, totals):
            ax.text(xc, top + 0.8, f"{one_decimal(total)}K", ha="center", va="bottom", fontsize=9, color="#333333")
        ax.set_xticks(x)
        ax.set_xticklabels(labels, fontsize=10)
        ax.set_xlim(-0.6, len(ctx) - 0.4)
        ax.set_ylim(0, 48)
        ax.set_yticks([0, 10, 20, 30, 40])
        ax.set_yticklabels(["0K", "10K", "20K", "30K", "40K"], fontsize=10)
        ax.set_ylabel("Avg tokens per task", fontsize=10)
        ax.spines["top"].set_visible(False)
        ax2 = ax.twinx()
        ax2.bar(task_x, task, width=task_w, color=colors["task"])
        for xc, v in zip(task_x, task):
            ax2.text(xc, v + 1.5, f"{one_decimal(v)}%", ha="center", va="bottom", fontsize=8.5, color="black")
        ax2.set_ylim(0, 100)
        ax2.set_yticks([0, 20, 40, 60, 80, 100])
        ax2.tick_params(axis="y", labelsize=10)
        ax2.set_ylabel("Task-level accuracy (%)", fontsize=10)
        ax2.spines["top"].set_visible(False)
        handles = [mpatches.Patch(facecolor=colors[k], label=name) for k, name in
                   [("raw", "Raw Prompt"), ("retrieved", "Retrieved Records"), ("repair", "Repair"),
                    ("parsed", "Error Parsing"), ("task", "Task-level accuracy (%)")]]
        ax.legend(handles=handles, loc="upper left", frameon=False, fontsize=9)
        fig.savefig(os.path.join(out, "Figure_6.pdf"), format="pdf")
        plt.close(fig)


def main() -> None:
    out = sys.argv[1] if len(sys.argv) > 1 else os.path.join(HERE, "output")
    os.makedirs(out, exist_ok=True)
    for make in (fig3_judge_agreement, fig4_retrieval_context, fig5_failure_families, fig6_tokens):
        make(out)
        print("wrote", make.__name__)


if __name__ == "__main__":
    main()
