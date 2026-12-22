"""Failure families (Fig. 5, Section 5.7 and the RQ4 answer).

Every failed attempt is assigned a family from its first compiler or runtime error, using the same classifier as the
pipeline (pipeline/report_failure_families.py). A terminal case is a case whose attempts all fail; its family is the
family of its last attempt.

Run set for Fig. 5: all ns-3 400-task runs (main configurations and ablations), the Cross30 SimPy, ns.py and INET runs,
and the 15 Cross-new20 runs with the same configurations, which together form Cross50. The separate Cross30 ns-3 runs
are left out, because the Cross50 ns-3 results come from the 400-task runs.

Repair by family: Attempt-0 failures of the locally deployed coders on ns-3, and the share of them whose case ends
with a program that builds and runs, for MIRACLE and for the raw prompt with the same repair.
"""
from __future__ import annotations

import os
import sys
from collections import Counter

from common import ADDITIONAL, MAIN, ROOT, attempt_rows, case_dirs, ok, pct, require_runs

sys.path.insert(0, os.path.join(ROOT, "pipeline"))
from report_failure_families import classify_error_family  # noqa: E402

LABELS = {
    "build_failure_other": "Other build failure",
    "missing_symbol_or_include": "Missing symbol / include",
    "api_member_or_constant_drift": "API / member drift",
    "other": "Other / unknown failure",
    "callback_signature_mismatch": "Callback sig. mismatch",
    "logging_context_mismatch": "Logging context mismatch",
    "type_conversion_mismatch": "Type conversion mismatch",
    "runtime_address_collision": "Runtime address collision",
    "const_qualifier_mismatch": "Const qualifier mismatch",
}
LOCAL_CODERS = ("qwen3-coder-next-latest", "llama33-latest", "deepseek-r1-32b-latest")


def family(row: dict) -> str:
    name = classify_error_family(row.get("first_error", ""), row["build_status"].strip(), row["run_status"].strip())
    return "other" if name in ("unknown_failure", "runtime_failure_other") else name


def fig5_runs() -> list[str]:
    require_runs()
    runs = [os.path.join(MAIN, r) for r in sorted(os.listdir(MAIN)) if not r.startswith("cross30_ns3_")]
    cross30_configs = {r.split("_", 2)[2] for r in os.listdir(MAIN) if r.startswith("cross30_")}
    runs += [os.path.join(ADDITIONAL, r) for r in sorted(os.listdir(ADDITIONAL))
             if r.startswith("crossnew20_") and r.split("_", 2)[2] in cross30_configs]
    return runs


def family_counts(runs: list[str]) -> tuple[Counter, Counter]:
    attempts, terminal = Counter(), Counter()
    for run in runs:
        for _, case in case_dirs(os.path.dirname(run), os.path.basename(run)):
            rows = attempt_rows(case)
            if not rows:
                continue
            attempts.update(family(r) for r in rows if not ok(r))
            if not any(ok(r) for r in rows):
                terminal[family(rows[-1])] += 1
    return attempts, terminal


def repair_by_family(pattern: str) -> Counter:
    """(family, repaired) counts of Attempt-0 failures for the local coders on the ns-3 400 tasks.

    The MIRACLE side pools every hybrid-retrieval run of these coders (all context sizes) except the runs whose IR
    model is Qwen3-4B, so that the IR model is the coder itself, as in the Raw+Repair runs.
    """
    out = Counter()
    for coder in LOCAL_CODERS:
        for part in ("small", "large"):
            for run, case in case_dirs(MAIN, f"{part}_ns3_{pattern}_*coder_{coder}_*"):
                if "_ir_qwen3-4b_" in run:
                    continue
                rows = attempt_rows(case)
                first = [r for r in rows if r["variant"] == "attempt0_main" and not ok(r)]
                if first:
                    out[(family(first[0]), any(ok(r) for r in rows))] += 1
    return out


def main() -> None:
    runs = fig5_runs()
    attempts, terminal = family_counts(runs)
    print(f"Fig. 5 ({len(runs)} runs)")
    print(f"  {'Family':28s} {'Failed attempts':>15s} {'Terminal cases':>15s}")
    for key in sorted(LABELS, key=lambda k: -attempts[k]):
        print(f"  {LABELS[key]:28s} {attempts[key]:15,d} {terminal[key]:15,d}")
    n_att, n_term = sum(attempts.values()), sum(terminal.values())
    top_att = attempts["missing_symbol_or_include"] + attempts["api_member_or_constant_drift"]
    top_term = terminal["missing_symbol_or_include"] + terminal["api_member_or_constant_drift"]
    print(f"  {'Total':28s} {n_att:15,d} {n_term:15,d}")
    print(f"  Missing symbol + API drift: {top_att:,} of {n_att:,} failed attempts ({pct(top_att, n_att, 0)}%), "
          f"{top_term:,} of {n_term:,} terminal cases ({pct(top_term, n_term, 0)}%)")

    print("\nAttempt-0 failures that end with an executable program (locally deployed coders, ns-3)")
    arms = {
        "MIRACLE": repair_by_family("ir1rt1rp2_retr_hybrid"),
        "Raw+Repair": repair_by_family("ir0rt0rp2_retr_none"),
    }
    for key in ("missing_symbol_or_include", "api_member_or_constant_drift"):
        cells = []
        for arm, counts in arms.items():
            fixed, total = counts[(key, True)], counts[(key, True)] + counts[(key, False)]
            cells.append(f"{arm} {fixed}/{total} = {pct(fixed, total, 1)}%")
        print(f"  {LABELS[key]:28s} " + "   ".join(cells))


if __name__ == "__main__":
    main()
