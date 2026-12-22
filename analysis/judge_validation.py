"""Section 5.2, Fig. 3 data, and Table 6: validation of the LLM judge.

Part 1 compares the main judge (Qwen3-Coder-Next) with a second judge (Devstral Small 2) on the executed ns-3
programs of eleven configurations, counting only programs with a valid verdict from both judges.
Part 2 compares the judges with the manual check of 40 executed programs (results/manual_check.csv), with Cohen's
kappa and a permutation test (100,000 shuffles of the manual labels, fixed seed).
"""
from __future__ import annotations

import csv
import glob
import json
import os
import random

from common import ADDITIONAL, PARTS, REJUDGED, RESULTS, case_dirs

CONFIGS = [
    ("Gemini-3.1-Flash-Lite", "Raw", "ir0rt0rp0_retr_none_ir_none_coder_gemini31flashlite"),
    ("Gemini-3.1-Flash-Lite", "Raw+Repair", "ir0rt0rp2_retr_none_ir_none_coder_gemini31flashlite"),
    ("Gemini-3.1-Flash-Lite", "Retrieval+Repair", "ir0rt1rp2_retr_hybrid_ir_none_coder_gemini31flashlite"),
    ("Gemini-3.1-Flash-Lite", "MIRACLE", "ir1rt1rp2_retr_hybrid_ir_qwen3-4b_coder_gemini31flashlite"),
    ("GPT-4.1", "Raw", "ir0rt0rp0_retr_none_ir_none_coder_gpt41"),
    ("GPT-4.1", "Raw+Repair", "ir0rt0rp2_retr_none_ir_none_coder_gpt41"),
    ("GPT-4.1", "MIRACLE", "ir1rt1rp2_retr_hybrid_ir_gpt54nano_coder_gpt41"),
    ("GPT-5.4-nano", "Raw", "ir0rt0rp0_retr_none_ir_none_coder_gpt54nano"),
    ("GPT-5.4-nano", "Raw+Repair", "ir0rt0rp2_retr_none_ir_none_coder_gpt54nano"),
    ("GPT-5.4-nano", "Retrieval+Repair", "ir0rt1rp2_retr_hybrid_ir_none_coder_gpt54nano"),
    ("GPT-5.4-nano", "MIRACLE", "ir1rt1rp2_retr_hybrid_ir_gpt54nano_coder_gpt54nano"),
]
MANUAL_RUNS = {
    "gemini_full": "ir1rt1rp2_retr_hybrid_ir_qwen3-4b_coder_gemini31flashlite_repair_gemini31flashlite_parser_gemini31flashlite_full_top10_ctx3",
    "gpt41_full": "ir1rt1rp2_retr_hybrid_ir_gpt54nano_coder_gpt41_repair_gpt41_parser_gpt41_full_top10_ctx3",
}


def load(path: str):
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as handle:
        j = json.load(handle)
    return j.get("judge_status") == "judged", str(j.get("final_task_success")) == "1"


def judge_pairs(arm: str) -> list[tuple[bool, bool]]:
    pairs = []
    for root in (REJUDGED, ADDITIONAL):
        for part in PARTS:
            for _, case in case_dirs(root, f"{part}_ns3_{arm}_*"):
                main_v = load(os.path.join(case, "task_accuracy_judgment.json"))
                second_v = load(os.path.join(case, "task_accuracy_devstral_judgment.json"))
                if main_v and second_v and main_v[0] and second_v[0]:
                    pairs.append((main_v[1], second_v[1]))
    return pairs


def kappa(x: list, y: list) -> float:
    n = len(x)
    po = sum(a == b for a, b in zip(x, y)) / n
    px, py = sum(x) / n, sum(y) / n
    pe = px * py + (1 - px) * (1 - py)
    return (po - pe) / (1 - pe) if pe < 1 else 1.0


def two_judges() -> None:
    print("Part 1. Main judge against the second judge (executed programs judged validly by both)")
    print(f"{'Coder':22s} {'Configuration':17s} {'n':>5s} {'Main pass':>10s} {'Second pass':>12s} {'Agreement':>10s} {'kappa':>6s}")
    every = []
    for coder, label, arm in CONFIGS:
        pairs = judge_pairs(arm)
        every += pairs
        n = len(pairs)
        main_pass = 100 * sum(m for m, _ in pairs) / n
        second_pass = 100 * sum(s for _, s in pairs) / n
        agree = 100 * sum(m == s for m, s in pairs) / n
        print(f"{coder:22s} {label:17s} {n:5d} {main_pass:9.1f}% {second_pass:11.1f}% {agree:9.1f}% "
              f"{kappa([m for m, _ in pairs], [s for _, s in pairs]):6.2f}")
    n = len(every)
    print(f"{'All configurations':40s} {n:5d} {100 * sum(m for m, _ in every) / n:9.1f}% "
          f"{100 * sum(s for _, s in every) / n:11.1f}% {100 * sum(m == s for m, s in every) / n:9.1f}% "
          f"{kappa([m for m, _ in every], [s for _, s in every]):6.2f}")


def manual_check() -> None:
    with open(os.path.join(RESULTS, "manual_check.csv"), newline="", encoding="utf-8") as handle:
        rows = {r["audit_id"]: r for r in csv.DictReader(handle)}
    ids = sorted(rows)

    def rerun_verdict(audit_id: str, file_name: str) -> int:
        r = rows[audit_id]
        pattern = os.path.join(REJUDGED, f"{r['partition']}_ns3_{MANUAL_RUNS[r['configuration']]}", "cases",
                               f"*_{r['prompt_id']}", file_name)
        verdict = load(glob.glob(pattern)[0])
        return int(verdict[0] and verdict[1])

    judges = {
        "main judge (verdicts used in the paper)": {a: int(rows[a]["judge_verdict"]) for a in ids},
        "main judge, repeated run": {a: rerun_verdict(a, "task_accuracy_judgment.json") for a in ids},
        "second judge": {a: rerun_verdict(a, "task_accuracy_devstral_judgment.json") for a in ids},
    }
    criteria = (
        ("main scenario works = correct (MATCH or PARTIAL)", lambda label: label in ("MATCH", "PARTIAL")),
        ("every explicit requirement holds = correct (MATCH only)", lambda label: label == "MATCH"),
    )
    print("\nPart 2. Judges against the manual check of 40 executed programs")
    rng = random.Random(7)
    shuffles = 100_000
    for name, correct in reversed(criteria):
        print(f"  {name}")
        for judge_name, verdicts in judges.items():
            human = [int(correct(rows[a]["manual_label"])) for a in ids]
            judged = [verdicts[a] for a in ids]
            agree = sum(x == y for x, y in zip(judged, human))
            shuffled = human[:]
            hits = 0
            for _ in range(shuffles):
                rng.shuffle(shuffled)
                hits += sum(x == y for x, y in zip(judged, shuffled)) >= agree
            print(f"    {judge_name:40s} agreement {agree}/40 = {100 * agree / 40:.1f}%, kappa {kappa(judged, human):.2f}, "
                  f"permutation p = {hits / shuffles:.3f}")
    paper = judges["main judge (verdicts used in the paper)"]
    human = {a: int(rows[a]["manual_label"] in ("MATCH", "PARTIAL")) for a in ids}
    cell = lambda j, h: sum(1 for a in ids if paper[a] == j and human[a] == h)
    print("\nTable 6. Main judge against the manual check (main scenario works = correct)")
    print(f"  {'':18s} {'Manual: correct':>16s} {'Manual: incorrect':>18s}")
    for j, label in ((1, "Judge: correct"), (0, "Judge: incorrect")):
        print(f"  {label:18s} {cell(j, 1):6d} ({100 * cell(j, 1) / 40:.1f}%) {cell(j, 0):9d} ({100 * cell(j, 0) / 40:.1f}%)")


if __name__ == "__main__":
    two_judges()
    manual_check()
