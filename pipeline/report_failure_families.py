from __future__ import annotations

import argparse
import csv
from collections import defaultdict
from pathlib import Path


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Categorize failed attempts and final case failures into broad error families across one or more MIRACLE dataset runs."
    )
    parser.add_argument(
        "--run-dirs",
        nargs="+",
        required=True,
        help="One or more MIRACLE dataset run directories.",
    )
    parser.add_argument(
        "--output-dir",
        required=True,
        help="Directory where failure-family reports will be written.",
    )
    return parser.parse_args()


def load_csv(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def write_csv(path: Path, rows: list[dict[str, object]]) -> None:
    if not rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames: list[str] = []
    seen: set[str] = set()
    for row in rows:
        for key in row:
            if key in seen:
                continue
            seen.add(key)
            fieldnames.append(key)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def stage_from_variant(variant: str) -> int:
    if variant.startswith("attempt"):
        try:
            return int(variant.split("_", 1)[0].replace("attempt", ""))
        except Exception:
            return 999
    return 999


def classify_error_family(first_error: str, build_status: str, run_status: str) -> str:
    text = str(first_error).strip().lower()
    if build_status == "build_ok" and run_status == "run_ok":
        return "success"
    if "g_log" in text or "log-macros-enabled.h" in text:
        return "logging_context_mismatch"
    if "address collision" in text:
        return "runtime_address_collision"
    if "makecallback" in text or "no matching function for call" in text or "callback" in text:
        return "callback_signature_mismatch"
    if "discards qualifiers" in text:
        return "const_qualifier_mismatch"
    if "cannot convert" in text or "invalid conversion" in text:
        return "type_conversion_mismatch"
    if "has no member named" in text or "is not a member of" in text:
        return "api_member_or_constant_drift"
    if "was not declared in this scope" in text or "no such file or directory" in text:
        return "missing_symbol_or_include"
    if build_status == "run_fail":
        return "runtime_failure_other"
    if build_status == "build_fail":
        return "build_failure_other"
    return "unknown_failure"


def main() -> None:
    args = parse_args()
    output_dir = Path(args.output_dir).expanduser().resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    failed_attempt_rows: list[dict[str, object]] = []
    terminal_failure_rows: list[dict[str, object]] = []
    prompt_matrix: dict[str, dict[str, object]] = defaultdict(dict)

    for run_dir_value in args.run_dirs:
        run_dir = Path(run_dir_value).expanduser().resolve()
        run_label = run_dir.name
        case_summary_path = run_dir / "summaries" / "case_summary.csv"
        if not case_summary_path.exists():
            raise FileNotFoundError(f"Missing case summary: {case_summary_path}")
        case_summaries = {row["case_id"]: row for row in load_csv(case_summary_path)}
        cases_root = run_dir / "cases"
        if not cases_root.exists():
            raise FileNotFoundError(f"Missing cases directory: {cases_root}")

        for case_dir in sorted(path for path in cases_root.iterdir() if path.is_dir()):
            log_path = case_dir / "attempt_log.csv"
            if not log_path.exists():
                continue
            rows = load_csv(log_path)
            if not rows:
                continue
            case_id = case_dir.name
            case_summary = case_summaries.get(case_id, {})
            prompt_id = case_summary.get("prompt_id", case_id)

            last_row = rows[-1]
            terminal_family = classify_error_family(
                last_row.get("first_error", ""),
                last_row.get("build_status", ""),
                last_row.get("run_status", ""),
            )

            prompt_matrix[prompt_id][f"{run_label}__final_success"] = int(case_summary.get("final_success", "0") or 0)
            prompt_matrix[prompt_id][f"{run_label}__attempt0_success"] = int(case_summary.get("attempt0_success", "0") or 0)
            prompt_matrix[prompt_id][f"{run_label}__winning_stage"] = case_summary.get("winning_stage", "")
            prompt_matrix[prompt_id][f"{run_label}__terminal_family"] = terminal_family

            for row in rows:
                build_status = row.get("build_status", "").strip()
                run_status = row.get("run_status", "").strip()
                if build_status == "build_ok" and run_status == "run_ok":
                    continue
                family = classify_error_family(row.get("first_error", ""), build_status, run_status)
                failed_attempt_rows.append(
                    {
                        "run_label": run_label,
                        "prompt_id": prompt_id,
                        "case_id": case_id,
                        "variant": row.get("variant", ""),
                        "stage": stage_from_variant(row.get("variant", "")),
                        "build_status": build_status,
                        "run_status": run_status,
                        "family": family,
                        "first_error": row.get("first_error", ""),
                    }
                )

            if int(case_summary.get("final_success", "0") or 0) == 0:
                terminal_failure_rows.append(
                    {
                        "run_label": run_label,
                        "prompt_id": prompt_id,
                        "case_id": case_id,
                        "terminal_variant": last_row.get("variant", ""),
                        "terminal_stage": stage_from_variant(last_row.get("variant", "")),
                        "terminal_family": terminal_family,
                        "terminal_first_error": last_row.get("first_error", ""),
                    }
                )

    failed_attempt_summary = []
    grouped_attempt_families: dict[tuple[str, str], int] = defaultdict(int)
    for row in failed_attempt_rows:
        grouped_attempt_families[(str(row["run_label"]), str(row["family"]))] += 1
    for (run_label, family), count in sorted(grouped_attempt_families.items()):
        failed_attempt_summary.append(
            {
                "run_label": run_label,
                "family": family,
                "count": count,
                "scope": "all_failed_attempts",
            }
        )

    terminal_failure_summary = []
    grouped_terminal_families: dict[tuple[str, str], int] = defaultdict(int)
    for row in terminal_failure_rows:
        grouped_terminal_families[(str(row["run_label"]), str(row["terminal_family"]))] += 1
    for (run_label, family), count in sorted(grouped_terminal_families.items()):
        terminal_failure_summary.append(
            {
                "run_label": run_label,
                "family": family,
                "count": count,
                "scope": "terminal_case_failures",
            }
        )

    prompt_matrix_rows: list[dict[str, object]] = []
    for prompt_id in sorted(prompt_matrix, key=lambda item: int(item) if str(item).isdigit() else str(item)):
        row = {"prompt_id": prompt_id}
        row.update(prompt_matrix[prompt_id])
        prompt_matrix_rows.append(row)

    write_csv(output_dir / "failed_attempt_rows.csv", failed_attempt_rows)
    write_csv(output_dir / "failed_attempt_family_summary.csv", failed_attempt_summary)
    write_csv(output_dir / "terminal_case_failures.csv", terminal_failure_rows)
    write_csv(output_dir / "terminal_failure_family_summary.csv", terminal_failure_summary)
    write_csv(output_dir / "prompt_failure_matrix.csv", prompt_matrix_rows)
    print(output_dir / "failed_attempt_rows.csv")
    print(output_dir / "terminal_case_failures.csv")
    print(output_dir / "prompt_failure_matrix.csv")


if __name__ == "__main__":
    main()
