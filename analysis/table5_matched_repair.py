"""Table 5 and Section 5.1.1: MIRACLE against the raw prompt with the same two repair rounds (API-based coders, ns-3).

Configurations: Raw (no IR, retrieval, or repair), Raw+Repair, Retrieval+Repair (no IR), and the full pipeline.
Execution success comes from the build and run logs. Task-level accuracy comes from one judging pass over all four
configurations (rejudged_runs for Raw and Full, additional_runs for the two repair baselines), with unjudged
programs counted as failures. The script also reports exact paired McNemar tests and how often the judge repeats
its earlier verdicts on the same programs.
"""
from __future__ import annotations

from common import ADDITIONAL, MAIN, PARTS, REJUDGED, case_dirs, case_id, is_complete, judge_verdict, mcnemar, ns3_cases

CODERS = {
    "Gemini-3.1-Flash-Lite": ("gemini31flashlite", "ir1rt1rp2_retr_hybrid_ir_qwen3-4b_coder_gemini31flashlite_*"),
    "GPT-5.4-nano": ("gpt54nano", "ir1rt1rp2_retr_hybrid_ir_gpt54nano_coder_gpt54nano_*"),
    "GPT-4.1": ("gpt41", "ir1rt1rp2_retr_hybrid_ir_gpt54nano_coder_gpt41_*"),
}
RAW = "ir0rt0rp0_retr_none_ir_none_coder_{c}_*"
RAW_REPAIR = "ir0rt0rp2_retr_none_ir_none_coder_{c}_*"
RET_REPAIR = "ir0rt1rp2_retr_hybrid_ir_none_coder_{c}_*"


def verdicts(root: str, pattern: str, need_complete: bool) -> dict[str, int]:
    out = {}
    for part in PARTS:
        for _, case in case_dirs(root, f"{part}_ns3_{pattern}"):
            if need_complete and not is_complete(case):
                continue
            v = judge_verdict(case)
            if v is not None:
                out[f"{part}_{case_id(case)}"] = v[1] if v[0] else 0
    return out


def main() -> None:
    print("Table 5. Execution success and task-level accuracy (%) with the same two-stage repair budget (n = 400)")
    print(f"{'Coder':22s} {'Raw':>6s} {'Raw+R':>6s} {'Ret+R':>6s} {'Full':>6s} | {'Raw':>6s} {'Raw+R':>6s} {'Ret+R':>6s} {'Full':>6s}")
    notes = []
    for name, (tag, full_pattern) in CODERS.items():
        raw = ns3_cases(MAIN, RAW.format(c=tag), need_complete=False)
        rr = ns3_cases(ADDITIONAL, RAW_REPAIR.format(c=tag))
        ret = ns3_cases(ADDITIONAL, RET_REPAIR.format(c=tag))
        full = ns3_cases(MAIN, full_pattern, need_complete=False)
        ids = sorted(set(raw) & set(rr) & set(full))
        e = lambda d, keys: 100 * sum(d[i][2] for i in keys) / len(keys)
        exec_cells = [e(raw, ids), e(rr, ids), e(ret, sorted(set(ids) & set(ret))) if ret else None, e(full, ids)]

        t_raw = verdicts(REJUDGED, RAW.format(c=tag), False)
        t_full = verdicts(REJUDGED, full_pattern, False)
        t_rr = verdicts(ADDITIONAL, RAW_REPAIR.format(c=tag), True)
        t_ret = verdicts(ADDITIONAL, RET_REPAIR.format(c=tag), True)
        all_ids = sorted(set(t_raw) | set(t_full) | set(t_rr) | set(t_ret))
        g = lambda d: [d.get(i, 0) for i in all_ids]
        t = lambda d: 100 * sum(g(d)) / len(all_ids)
        task_cells = [t(t_raw), t(t_rr), t(t_ret) if t_ret else None, t(t_full)]

        cell = lambda v: f"{v:6.2f}" if v is not None else f"{'---':>6s}"
        print(f"{name:22s} " + " ".join(cell(v) for v in exec_cells) + " | " + " ".join(cell(v) for v in task_cells))

        _, _, p_exec = mcnemar([full[i][2] for i in ids], [rr[i][2] for i in ids])
        _, _, p_task = mcnemar(g(t_full), g(t_rr))
        gap = exec_cells[3] - exec_cells[1]
        agree = []
        for pattern in (RAW.format(c=tag), full_pattern):
            first = verdicts(MAIN, pattern, False)
            second = verdicts(REJUDGED, pattern, False)
            both = sorted(set(first) & set(second))
            agree.append(100 * sum(first[i] == second[i] for i in both) / len(both))
        notes.append(f"{name:22s} execution gap {gap:5.2f} pp (McNemar p = {p_exec:.4f}); task-level gap "
                     f"{task_cells[3] - task_cells[1]:5.2f} pp (p = {p_task:.4f}); "
                     f"Raw/Full differ from Table 4 by {abs(task_cells[0] - 100 * sum(verdicts(MAIN, RAW.format(c=tag), False).values()) / 400):.2f}"
                     f"/{abs(task_cells[3] - 100 * sum(verdicts(MAIN, full_pattern, False).values()) / 400):.2f} pp; "
                     f"judge repeats its earlier verdict on {agree[0]:.1f}% (Raw) and {agree[1]:.1f}% (Full) of programs")
    print("\nFull pipeline against Raw+Repair (exact paired McNemar tests):")
    print("\n".join(notes))


if __name__ == "__main__":
    main()
