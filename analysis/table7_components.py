"""Table 7 and Fig. 4: component ablation, retrieval mode, and context size (Qwen3-Coder-Next, ns-3, n = 400).

A configuration without repair is read from the Attempt-0 result of the matching run with repair, so each pair of
rows (without / with repair) comes from one run. Task-level accuracy uses the Attempt-0 judgment without repair and
the final judgment with repair.
"""
from __future__ import annotations

from common import MAIN, NS3_TASKS, PARTS, case_dirs, judge_verdict, ns3_cases

Q = "qwen3-coder-next-latest"
TAIL = f"coder_{Q}_repair_{Q}_parser_{Q}_full_top10"
RUNS = {
    "no_ir_no_retrieval": f"ir0rt0rp2_retr_none_ir_none_{TAIL}_ctx0",
    "ir_only": f"ir1rt0rp2_retr_none_ir_{Q}_{TAIL}_ctx0",
    "retrieval_only": f"ir0rt1rp2_retr_hybrid_ir_none_{TAIL}_ctx3",
    "full": f"ir1rt1rp2_retr_hybrid_ir_{Q}_{TAIL}_ctx3",
}


def scores(pattern: str) -> dict[str, float]:
    stages = ns3_cases(MAIN, pattern, need_complete=False)
    n = NS3_TASKS  # a task without a record counts as a failure
    t0 = tf = 0
    for part in PARTS:
        for _, case in case_dirs(MAIN, f"{part}_ns3_{pattern}"):
            v0 = judge_verdict(case, "task_accuracy_attempt0_main_judgment.json")
            vf = judge_verdict(case, "task_accuracy_judgment.json")
            t0 += v0[1] if v0 else 0
            tf += vf[1] if vf else 0
    return {
        "exec_a0": 100 * sum(v[0] for v in stages.values()) / n,
        "exec_a2": 100 * sum(v[2] for v in stages.values()) / n,
        "task_a0": 100 * t0 / n,
        "task_a2": 100 * tf / n,
    }


def main() -> None:
    print("Table 7. Component ablation (Qwen3-Coder-Next, ns-3, n = 400)")
    print(f"{'IR':>3s} {'Retrieval':>9s} {'Repair':>6s} {'Exec (%)':>9s} {'Task (%)':>9s}")
    for key, ir, ret in (("no_ir_no_retrieval", " ", " "), ("ir_only", "x", " "), ("retrieval_only", " ", "x"), ("full", "x", "x")):
        s = scores(RUNS[key])
        print(f"{ir:>3s} {ret:>9s} {' ':>6s} {s['exec_a0']:9.2f} {s['task_a0']:9.2f}")
        print(f"{ir:>3s} {ret:>9s} {'x':>6s} {s['exec_a2']:9.2f} {s['task_a2']:9.2f}")

    print("\nFig. 4(a). Retrieval mode (full pipeline, c = 3)")
    for mode in ("hybrid", "dense", "sparse"):
        s = scores(f"ir1rt1rp2_retr_{mode}_ir_{Q}_{TAIL}_ctx3")
        print(f"  {mode:7s} execution {s['exec_a2']:.2f}%   task-level accuracy {s['task_a2']:.2f}%")
    print("\nFig. 4(b). Context size c (full pipeline, hybrid retrieval)")
    for c in (1, 3, 5):
        s = scores(f"ir1rt1rp2_retr_hybrid_ir_{Q}_{TAIL}_ctx{c}")
        print(f"  c={c}     execution {s['exec_a2']:.2f}%   task-level accuracy {s['task_a2']:.2f}%")


if __name__ == "__main__":
    main()
