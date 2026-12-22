"""Table 4: stage-wise execution success and task-level accuracy on the 400 ns-3 tasks (main runs).

For each configuration the script reports the raw-prompt baseline, Attempt-0 (A0), the two repair stages (A1, A2),
the repair gain (A2-A0), the gain over the raw prompt, and the Wilson 95% interval for A2.
The raw-prompt value of the locally deployed coders is the Attempt-0 result of their no-retrieval runs.
"""
from __future__ import annotations

from common import MAIN, PARTS, case_dirs, judge_verdict, ns3_cases, wilson

FULL = "ir1rt1rp2_retr_hybrid_ir_{ir}_coder_{c}_repair_{c}_parser_{c}_full_top10_ctx3"
API_RAW = "ir0rt0rp0_retr_none_ir_none_coder_{c}_repair_none_parser_none_full_top10_ctx0"
LOCAL_RAW = "ir0rt0rp2_retr_none_ir_none_coder_{c}_repair_{c}_parser_{c}_full_top10_ctx0"

CONFIGS = [
    ("GPT-5.4-nano", "GPT-5.4-nano", "gpt54nano", "gpt54nano", "api"),
    ("GPT-5.4-nano", "Qwen3-4B", "gpt54nano", "qwen3-4b", "api"),
    ("GPT-4.1", "GPT-5.4-nano", "gpt41", "gpt54nano", "api"),
    ("GPT-4.1", "Qwen3-4B", "gpt41", "qwen3-4b", "api"),
    ("Gemini-3.1-Flash-Lite", "Qwen3-4B", "gemini31flashlite", "qwen3-4b", "api"),
    ("Qwen3-Coder-Next", "Qwen3-Coder-Next", "qwen3-coder-next-latest", "qwen3-coder-next-latest", "local"),
    ("Llama 3.3", "Llama 3.3", "llama33-latest", "llama33-latest", "local"),
    ("DeepSeek-R1-32B", "DeepSeek-R1-32B", "deepseek-r1-32b-latest", "deepseek-r1-32b-latest", "local"),
]

JUDGE_FILES = ("task_accuracy_attempt0_main_judgment.json", "task_accuracy_attempt1_main_repair_judgment.json")


def task_accuracy(pattern: str) -> tuple[int, int, int, int]:
    """Task-level successes after A0, after A1, and final (A2), over all cases of the configuration."""
    a0 = a1 = final = n = 0
    for part in PARTS:
        for _, case in case_dirs(MAIN, f"{part}_ns3_{pattern}"):
            n += 1
            v0 = judge_verdict(case, JUDGE_FILES[0])
            v1 = judge_verdict(case, JUDGE_FILES[1])
            vf = judge_verdict(case, "task_accuracy_judgment.json")
            a0 += v0[1] if v0 else 0
            a1 += (v0[1] if v0 else 0) + (v1[1] if v1 else 0)
            final += vf[1] if vf else 0
    return a0, a1, final, n


def raw_values(coder: str, kind: str) -> tuple[int, int]:
    """Execution and task-level successes of the raw prompt (no IR, no retrieval, no repair)."""
    if kind == "api":
        pattern = API_RAW.format(c=coder)
        execution = sum(v[2] for v in ns3_cases(MAIN, pattern, need_complete=False).values())
        task = task_accuracy(pattern)[2]
    else:
        pattern = LOCAL_RAW.format(c=coder)
        execution = sum(v[0] for v in ns3_cases(MAIN, pattern, need_complete=False).values())
        task = task_accuracy(pattern)[0]
    return execution, task


def main() -> None:
    header = f"{'Coder':22s} {'IR model':18s} {'Raw':>6s} {'A0':>6s} {'A1':>6s} {'A2':>6s} {'A2-A0':>7s} {'vs Raw':>7s}  95% CI"
    rows_exec, rows_task = [], []
    for coder_name, ir_name, coder, ir, kind in CONFIGS:
        pattern = FULL.format(ir=ir, c=coder)
        stages = ns3_cases(MAIN, pattern, need_complete=False)
        n = len(stages)
        e0, e1, e2 = (sum(v[i] for v in stages.values()) for i in range(3))
        t0, t1, t2, _ = task_accuracy(pattern)
        raw_e, raw_t = raw_values(coder, kind)
        for rows, (r, a0, a1, a2) in ((rows_exec, (raw_e, e0, e1, e2)), (rows_task, (raw_t, t0, t1, t2))):
            lo, hi = wilson(a2, n)
            p = lambda k: 100 * k / n
            rows.append(f"{coder_name:22s} {ir_name:18s} {p(r):6.2f} {p(a0):6.2f} {p(a1):6.2f} {p(a2):6.2f} "
                        f"{p(a2) - p(a0):+7.2f} {p(a2) - p(r):+7.2f}  [{lo:.1f}, {hi:.1f}]")
    print("Table 4(a). Execution success (%), n = 400")
    print(header)
    print("\n".join(rows_exec))
    print("\nTable 4(b). Task-level accuracy (%), n = 400")
    print(header)
    print("\n".join(rows_task))


if __name__ == "__main__":
    main()
