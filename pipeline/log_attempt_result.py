from __future__ import annotations

import argparse
import csv
import json
from datetime import datetime, timezone
from pathlib import Path


CSV_COLUMNS = (
    "logged_at_utc",
    "case_id",
    "variant",
    "sample_label",
    "build_status",
    "run_status",
    "first_error",
    "cc_path",
    "context_path",
    "ir_path",
    "notes",
)


def build_result_row(
    *,
    case_id: str,
    variant: str,
    sample_label: str,
    build_status: str,
    run_status: str = "not_run",
    first_error: str = "",
    cc_path: str = "",
    context_path: str = "",
    ir_path: str = "",
    notes: str = "",
) -> dict[str, str]:
    timestamp = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    return {
        "logged_at_utc": timestamp,
        "case_id": case_id.strip(),
        "variant": variant.strip(),
        "sample_label": sample_label.strip(),
        "build_status": build_status.strip(),
        "run_status": run_status.strip(),
        "first_error": first_error.strip(),
        "cc_path": cc_path.strip(),
        "context_path": context_path.strip(),
        "ir_path": ir_path.strip(),
        "notes": notes.strip(),
    }


def append_result_row(output_dir: Path, row: dict[str, str]) -> None:
    append_csv_row(output_dir / "attempt_log.csv", row)
    append_jsonl_row(output_dir / "attempt_log.jsonl", row)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Append one Attempt-0 manual result row to CSV and JSONL logs."
    )
    parser.add_argument("--output-dir", required=True, help="Directory where attempt_log.csv/jsonl will be stored.")
    parser.add_argument("--case-id", required=True, help="Case identifier, for example cmp_267_new_only.")
    parser.add_argument("--variant", required=True, help="Variant name, for example 04_evidence.")
    parser.add_argument(
        "--sample-label",
        required=True,
        help="Free-form label for this exact generation/run, for example run1_try2.",
    )
    parser.add_argument(
        "--build-status",
        required=True,
        choices=("build_ok", "build_fail"),
        help="Build outcome for this sample.",
    )
    parser.add_argument(
        "--run-status",
        default="not_run",
        choices=("run_ok", "run_fail", "not_run"),
        help="Run outcome for this sample.",
    )
    parser.add_argument("--first-error", default="", help="First build/run error line, if any.")
    parser.add_argument("--cc-path", default="", help="Path to the generated source file.")
    parser.add_argument("--context-path", default="", help="Path to the context JSON used for this sample.")
    parser.add_argument("--ir-path", default="", help="Path to the task IR JSON used for this sample.")
    parser.add_argument("--notes", default="", help="Optional short notes.")
    return parser.parse_args()


def append_csv_row(path: Path, row: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    file_exists = path.exists()
    with path.open("a", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_COLUMNS)
        if not file_exists:
            writer.writeheader()
        writer.writerow(row)


def append_jsonl_row(path: Path, row: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=True) + "\n")


def main() -> None:
    args = parse_args()
    output_dir = Path(args.output_dir)
    row = build_result_row(
        case_id=args.case_id,
        variant=args.variant,
        sample_label=args.sample_label,
        build_status=args.build_status,
        run_status=args.run_status,
        first_error=args.first_error,
        cc_path=args.cc_path,
        context_path=args.context_path,
        ir_path=args.ir_path,
        notes=args.notes,
    )
    append_result_row(output_dir, row)
    print(f"Logged result to {output_dir / 'attempt_log.csv'}")


if __name__ == "__main__":
    main()
