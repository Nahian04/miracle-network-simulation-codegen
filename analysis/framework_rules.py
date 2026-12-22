"""Sections 5.5, 5.6, and 6.1: effect of the framework rules for ns.py and INET, and use of the ns.py API.

Part 1 compares GPT-5.4-nano with and without the framework rules (runs with the prefixes nc30_ and ncnew20_ were
made with MIRACLE_FRAMEWORK_RULES=off) for Raw+Repair and for MIRACLE (GPT-5.4-nano IR) on the 50 Cross50 tasks.
Part 2 counts how many executed ns.py programs import ns.py, using the first program that builds and runs.
"""
from __future__ import annotations

import glob
import os
import re

from common import ADDITIONAL, DATASETS, MAIN, attempt_rows, case_dirs, case_id, is_complete, mcnemar, ok, pct

NANO = "gpt54nano"
RAW_REPAIR = "ir0rt0rp2_retr_none_ir_none_coder_{c}_*"
FULL = "ir1rt1rp2_retr_hybrid_ir_{c}_coder_{c}_*"
IMPORT_NSPY = re.compile(r"^\s*(import ns\b|from ns[. ])", re.M)


def ids_of(fw: str, folder: str) -> set[str]:
    return {os.path.basename(p)[:-4] for p in glob.glob(os.path.join(DATASETS, fw, folder, "prompts", "*.txt"))}


def outcomes(root: str, pattern: str, ids: set[str], need_complete: bool = True) -> dict[str, bool]:
    out = {}
    for _, case in case_dirs(root, pattern):
        rows = attempt_rows(case)
        if case_id(case) in ids and rows and (is_complete(case) or not need_complete):
            out[case_id(case)] = any(ok(r) for r in rows)
    return out


def configuration(fw: str, rules: bool, kind: str) -> dict[str, bool]:
    i30, i20 = ids_of(fw, "cross_framework_30"), ids_of(fw, "cross_framework_new20")
    arm = (RAW_REPAIR if kind == "raw_repair" else FULL).format(c=NANO)
    if rules:
        first = (outcomes(ADDITIONAL, f"cross30_{fw}_{arm}", i30) if kind == "raw_repair"
                 else outcomes(MAIN, f"cross30_{fw}_{arm}", i30, need_complete=False))
        second = outcomes(ADDITIONAL, f"crossnew20_{fw}_{arm}", i20)
    else:
        first = outcomes(ADDITIONAL, f"nc30_{fw}_{arm}", i30)
        second = outcomes(ADDITIONAL, f"ncnew20_{fw}_{arm}", i20)
    return {**{"30_" + k: v for k, v in first.items()}, **{"20_" + k: v for k, v in second.items()}}


def framework_rules() -> None:
    print("Part 1. Tasks that build and run (of 50), GPT-5.4-nano, with and without framework rules")
    for fw in ("nspy", "inet"):
        print(f"  {fw}")
        for rules in (True, False):
            rr, full = configuration(fw, rules, "raw_repair"), configuration(fw, rules, "full")
            ids = sorted(set(rr) & set(full))
            only_full, only_rr, p = mcnemar([full[i] for i in ids], [rr[i] for i in ids])
            state = "with rules   " if rules else "without rules"
            print(f"    {state}  Raw+Repair {sum(rr.values()):2d}/{len(rr)}   MIRACLE {sum(full.values()):2d}/{len(full)}   "
                  f"MIRACLE-only {only_full}, Raw+Repair-only {only_rr}, McNemar p = {p:.4f}")


def imports_nspy(root: str, patterns: list[tuple[str, set]]) -> tuple[int, int]:
    executed = importing = 0
    for pattern, ids in patterns:
        for _, case in case_dirs(root, pattern):
            rows = attempt_rows(case)
            if case_id(case) not in ids or not rows or not is_complete(case) and root == ADDITIONAL:
                continue
            first_ok = next((r for r in rows if ok(r)), None)
            if first_ok is None:
                continue
            executed += 1
            program = os.path.join(case, first_ok["variant"] + ".py")
            if os.path.exists(program):
                with open(program, encoding="utf-8", errors="replace") as handle:
                    importing += bool(IMPORT_NSPY.search(handle.read()))
    return importing, executed


def nspy_api_use() -> None:
    i30, i20 = ids_of("nspy", "cross_framework_30"), ids_of("nspy", "cross_framework_new20")
    print("\nPart 2. Executed ns.py programs that import ns.py (with framework rules)")
    for coder, label in ((NANO, "GPT-5.4-nano"), ("gemini31flashlite", "Gemini-3.1-Flash-Lite")):
        arm = RAW_REPAIR.format(c=coder)
        k, n = imports_nspy(ADDITIONAL, [(f"cross30_nspy_{arm}", i30), (f"crossnew20_nspy_{arm}", i20)])
        print(f"  Raw+Repair, {label:22s} {k}/{n}")
    arm = FULL.format(c=NANO)
    k30, n30 = imports_nspy(MAIN, [(f"cross30_nspy_{arm}", i30)])
    k20, n20 = imports_nspy(ADDITIONAL, [(f"crossnew20_nspy_{arm}", i20)])
    print(f"  MIRACLE, {'GPT-5.4-nano':24s} {k30 + k20}/{n30 + n20} ({pct(k30 + k20, n30 + n20, 1)}%)")


if __name__ == "__main__":
    framework_rules()
    nspy_api_use()
