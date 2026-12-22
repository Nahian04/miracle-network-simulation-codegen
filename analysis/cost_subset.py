"""Section 5.1.1: execution success, model calls, and tokens on a fixed subset of 100 ns-3 tasks (Gemini-3.1-Flash-Lite coder).

The full pipeline was rerun on this subset with token logging. Calls and tokens count the coder, error-parsing, and
repair calls recorded in each case's llm_calls.jsonl; the locally deployed IR model is not included.
"""
from __future__ import annotations

import json
import os

from common import ADDITIONAL, PARTS, RESULTS, attempt_rows, case_dirs, case_id, ok

with open(os.path.join(RESULTS, "cost_subset_ids.json"), encoding="utf-8") as handle:
    SUBSET = json.load(handle)
IDS = {f"{part}_{i}" for part in PARTS for i in SUBSET[part]}
CODER = "gemini31flashlite"
CONFIGS = {
    "Raw+Repair": f"ir0rt0rp2_retr_none_ir_none_coder_{CODER}_*",
    "Retrieval+Repair": f"ir0rt1rp2_retr_hybrid_ir_none_coder_{CODER}_*",
    "MIRACLE": f"ir1rt1rp2_retr_hybrid_ir_qwen3-4b_coder_{CODER}_*costsubset",
}


def collect(pattern: str) -> dict[str, dict]:
    out = {}
    for part in PARTS:
        for _, case in case_dirs(ADDITIONAL, f"{part}_ns3_{pattern}"):
            key = f"{part}_{case_id(case)}"
            rows = attempt_rows(case)
            if key not in IDS or not rows:
                continue
            calls = tokens = 0
            log = os.path.join(case, "llm_calls.jsonl")
            if os.path.exists(log):
                with open(log, encoding="utf-8") as handle:
                    for line in handle:
                        try:
                            call = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        calls += 1
                        tokens += (call.get("prompt_tokens") or 0) + (call.get("completion_tokens") or 0)
            out[key] = {"success": any(ok(r) for r in rows), "calls": calls, "tokens": tokens}
    return out


def main() -> None:
    data = {name: collect(pattern) for name, pattern in CONFIGS.items()}
    common = sorted(set.intersection(*(set(d) for d in data.values())))
    print(f"Cost subset: {len(common)} ns-3 tasks, Gemini-3.1-Flash-Lite coder")
    print(f"{'Configuration':18s} {'Solved':>7s} {'Calls/task':>11s} {'Tokens/task':>12s}")
    for name, d in data.items():
        rows = [d[i] for i in common]
        n = len(rows)
        print(f"{name:18s} {sum(r['success'] for r in rows):7d} {sum(r['calls'] for r in rows) / n:11.2f} "
              f"{sum(r['tokens'] for r in rows) / n / 1000:11.1f}K")


if __name__ == "__main__":
    main()
