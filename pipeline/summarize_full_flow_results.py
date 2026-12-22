from __future__ import annotations

import argparse
import csv
import json
import re
import shutil
from collections import defaultdict
from pathlib import Path


SUCCESS_BUILD = "build_ok"
SUCCESS_RUN = "run_ok"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Summarize MIRACLE dataset-run case directories into case-level and paper-ready CSV summaries."
    )
    parser.add_argument("--run-dir", required=True, help="Dataset run directory created by run_dataset_full_flow.py.")
    parser.add_argument(
        "--copy-selected-outputs",
        action="store_true",
        help="Copy one selected final source file per successful case into <run-dir>/selected_outputs/.",
    )
    return parser.parse_args()


def load_rows(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def load_run_config(run_dir: Path) -> dict[str, object]:
    path = run_dir / "run_config.json"
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def stage_from_variant(variant: str) -> int:
    match = re.match(r"attempt(\d+)_", variant)
    if not match:
        return 999
    return int(match.group(1))


def branch_from_variant(variant: str) -> str:
    if "_main" in variant or variant == "attempt0_main":
        return "main"
    if "ir_context" in variant:
        return "with_ir"
    if "context" in variant:
        return "no_ir"
    return "unknown"


def is_build_ok(row: dict[str, str]) -> bool:
    return row.get("build_status", "").strip() == SUCCESS_BUILD


def is_run_ok(row: dict[str, str]) -> bool:
    return row.get("run_status", "").strip() == SUCCESS_RUN


def is_success(row: dict[str, str]) -> bool:
    return is_build_ok(row) and is_run_ok(row)


def latest_variant_row(rows: list[dict[str, str]], variant: str) -> dict[str, str] | None:
    matches = [row for row in rows if row.get("variant", "").strip() == variant]
    return matches[-1] if matches else None


def select_primary_attempt0_row(rows: list[dict[str, str]]) -> dict[str, str] | None:
    main_row = latest_variant_row(rows, "attempt0_main")
    if main_row is not None:
        return main_row
    attempt0_rows = [row for row in rows if stage_from_variant(row.get("variant", "")) == 0]
    return attempt0_rows[0] if attempt0_rows else None


def first_success_row(rows: list[dict[str, str]]) -> dict[str, str] | None:
    for row in rows:
        if is_success(row):
            return row
    return None


def resolve_case_artifact_path(case_dir: Path, raw_path: str) -> Path | None:
    cleaned = str(raw_path or "").strip()
    if not cleaned:
        return None
    path = Path(cleaned).expanduser()
    if path.exists():
        return path.resolve()
    basename = path.name
    if not basename:
        return None
    candidates = [
        case_dir / basename,
        case_dir / "logs" / basename,
    ]
    for candidate in candidates:
        if candidate.exists():
            return candidate.resolve()
    matches = sorted(case_dir.rglob(basename))
    return matches[0].resolve() if matches else None


def summarize_case(case_dir: Path, prompt_id: str) -> tuple[dict[str, object], list[dict[str, str]]]:
    log_path = case_dir / "attempt_log.csv"
    rows = load_rows(log_path) if log_path.exists() else []
    attempt0_main = select_primary_attempt0_row(rows)
    repair_rows = [row for row in rows if stage_from_variant(row.get("variant", "")) >= 1]
    winning_row = first_success_row(rows)

    stage_success: dict[int, bool] = {}
    max_stage = 0
    for row in rows:
        stage = stage_from_variant(row.get("variant", ""))
        max_stage = max(max_stage, stage)
        if is_success(row):
            stage_success[stage] = True

    summary = {
        "prompt_id": prompt_id,
        "case_id": case_dir.name,
        "ir_enabled": int((case_dir / "common_ir.json").exists()),
        "attempt0_variant": attempt0_main.get("variant", "") if attempt0_main else "",
        "attempt0_build_ok": int(bool(attempt0_main and is_build_ok(attempt0_main))),
        "attempt0_run_ok": int(bool(attempt0_main and is_run_ok(attempt0_main))),
        "attempt0_success": int(bool(attempt0_main and is_success(attempt0_main))),
        "repair_attempted": int(bool(repair_rows)),
        "final_success": int(bool(winning_row)),
        "max_stage_seen": max_stage,
        "winning_variant": winning_row.get("variant", "") if winning_row else "",
        "winning_stage": stage_from_variant(winning_row.get("variant", "")) if winning_row else "",
        "winning_branch": branch_from_variant(winning_row.get("variant", "")) if winning_row else "",
        "winning_cc_path": winning_row.get("cc_path", "") if winning_row else "",
        "winning_context_path": winning_row.get("context_path", "") if winning_row else "",
        "rows_logged": len(rows),
        "case_dir": str(case_dir),
    }
    for stage in range(0, max_stage + 1):
        summary[f"success_by_stage_le_{stage}"] = int(
            any(is_success(row) and stage_from_variant(row.get("variant", "")) <= stage for row in rows)
        )
    return summary, rows


def normalize_cumulative_stage_success(per_case_rows: list[dict[str, object]], max_stage: int) -> None:
    for row in per_case_rows:
        seen_success = False
        for stage in range(0, max_stage + 1):
            key = f"success_by_stage_le_{stage}"
            seen_success = seen_success or bool(int(row.get(key, 0)))
            row[key] = int(seen_success)


def write_csv(path: Path, rows: list[dict[str, object]]) -> None:
    if not rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames: list[str] = []
    seen: set[str] = set()
    for row in rows:
        for key in row.keys():
            if key in seen:
                continue
            seen.add(key)
            fieldnames.append(key)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def mean(values: list[int | float]) -> float:
    return float(sum(values) / len(values)) if values else 0.0


def main() -> None:
    args = parse_args()
    run_dir = Path(args.run_dir).expanduser().resolve()
    cases_root = run_dir / "cases"
    if not cases_root.exists():
        raise FileNotFoundError(f"Missing cases directory: {cases_root}")
    run_config = load_run_config(run_dir)
    effective_models_path = run_dir / "effective_models.json"
    effective_models = {}
    if effective_models_path.exists():
        effective_models = json.loads(effective_models_path.read_text(encoding="utf-8"))
    framework = str(run_config.get("framework", "")).strip()
    coder_model = str(effective_models.get("coder_model", run_config.get("coder_model", ""))).strip()
    ir_model = str(effective_models.get("ir_model", run_config.get("ir_model", ""))).strip()
    repair_model = str(effective_models.get("repair_model", run_config.get("repair_model", ""))).strip()
    parsed_error_model = str(
        effective_models.get("parsed_error_model", run_config.get("parsed_error_model", ""))
    ).strip()

    selected_outputs_dir = run_dir / "selected_outputs"
    if args.copy_selected_outputs and selected_outputs_dir.exists():
        shutil.rmtree(selected_outputs_dir)
    if args.copy_selected_outputs:
        selected_outputs_dir.mkdir(parents=True, exist_ok=True)

    per_case_rows: list[dict[str, object]] = []
    all_rows_by_variant: dict[str, list[dict[str, str]]] = defaultdict(list)

    for case_dir in sorted([path for path in cases_root.iterdir() if path.is_dir()]):
        prompt_file = case_dir / "prompt.txt"
        if not prompt_file.exists():
            continue
        prompt_id_match = re.search(r"_(\d+)$", case_dir.name)
        prompt_id = prompt_id_match.group(1) if prompt_id_match else case_dir.name
        case_summary, rows = summarize_case(case_dir, prompt_id)
        case_summary["framework"] = framework
        case_summary["coder_model"] = coder_model
        case_summary["ir_model"] = ir_model
        case_summary["repair_model"] = repair_model
        case_summary["parsed_error_model"] = parsed_error_model
        per_case_rows.append(case_summary)
        for row in rows:
            all_rows_by_variant[row.get("variant", "").strip()].append(row)

        if args.copy_selected_outputs and case_summary["final_success"]:
            winning_cc_path = resolve_case_artifact_path(case_dir, str(case_summary["winning_cc_path"]))
            if winning_cc_path is not None:
                suffix = winning_cc_path.suffix or ".txt"
                shutil.copy2(winning_cc_path, selected_outputs_dir / f"{prompt_id}{suffix}")

    if not per_case_rows:
        raise RuntimeError(f"No case summaries produced from {cases_root}")

    max_stage = max(int(row["max_stage_seen"]) for row in per_case_rows)
    normalize_cumulative_stage_success(per_case_rows, max_stage)
    overall_summary = {
        "run_dir": str(run_dir),
        "framework": framework,
        "coder_model": coder_model,
        "ir_model": ir_model,
        "repair_model": repair_model,
        "parsed_error_model": parsed_error_model,
        "num_cases": len(per_case_rows),
        "ir_enabled_rate": mean([int(row["ir_enabled"]) for row in per_case_rows]),
        "attempt0_build_success_rate": mean([int(row["attempt0_build_ok"]) for row in per_case_rows]),
        "attempt0_run_success_rate": mean([int(row["attempt0_run_ok"]) for row in per_case_rows]),
        "attempt0_success_rate": mean([int(row["attempt0_success"]) for row in per_case_rows]),
        "repair_attempt_rate": mean([int(row["repair_attempted"]) for row in per_case_rows]),
        "final_success_rate": mean([int(row["final_success"]) for row in per_case_rows]),
        "repair_gain_over_attempt0": mean([int(row["final_success"]) for row in per_case_rows])
        - mean([int(row["attempt0_success"]) for row in per_case_rows]),
    }
    for stage in range(0, max_stage + 1):
        key = f"success_rate_by_stage_le_{stage}"
        overall_summary[key] = mean([int(row.get(f"success_by_stage_le_{stage}", 0)) for row in per_case_rows])

    variant_summary_rows: list[dict[str, object]] = []
    for variant in sorted(all_rows_by_variant):
        rows = all_rows_by_variant[variant]
        variant_summary_rows.append(
            {
                "coder_model": coder_model,
                "ir_model": ir_model,
                "repair_model": repair_model,
                "parsed_error_model": parsed_error_model,
                "framework": framework,
                "variant": variant,
                "stage": stage_from_variant(variant),
                "branch": branch_from_variant(variant),
                "successes": sum(1 for row in rows if is_success(row)),
                "build_ok": sum(1 for row in rows if is_build_ok(row)),
                "run_ok": sum(1 for row in rows if is_run_ok(row)),
                "total": len(rows),
            }
        )

    progression_rows = []
    for stage in range(0, max_stage + 1):
        progression_rows.append(
            {
                "stage_limit": stage,
                "success_rate": overall_summary[f"success_rate_by_stage_le_{stage}"],
            }
        )

    summaries_dir = run_dir / "summaries"
    write_csv(summaries_dir / "case_summary.csv", per_case_rows)
    write_csv(summaries_dir / "variant_summary.csv", variant_summary_rows)
    write_csv(summaries_dir / "attempt_progression.csv", progression_rows)
    write_csv(summaries_dir / "overall_summary.csv", [overall_summary])
    (summaries_dir / "overall_summary.json").write_text(
        json.dumps(overall_summary, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    print(f"Wrote summaries to {summaries_dir}")


if __name__ == "__main__":
    main()
