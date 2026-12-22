"""Retrieval settings and the tuning hold-out check (Sections 3.2 and 6.4).

Part 1: execution success on the 400 ns-3 tasks for the dense weight (lambda) and candidate-pool variants, run with
GPT-5.4-nano, retrieval and two repairs, and no IR (runs tagged lam04 / lam08 / poolsmall / poollarge).

Part 2: to estimate how much the default settings are tuned to the evaluation data, the best of five settings is
selected on 20 random tasks and tested on the other 380, over 5,000 seeded random splits. This is done for the
Qwen3-Coder-Next retrieval grid (dense, sparse, hybrid with c=1, 3, 5) and for the GPT-5.4-nano variants of Part 1.
"""
from __future__ import annotations

import random
import statistics

from common import ADDITIONAL, MAIN, NS3_TASKS, ns3_cases, pct

SEED = 20260925
DRAWS = 5000
N_SELECT = 20

NANO = "ir0rt1rp2_retr_hybrid_ir_none_coder_{}_repair_*"
NANO_VARIANTS = {
    "default (lambda 0.6, pools 20/10)": NANO.format("gpt54nano"),
    "lambda 0.4": NANO.format("lam04nano"),
    "lambda 0.8": NANO.format("lam08nano"),
    "pools 10/5": NANO.format("poolsmallnano"),
    "pools 40/20": NANO.format("poollargenano"),
}
QWEN = "ir1rt1rp2_retr_{}_ir_qwen3-coder-next-latest_coder_qwen3-coder-next-latest_*_ctx{}"
NS3_REFERENCE = "ir0rt0rp0_retr_none_ir_none_coder_gpt41_*"
QWEN_GRID = {
    "dense c=3": QWEN.format("dense", 3),
    "sparse c=3": QWEN.format("sparse", 3),
    "hybrid c=1": QWEN.format("hybrid", 1),
    "default (hybrid c=3)": QWEN.format("hybrid", 3),
    "hybrid c=5": QWEN.format("hybrid", 5),
}


def final_success(root: str, pattern: str) -> dict[str, int]:
    """Final execution success per ns-3 task; a task without a complete record counts as a failure."""
    done = ns3_cases(root, pattern)
    tasks = {f"{part}_{i}" for part, i in (t.split("_") for t in ns3_cases(MAIN, NS3_REFERENCE, False))}
    return {task: int(done[task][2]) if task in done else 0 for task in sorted(tasks)}


def holdout(data: dict[str, dict[str, int]], default: str) -> None:
    ids = sorted(next(iter(data.values())))
    assert len(ids) == NS3_TASKS and all(sorted(d) == ids for d in data.values())
    rnd = random.Random(SEED)
    chosen, chosen_scores, default_scores = {k: 0 for k in data}, [], []
    for _ in range(DRAWS):
        selection = set(rnd.sample(ids, N_SELECT))
        rest = [i for i in ids if i not in selection]
        scores = {k: sum(d[i] for i in selection) for k, d in data.items()}
        best = max(scores.values())
        pick = rnd.choice([k for k in data if scores[k] == best])
        chosen[pick] += 1
        chosen_scores.append(100 * sum(data[pick][i] for i in rest) / len(rest))
        default_scores.append(100 * sum(data[default][i] for i in rest) / len(rest))
    print(f"  select on {N_SELECT} tasks, test on the other {len(ids) - N_SELECT}, {DRAWS:,} splits:")
    print(f"    selected setting {statistics.mean(chosen_scores):.1f}% on average, "
          f"default setting {statistics.mean(default_scores):.1f}%")
    print("    how often each setting is selected: "
          + ", ".join(f"{k} {100 * v / DRAWS:.0f}%" for k, v in chosen.items()))


def main() -> None:
    nano = {k: final_success(ADDITIONAL, p) for k, p in NANO_VARIANTS.items()}
    print("GPT-5.4-nano, retrieval + repair, no IR (execution success, 400 ns-3 tasks)")
    for k, d in nano.items():
        print(f"  {k:36s} {sum(d.values())}/{len(d)} = {pct(sum(d.values()), len(d), 2)}%")

    qwen = {k: final_success(MAIN, p) for k, p in QWEN_GRID.items()}
    print("\nQwen3-Coder-Next, full pipeline (execution success, 400 ns-3 tasks)")
    for k, d in qwen.items():
        print(f"  {k:36s} {sum(d.values())}/{len(d)} = {pct(sum(d.values()), len(d), 2)}%")

    print("\nTuning hold-out, Qwen3-Coder-Next")
    holdout(qwen, "default (hybrid c=3)")
    print("\nTuning hold-out, GPT-5.4-nano")
    holdout(nano, "default (lambda 0.6, pools 20/10)")


if __name__ == "__main__":
    main()
