from __future__ import annotations

import argparse
import csv
import json
from collections import defaultdict
from pathlib import Path
from typing import Any


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Summarize per-case llm_calls.jsonl files into case, stage, and overall overhead CSVs."
    )
    parser.add_argument("--run-dir", required=True, help="Dataset run directory containing cases/*/llm_calls.jsonl.")
    parser.add_argument(
        "--output-dir",
        default="",
        help="Output directory for CSV summaries. Defaults to --run-dir.",
    )
    return parser.parse_args()


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        rows.append(json.loads(line))
    return rows


def number(value: Any) -> float:
    if value in {None, ""}:
        return 0.0
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def integer(value: Any) -> int:
    return int(number(value))


def prompt_id_from_case(case_id: str, case_dir_name: str) -> str:
    candidate = case_id or case_dir_name
    return candidate.rsplit("_", 1)[-1] if "_" in candidate else candidate


def summarize_group(rows: list[dict[str, Any]]) -> dict[str, Any]:
    ok_rows = [row for row in rows if str(row.get("status", "")).strip() == "ok"]
    error_rows = [row for row in rows if str(row.get("status", "")).strip() == "error"]
    prompt_tokens = sum(integer(row.get("prompt_tokens")) for row in rows)
    completion_tokens = sum(integer(row.get("completion_tokens")) for row in rows)
    total_tokens = sum(integer(row.get("total_tokens")) for row in rows)
    cost_values = [number(row.get("estimated_cost_usd")) for row in rows if row.get("estimated_cost_usd") not in {None, ""}]
    latency = sum(number(row.get("latency_sec")) for row in rows)
    return {
        "llm_calls": len(rows),
        "llm_calls_ok": len(ok_rows),
        "llm_calls_error": len(error_rows),
        "latency_sec_total": round(latency, 6),
        "latency_sec_avg": round(latency / len(rows), 6) if rows else 0.0,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
        "estimated_cost_usd": round(sum(cost_values), 8) if cost_values else "",
        "cost_records_available": len(cost_values),
    }


def write_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not rows:
        path.write_text("", encoding="utf-8")
        return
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


def main() -> None:
    args = parse_args()
    run_dir = Path(args.run_dir).expanduser().resolve()
    output_dir = Path(args.output_dir).expanduser().resolve() if args.output_dir.strip() else run_dir
    cases_root = run_dir / "cases"
    if not cases_root.exists():
        raise FileNotFoundError(f"Missing cases directory: {cases_root}")

    all_rows: list[dict[str, Any]] = []
    for log_path in sorted(cases_root.glob("*/llm_calls.jsonl")):
        case_dir_name = log_path.parent.name
        for row in read_jsonl(log_path):
            row = dict(row)
            row["case_dir_name"] = case_dir_name
            row["case_id"] = str(row.get("meta_case_id") or row.get("case_id") or case_dir_name)
            row["prompt_id"] = prompt_id_from_case(row["case_id"], case_dir_name)
            all_rows.append(row)

    if not all_rows:
        raise RuntimeError(f"No llm_calls.jsonl records found under {cases_root}")

    abandoned_rows: list[dict[str, Any]] = []
    abandoned_path = run_dir / "llm_calls_abandoned.jsonl"
    if abandoned_path.exists():
        for row in read_jsonl(abandoned_path):
            row = dict(row)
            case_id = str(row.get("meta_case_id") or row.get("case_id") or row.get("abandoned_case_dir") or "")
            row["case_id"] = case_id
            row["prompt_id"] = prompt_id_from_case(case_id, case_id)
            abandoned_rows.append(row)

    case_groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    stage_groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    model_stage_groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in all_rows:
        case_groups[str(row["case_id"])].append(row)
        stage = str(row.get("stage", "")).strip() or "unknown"
        model = str(row.get("model", "")).strip() or "unknown"
        stage_groups[stage].append(row)
        model_stage_groups[(stage, model)].append(row)

    case_rows: list[dict[str, Any]] = []
    for case_id, rows in sorted(case_groups.items(), key=lambda item: prompt_id_from_case(item[0], item[0])):
        summary = summarize_group(rows)
        summary.update(
            {
                "case_id": case_id,
                "prompt_id": prompt_id_from_case(case_id, case_id),
                "stages": ",".join(sorted({str(row.get("stage", "")) for row in rows if row.get("stage")})),
            }
        )
        case_rows.append(summary)

    stage_rows: list[dict[str, Any]] = []
    for stage, rows in sorted(stage_groups.items()):
        summary = summarize_group(rows)
        summary.update({"stage": stage})
        stage_rows.append(summary)

    model_stage_rows: list[dict[str, Any]] = []
    for (stage, model), rows in sorted(model_stage_groups.items()):
        summary = summarize_group(rows)
        summary.update({"stage": stage, "model": model})
        model_stage_rows.append(summary)

    overall = summarize_group(all_rows)
    overall.update(
        {
            "run_dir": str(run_dir),
            "cases_with_llm_calls": len(case_groups),
            "stages": ",".join(sorted(stage_groups)),
        }
    )

    write_csv(output_dir / "llm_call_case_summary.csv", case_rows)
    write_csv(output_dir / "llm_call_stage_summary.csv", stage_rows)
    write_csv(output_dir / "llm_call_model_stage_summary.csv", model_stage_rows)
    write_csv(output_dir / "llm_call_overall_summary.csv", [overall])
    if abandoned_rows:
        abandoned_overall = summarize_group(abandoned_rows)
        abandoned_overall.update(
            {
                "run_dir": str(run_dir),
                "abandoned_records": len(abandoned_rows),
                "source": str(abandoned_path),
            }
        )
        write_csv(output_dir / "llm_call_abandoned_overall_summary.csv", [abandoned_overall])
    print(f"Summarized {len(all_rows)} LLM calls from {len(case_groups)} cases into {output_dir}")


if __name__ == "__main__":
    main()
