"""Shared helpers for the analysis scripts.

All scripts read the per-case records in results/runs, which hold three groups of runs:
  main_runs        the runs behind the main ns-3 and Cross30 results
  additional_runs  matched-repair baselines, Cross-new20 tasks, retrieval variants, runs without framework rules,
                   and the cost subset
  rejudged_runs    the main API-based ns-3 runs judged again by both judges in one pass
Each case folder holds attempt_log.csv (build and run status of every attempt), the judge verdicts, the LLM call
log, and the final generated program.
"""
from __future__ import annotations

import csv
import glob
import json
import math
import os
from decimal import ROUND_HALF_UP, Decimal
from math import comb

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUNS = os.path.join(ROOT, "results", "runs")
MAIN = os.path.join(RUNS, "main_runs")
ADDITIONAL = os.path.join(RUNS, "additional_runs")
REJUDGED = os.path.join(RUNS, "rejudged_runs")
DATASETS = os.path.join(ROOT, "pipeline", "framework_datasets")
RESULTS = os.path.join(ROOT, "results")

PARTS = ("small", "large")
NS3_TASKS = 400  # SIMCODE ns-3 tasks: 182 small + 218 large


def ok(row: dict) -> bool:
    return row["build_status"] == "build_ok" and row["run_status"] == "run_ok"


def attempt_rows(case_dir: str) -> list[dict]:
    path = os.path.join(case_dir, "attempt_log.csv")
    if not os.path.exists(path):
        return []
    with open(path, newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def stage_success(rows: list[dict]) -> tuple[bool, bool, bool]:
    """Execution success after Attempt-0, after the first repair, and after the second repair."""
    a0 = any(ok(r) for r in rows if r["variant"] == "attempt0_main")
    a1 = a0 or any(ok(r) for r in rows if r["variant"] == "attempt1_main_repair")
    a2 = any(ok(r) for r in rows)
    return a0, a1, a2


def case_id(case_dir: str) -> str:
    return os.path.basename(case_dir.rstrip("/")).rsplit("_", 1)[-1]


def require_runs() -> None:
    if not os.path.isdir(RUNS):
        raise SystemExit("results/runs not found. Extract it first: tar -xJf results/runs.tar.xz -C results")


def case_dirs(root: str, pattern: str):
    require_runs()
    for run in sorted(glob.glob(os.path.join(root, pattern))):
        for case in sorted(glob.glob(os.path.join(run, "cases", "*", ""))):
            yield run, case.rstrip("/")


def is_complete(case_dir: str) -> bool:
    return os.path.exists(os.path.join(case_dir, "case_complete.json"))


def ns3_cases(root: str, pattern: str, need_complete: bool = True) -> dict[str, tuple[bool, bool, bool]]:
    """Stage-wise execution success for the 400 ns-3 tasks, keyed small_<id> / large_<id>."""
    out = {}
    for part in PARTS:
        for _, case in case_dirs(root, f"{part}_ns3_{pattern}"):
            rows = attempt_rows(case)
            if rows and (is_complete(case) or not need_complete):
                out[f"{part}_{case_id(case)}"] = stage_success(rows)
    return out


def judge_verdict(case_dir: str, name: str = "task_accuracy_judgment.json"):
    """(judged, success) for one judge file; a missing file means the program was not judged."""
    path = os.path.join(case_dir, name)
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as handle:
        j = json.load(handle)
    judged = j.get("judge_status") == "judged"
    success = judged and str(j.get("final_task_success")) == "1"
    return judged, int(success)


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return 0.0, 0.0
    p = k / n
    d = 1 + z * z / n
    c = p + z * z / (2 * n)
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return (c - h) / d * 100, (c + h) / d * 100


def mcnemar(a: list, b: list) -> tuple[int, int, float]:
    """Exact two-sided McNemar test on paired binary outcomes. Returns (a-only, b-only, p)."""
    n10 = sum(1 for x, y in zip(a, b) if x and not y)
    n01 = sum(1 for x, y in zip(a, b) if y and not x)
    n = n10 + n01
    p = 1.0 if n == 0 else min(1.0, 2 * sum(comb(n, i) for i in range(min(n10, n01) + 1)) / 2 ** n)
    return n10, n01, p


def pct(k: int, n: int, digits: int = 2) -> str:
    """Percentage rounded half up, as in the paper (e.g. 33/80 = 41.25 -> 41.3 with one digit)."""
    if not n:
        return "n/a"
    value = Decimal(100 * k) / Decimal(n)
    return str(value.quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP))
