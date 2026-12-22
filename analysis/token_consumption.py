"""Fig. 6 and Section 6.3: average tokens per task and task-level accuracy by context size (Qwen3-Coder-Next, ns-3).

c=0 is the raw prompt with two repairs (no IR, no retrieval); c=1, 3, 5 are the full pipeline with hybrid retrieval.
Tokens are summed from the per-case LLM call logs of the coder, repair and error-parsing stages and divided by the
400 tasks.
"""
from __future__ import annotations

import json
import os
from collections import Counter

from common import MAIN, NS3_TASKS, PARTS, case_dirs
from table7_components import Q, RUNS, TAIL, scores

CONTEXTS = {0: RUNS["no_ir_no_retrieval"], **{c: f"ir1rt1rp2_retr_hybrid_ir_{Q}_{TAIL}_ctx{c}" for c in (1, 3, 5)}}
STAGES = (("coder", "Coder"), ("repair", "Repair"), ("parsed_error_postprocess", "Error parsing"))


def stage_tokens(pattern: str) -> Counter:
    totals = Counter()
    for part in PARTS:
        for _, case in case_dirs(MAIN, f"{part}_ns3_{pattern}"):
            path = os.path.join(case, "llm_calls.jsonl")
            if not os.path.exists(path):
                continue
            with open(path, encoding="utf-8") as handle:
                for line in handle:
                    call = json.loads(line)
                    totals[call.get("stage", "")] += int(call.get("total_tokens") or 0)
    return totals


def main() -> None:
    print("Fig. 6. Average tokens per task (K) and task-level accuracy, Qwen3-Coder-Next, n = 400")
    print(f"  {'c':>2s} " + " ".join(f"{label:>14s}" for _, label in STAGES) + f" {'Total':>8s} {'Task (%)':>9s}")
    for c, pattern in CONTEXTS.items():
        tokens = stage_tokens(pattern)
        cells = [tokens[stage] / NS3_TASKS / 1000 for stage, _ in STAGES]
        total = sum(tokens.values()) / NS3_TASKS / 1000
        print(f"  {c:>2d} " + " ".join(f"{v:14.3f}" for v in cells) + f" {total:8.3f} {scores(pattern)['task_a2']:9.2f}")


if __name__ == "__main__":
    main()
