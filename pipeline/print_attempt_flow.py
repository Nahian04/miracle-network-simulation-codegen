from __future__ import annotations

import argparse
import csv
from pathlib import Path


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Print the latest Attempt-0 and Attempt-1 status flow for one case/variant pair."
    )
    parser.add_argument("--output-dir", required=True, help="Case directory containing attempt_log.csv.")
    parser.add_argument("--case-id", required=True, help="Case identifier, for example cmp_267.")
    parser.add_argument("--attempt0-variant", required=True, help="Attempt-0 variant name.")
    parser.add_argument("--attempt1-variant", default="", help="Optional Attempt-1 repair variant name.")
    return parser.parse_args()


def load_rows(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        raise FileNotFoundError(f"Attempt log does not exist: {path}")
    with path.open(newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def select_latest_row(rows: list[dict[str, str]], case_id: str, variant: str) -> dict[str, str] | None:
    for row in reversed(rows):
        if row.get("case_id", "").strip() != case_id.strip():
            continue
        if row.get("variant", "").strip() != variant.strip():
            continue
        return row
    return None


def is_success(row: dict[str, str]) -> bool:
    return row.get("build_status", "").strip() == "build_ok" and row.get("run_status", "").strip() == "run_ok"


def format_status(row: dict[str, str]) -> str:
    sample_label = row.get("sample_label", "").strip()
    build_status = row.get("build_status", "").strip() or "unknown"
    run_status = row.get("run_status", "").strip() or "unknown"
    first_error = row.get("first_error", "").strip()
    base = f"{sample_label}: build={build_status}, run={run_status}"
    if first_error:
        return f"{base}\nfirst_error: {first_error}"
    return base


def main() -> None:
    args = parse_args()
    rows = load_rows(Path(args.output_dir).expanduser().resolve() / "attempt_log.csv")

    attempt0 = select_latest_row(rows, args.case_id, args.attempt0_variant)
    if attempt0 is None:
        raise ValueError(
            f"No logged Attempt-0 row found for case_id={args.case_id!r}, variant={args.attempt0_variant!r}"
        )

    print(f"Attempt 0 [{args.attempt0_variant}]")
    print(format_status(attempt0))

    if is_success(attempt0):
        print("Attempt 1")
        print("not needed")
        return

    attempt1_variant = args.attempt1_variant.strip()
    print("Attempt 1")
    if not attempt1_variant:
        print("not run yet")
        return

    attempt1 = select_latest_row(rows, args.case_id, attempt1_variant)
    if attempt1 is None:
        print("not run yet")
        return

    print(f"[{attempt1_variant}]")
    print(format_status(attempt1))


if __name__ == "__main__":
    main()
