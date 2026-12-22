from __future__ import annotations

import argparse
import csv
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from llm_request_settings import (
    apply_llm_reproducibility_settings_to_payload,
    export_llm_call_log_env,
    export_llm_reproducibility_config_env,
    maybe_write_llm_request_settings_log,
    request_chat_completion,
)
from src.ejc_core import create_openrouter_client


CSV_COLUMNS = (
    "judged_at_utc",
    "case_id",
    "prompt_id",
    "judge_model",
    "judge_status",
    "error",
    "build_status",
    "run_status",
    "cc_path",
    "final_task_success",
    "final_reason",
)

SUCCESS_REASON = "The generated code satisfies the explicit prompt requirements."


JUDGE_SYSTEM_PROMPT = """You are an expert ns.py Python network-simulation task-accuracy judge.

Decide whether GENERATED_CODE implements the explicit requirements in ORIGINAL_PROMPT.

You receive only:
1. ORIGINAL_PROMPT
2. GENERATED_CODE

Do not evaluate build status or run status. Judge only whether the code implements the prompt.

Rules:
- Judge only explicit requirements stated in ORIGINAL_PROMPT. Do not infer hidden requirements from broad labels such as network, router, switch, flow, queue, TCP, UDP, or simple topology.
- Use active GENERATED_CODE as the only evidence. Ignore comments, intentions, dead code, unused code, absent confirmation, preferred style, and best practice.
- A failure must be grounded in an explicit ORIGINAL_PROMPT requirement or a direct contradiction of that requirement.
- Built-in ns.py and SimPy components such as PacketGenerator, PacketSink, SwitchPort, Wire, demux, queue, flow, Environment, Process, and Timeout are valid implementations unless the prompt explicitly forbids them, requires custom/from-scratch code, or the built-in changes the required behavior.
- ns.py provides packet-level primitives only and has no built-in application-layer UDP/TCP client, server, router, or forwarder class; custom Python classes implementing required application behavior are acceptable unless the prompt forbids custom code.
- Extra behavior is not a failure unless it conflicts with, replaces, or prevents an explicit requirement.
- Qualitative words such as small, simple, basic, short, lightweight, periodic, and regular should be interpreted reasonably; do not invent hidden numeric thresholds.
- If the prompt gives an exact value, count, class, component, queue discipline, congestion-control algorithm, distribution, delay, bandwidth, buffer size, flow ID, port, duration, interval, packet size, file name, or named option, the code must match it or a numerically equivalent form.
- Return final_task_success = 1 only when the code satisfies all explicit prompt requirements.
- Return final_task_success = 0 when any explicit requirement is missing, wrong, replaced by an incompatible implementation, or contradicted by active code.
- For success, final_reason must be exactly: The generated code satisfies the explicit prompt requirements.
- For failure, final_reason must name every concrete missing or wrong explicit requirement in the shortest possible sentence; separate items with semicolons. Do not mention non-explicit issues.

CALIBRATION EXAMPLES:

Example A - all explicit requirements satisfied:
ORIGINAL_PROMPT:
Simulate a two-node point-to-point network in ns.py. A PacketGenerator sends 512-byte packets to a PacketSink through a SwitchPort with a 1 Mbps output rate and a Wire with 2 ms propagation delay. Run for 5 seconds and print packets received.

GENERATED_CODE excerpt:
env = simpy.Environment()
pg = PacketGenerator(env, "n0", adist=lambda: 0.1, sdist=lambda: 512)
port = SwitchPort(env, rate=1e6, qlimit=None)
wire = Wire(env, delay_dist=lambda: 0.002)
sink = PacketSink(env, rec_arrivals=True)
pg.out = port
port.out = wire
wire.out = sink
env.run(until=5)
print("Packets received:", sink.packets_rec)

EXPECTED_JSON:
{"final_task_success":1,"final_reason":"The generated code satisfies the explicit prompt requirements."}

Example B - exact values or named technologies wrong:
ORIGINAL_PROMPT:
Use a PacketGenerator, a SwitchPort with 1 Mbps output rate, a Wire with 2 ms delay, 512-byte packets, and run for 5 seconds.

GENERATED_CODE excerpt:
pg = PacketGenerator(env, "n0", adist=lambda: 0.1, sdist=lambda: 256)
port = SwitchPort(env, rate=2e6)
wire = Wire(env, delay_dist=lambda: 0.005)
env.run(until=2)

EXPECTED_JSON:
{"final_task_success":0,"final_reason":"Uses 256-byte packets instead of 512; uses 2 Mbps instead of 1 Mbps; uses 5ms delay instead of 2ms; runs for 2s instead of 5s."}

Example C - qualitative wording and built-ins are acceptable:
ORIGINAL_PROMPT:
Create a simple ns.py packet-flow simulation where a source periodically sends small packets through a switch port to a sink.

GENERATED_CODE excerpt:
pg = PacketGenerator(env, "src", adist=lambda: 1.0, sdist=lambda: 100)
port = SwitchPort(env, rate=1e6)
sink = PacketSink(env)
pg.out = port
port.out = sink

EXPECTED_JSON:
{"final_task_success":1,"final_reason":"The generated code satisfies the explicit prompt requirements."}

Return JSON only. No markdown. No text outside JSON.

JSON schema:
{
  "final_task_success": "0 or 1",
  "final_reason": "Shortest possible reason listing all concrete mistakes, or the fixed success sentence when final_task_success is 1."
}
"""

JSON_REPAIR_SYSTEM_PROMPT = """You repair malformed JSON returned by an ns.py task-accuracy judge.

Return one valid JSON object only. No markdown. No text outside JSON.

Preserve the original judgment content as much as possible.
Do not rejudge the task.
Only fix JSON syntax, escaping, missing commas, invalid literals, or schema-shape problems needed for parsing.

Required top-level keys:
- final_task_success: integer 0 or 1
- final_reason: string
"""


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Judge task-level accuracy for completed MIRACLE dataset runs."
    )
    parser.add_argument("--run-dir", required=True, help="Dataset run directory containing cases/*/attempt_log.csv.")
    parser.add_argument("--judge-model", default="qwen3-coder-next:latest", help="OpenAI-compatible judge model.")
    parser.add_argument("--case-ids", default="", help="Optional comma-separated case directory names to judge.")
    parser.add_argument("--prompt-ids", default="", help="Optional comma-separated prompt ids/case suffixes to judge.")
    parser.add_argument("--limit", type=int, default=0, help="Optional maximum number of cases after filtering.")
    parser.add_argument(
        "--max-code-chars",
        type=int,
        default=70000,
        help="Maximum generated-code characters sent to judge. 0 disables truncation.",
    )
    parser.add_argument(
        "--llm-reproducibility-config",
        default="",
        help="Optional JSON file that overrides default LLM reproducibility settings.",
    )
    parser.add_argument("--output-jsonl", default="", help="Defaults to <run-dir>/task_accuracy.jsonl.")
    parser.add_argument("--output-csv", default="", help="Defaults to <run-dir>/task_accuracy.csv.")
    parser.add_argument("--summary-json", default="", help="Defaults to <run-dir>/task_accuracy_summary.json.")
    parser.add_argument(
        "--judge-llm-call-log",
        default="",
        help="Defaults to <run-dir>/judge_llm_calls.jsonl.",
    )
    parser.add_argument(
        "--request-settings-log",
        default="",
        help="Defaults to <run-dir>/judge_request_settings.json.",
    )
    parser.add_argument(
        "--source-variant",
        default="",
        help="Judge the latest matching attempt_log.csv variant, e.g. attempt0_main. Defaults to the final row.",
    )
    parser.add_argument(
        "--judgment-filename",
        default="",
        help="Per-case judgment filename. Defaults to task_accuracy_judgment.json, or task_accuracy_<source-variant>_judgment.json.",
    )
    parser.add_argument("--skip-existing", action="store_true", help="Reuse per-case task_accuracy_judgment.json.")
    return parser.parse_args()


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def load_attempt_rows(case_dir: Path) -> list[dict[str, str]]:
    path = case_dir / "attempt_log.csv"
    if not path.exists():
        return []
    with path.open(newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def prompt_id_from_case_id(case_id: str) -> str:
    return case_id.rsplit("_", 1)[-1] if "_" in case_id else case_id


def select_final_row(rows: list[dict[str, str]], case_id: str) -> dict[str, str] | None:
    matching = [row for row in rows if row.get("case_id", "").strip() == case_id.strip()]
    if matching:
        return matching[-1]
    return rows[-1] if rows else None


def select_source_row(rows: list[dict[str, str]], case_id: str, source_variant: str) -> dict[str, str] | None:
    variant = source_variant.strip()
    if not variant:
        return select_final_row(rows, case_id)
    matching = [
        row
        for row in rows
        if row.get("case_id", "").strip() == case_id.strip()
        and row.get("variant", "").strip() == variant
    ]
    if matching:
        return matching[-1]
    variant_matches = [row for row in rows if row.get("variant", "").strip() == variant]
    return variant_matches[-1] if variant_matches else None


def is_run_ok(row: dict[str, str] | None) -> bool:
    if row is None:
        return False
    return row.get("build_status", "").strip() == "build_ok" and row.get("run_status", "").strip() == "run_ok"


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


def trim_middle(text: str, max_chars: int) -> str:
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    head_chars = max_chars // 2
    tail_chars = max_chars - head_chars
    omitted = len(text) - max_chars
    return (
        text[:head_chars]
        + f"\n\n[TRUNCATED: omitted {omitted} characters from the middle]\n\n"
        + text[-tail_chars:]
    )


def read_text_or_empty(path: Path | None, max_chars: int = 0) -> str:
    if path is None or not path.exists():
        return ""
    text = path.read_text(encoding="utf-8", errors="replace")
    return trim_middle(text, max_chars)


def build_judge_user_prompt(*, original_prompt: str, generated_code: str) -> str:
    return f"""ORIGINAL_PROMPT:
{original_prompt}

GENERATED_CODE:
{generated_code}
"""


def build_json_repair_user_prompt(*, malformed_response: str, parse_error: str) -> str:
    return f"""PARSE_ERROR:
{parse_error}

MALFORMED_RESPONSE:
{malformed_response}
"""


def escape_invalid_json_backslashes(text: str) -> str:
    return re.sub(r'\\(?!["\\/bfnrtu])', r"\\\\", text)


def load_json_with_backslash_repair(text: str) -> Any:
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        repaired = escape_invalid_json_backslashes(text)
        if repaired == text:
            raise
        return json.loads(repaired)


def extract_json_object(text: str) -> dict[str, Any]:
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = re.sub(r"^```\s*json\s*", "", stripped, flags=re.IGNORECASE)
        stripped = re.sub(r"\s*```$", "", stripped)
    try:
        payload = load_json_with_backslash_repair(stripped)
    except json.JSONDecodeError:
        start = stripped.find("{")
        end = stripped.rfind("}")
        if start < 0 or end <= start:
            raise
        payload = load_json_with_backslash_repair(stripped[start : end + 1])
    if not isinstance(payload, dict):
        raise ValueError("Judge response JSON must be an object")
    return payload


def parse_binary_success(value: Any) -> int:
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, (int, float)):
        if value in {0, 1}:
            return int(value)
        raise ValueError("final_task_success must be 0 or 1")
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "correct", "success", "successful", "satisfied"}:
        return 1
    if text in {"0", "false", "no", "incorrect", "fail", "failed", "missing", "unsatisfied"}:
        return 0
    raise ValueError("final_task_success must be 0 or 1")


def normalize_judgment(payload: dict[str, Any]) -> dict[str, Any]:
    success = parse_binary_success(payload.get("final_task_success"))
    reason = str(payload.get("final_reason", "")).strip()
    if success:
        reason = SUCCESS_REASON
    elif not reason:
        reason = "The generated code does not satisfy at least one explicit prompt requirement."
    return {
        "final_task_success": success,
        "final_reason": reason,
    }


def call_judge(
    *,
    client: dict[str, str],
    model: str,
    user_prompt: str,
    llm_reproducibility_config: str,
    request_settings_log: Path,
    llm_call_log: Path,
    metadata: dict[str, Any],
) -> dict[str, Any]:
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": JUDGE_SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ],
    }
    payload, resolved_settings = apply_llm_reproducibility_settings_to_payload(
        payload=payload,
        model=model,
        base_url=client["base_url"],
        stage="judge",
        config_path=llm_reproducibility_config or None,
    )
    maybe_write_llm_request_settings_log(
        log_path=request_settings_log,
        resolved_settings=resolved_settings,
        stage="judge",
    )
    response_payload = request_chat_completion(
        client=client,
        payload=payload,
        stage="judge",
        model=model,
        timeout=300,
        llm_call_log=llm_call_log,
        llm_reproducibility_config=llm_reproducibility_config or None,
        metadata=metadata,
    )
    content = (
        response_payload.get("choices", [{}])[0]
        .get("message", {})
        .get("content", "")
        or ""
    )
    try:
        return normalize_judgment(extract_json_object(content))
    except ValueError as exc:
        repair_payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": JSON_REPAIR_SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": build_json_repair_user_prompt(malformed_response=content, parse_error=str(exc)),
                },
            ],
        }
        repair_payload, repair_settings = apply_llm_reproducibility_settings_to_payload(
            payload=repair_payload,
            model=model,
            base_url=client["base_url"],
            stage="judge",
            config_path=llm_reproducibility_config or None,
        )
        maybe_write_llm_request_settings_log(
            log_path=request_settings_log,
            resolved_settings=repair_settings,
            stage="judge",
        )
        repair_response_payload = request_chat_completion(
            client=client,
            payload=repair_payload,
            stage="judge",
            model=model,
            timeout=300,
            llm_call_log=llm_call_log,
            llm_reproducibility_config=llm_reproducibility_config or None,
            metadata={**metadata, "repair_attempt": "malformed_json"},
        )
        repair_content = (
            repair_response_payload.get("choices", [{}])[0]
            .get("message", {})
            .get("content", "")
            or ""
        )
        judgment = normalize_judgment(extract_json_object(repair_content))
        judgment["json_repair_applied"] = True
        judgment["json_repair_error"] = str(exc)
        return judgment


def case_dirs_for_run(run_dir: Path, case_ids: str, prompt_ids: str, limit: int) -> list[Path]:
    cases_root = run_dir / "cases"
    if not cases_root.exists():
        raise FileNotFoundError(f"Run cases directory not found: {cases_root}")
    case_dirs = sorted(path for path in cases_root.iterdir() if path.is_dir())
    wanted_cases = {item.strip() for item in case_ids.split(",") if item.strip()}
    wanted_prompts = {item.strip() for item in prompt_ids.split(",") if item.strip()}
    if wanted_cases:
        case_dirs = [path for path in case_dirs if path.name in wanted_cases]
    if wanted_prompts:
        case_dirs = [path for path in case_dirs if prompt_id_from_case_id(path.name) in wanted_prompts]
    if limit > 0:
        case_dirs = case_dirs[:limit]
    return case_dirs


def source_suffix(source_variant: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", source_variant.strip()).strip("._-")
    return f"_{cleaned}" if cleaned else ""


def default_judgment_filename(source_variant: str) -> str:
    suffix = source_suffix(source_variant)
    return f"task_accuracy{suffix}_judgment.json" if suffix else "task_accuracy_judgment.json"


def build_error_record(
    case_dir: Path,
    row: dict[str, str] | None,
    error: str,
    *,
    judge_status: str = "not_judged",
) -> dict[str, Any]:
    case_id = case_dir.name
    return {
        "judged_at_utc": utc_now(),
        "case_id": case_id,
        "prompt_id": prompt_id_from_case_id(case_id),
        "judge_model": "",
        "judge_status": judge_status,
        "error": error,
        "build_status": row.get("build_status", "") if row else "",
        "run_status": row.get("run_status", "") if row else "",
        "cc_path": row.get("cc_path", "") if row else "",
        "final_task_success": 0,
        "final_reason": error,
    }


def csv_value(value: Any) -> str:
    return "" if value is None else str(value)


def flatten_record(record: dict[str, Any]) -> dict[str, str]:
    return {
        "judged_at_utc": csv_value(record.get("judged_at_utc", "")),
        "case_id": csv_value(record.get("case_id", "")),
        "prompt_id": csv_value(record.get("prompt_id", "")),
        "judge_model": csv_value(record.get("judge_model", "")),
        "judge_status": csv_value(record.get("judge_status", "")),
        "error": csv_value(record.get("error", "")),
        "build_status": csv_value(record.get("build_status", "")),
        "run_status": csv_value(record.get("run_status", "")),
        "cc_path": csv_value(record.get("cc_path", "")),
        "final_task_success": csv_value(record.get("final_task_success", "")),
        "final_reason": csv_value(record.get("final_reason", "")),
    }


def write_outputs(*, records: list[dict[str, Any]], jsonl_path: Path, csv_path: Path, summary_path: Path) -> None:
    jsonl_path.parent.mkdir(parents=True, exist_ok=True)
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    with jsonl_path.open("w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
    with csv_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(flatten_record(record) for record in records)

    total = len(records)
    run_ok_records = [record for record in records if record.get("run_status") == "run_ok"]
    judged_records = [record for record in records if record.get("judge_status") == "judged"]
    task_success = sum(int(record.get("final_task_success", 0)) for record in records)
    summary = {
        "total_cases": total,
        "run_ok_cases": len(run_ok_records),
        "judged_cases": len(judged_records),
        "task_success_cases": task_success,
        "task_success_rate_all_cases": task_success / total if total else 0.0,
        "task_success_rate_run_ok_cases": task_success / len(run_ok_records) if run_ok_records else 0.0,
        "written_at_utc": utc_now(),
    }
    summary_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def judge_case(
    *,
    case_dir: Path,
    client: dict[str, str],
    judge_model: str,
    llm_reproducibility_config: str,
    request_settings_log: Path,
    llm_call_log: Path,
    max_code_chars: int,
    skip_existing: bool,
    source_variant: str,
    judgment_filename: str,
) -> dict[str, Any]:
    case_id = case_dir.name
    existing_path = case_dir / judgment_filename
    if skip_existing and existing_path.exists():
        return json.loads(existing_path.read_text(encoding="utf-8"))

    rows = load_attempt_rows(case_dir)
    final_row = select_source_row(rows, case_id, source_variant)
    source_label = source_variant.strip() or "final"
    if not is_run_ok(final_row):
        record = build_error_record(case_dir, final_row, f"{source_label} build/run status is not build_ok/run_ok")
        record["judge_model"] = judge_model
        existing_path.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return record

    prompt_path = case_dir / "prompt.txt"
    cc_path = resolve_case_artifact_path(case_dir, final_row.get("cc_path", "") if final_row else "")
    if not prompt_path.exists():
        record = build_error_record(case_dir, final_row, "prompt.txt missing")
        record["judge_model"] = judge_model
        existing_path.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return record
    if cc_path is None or not cc_path.exists():
        record = build_error_record(case_dir, final_row, "final generated source file missing")
        record["judge_model"] = judge_model
        existing_path.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return record

    original_prompt = read_text_or_empty(prompt_path)
    generated_code = read_text_or_empty(cc_path, max_code_chars)
    user_prompt = build_judge_user_prompt(
        original_prompt=original_prompt,
        generated_code=generated_code,
    )
    metadata = {
        "case_id": case_id,
        "prompt_id": prompt_id_from_case_id(case_id),
    }
    if source_variant.strip():
        metadata["source_variant"] = source_variant.strip()
    try:
        judgment = call_judge(
            client=client,
            model=judge_model,
            user_prompt=user_prompt,
            llm_reproducibility_config=llm_reproducibility_config,
            request_settings_log=request_settings_log,
            llm_call_log=llm_call_log,
            metadata=metadata,
        )
        record = {
            "judged_at_utc": utc_now(),
            "case_id": case_id,
            "prompt_id": prompt_id_from_case_id(case_id),
            "judge_model": judge_model,
            "judge_status": "judged",
            "error": "",
            "build_status": final_row.get("build_status", ""),
            "run_status": final_row.get("run_status", ""),
            "cc_path": str(cc_path),
            **judgment,
        }
    except Exception as exc:
        record = build_error_record(
            case_dir,
            final_row,
            f"judge_error: {exc}",
            judge_status="judge_error",
        )
        record["judge_model"] = judge_model
        record["cc_path"] = str(cc_path)
    existing_path.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return record


def main() -> None:
    args = parse_args()
    run_dir = Path(args.run_dir).expanduser().resolve()
    llm_reproducibility_config = args.llm_reproducibility_config
    export_llm_reproducibility_config_env(llm_reproducibility_config)
    output_suffix = source_suffix(args.source_variant)
    jsonl_path = Path(args.output_jsonl).expanduser().resolve() if args.output_jsonl else run_dir / f"task_accuracy{output_suffix}.jsonl"
    csv_path = Path(args.output_csv).expanduser().resolve() if args.output_csv else run_dir / f"task_accuracy{output_suffix}.csv"
    summary_path = Path(args.summary_json).expanduser().resolve() if args.summary_json else run_dir / f"task_accuracy{output_suffix}_summary.json"
    llm_call_log = (
        Path(args.judge_llm_call_log).expanduser().resolve()
        if args.judge_llm_call_log
        else run_dir / f"judge_llm_calls{output_suffix}.jsonl"
    )
    request_settings_log = (
        Path(args.request_settings_log).expanduser().resolve()
        if args.request_settings_log
        else run_dir / f"judge_request_settings{output_suffix}.json"
    )
    judgment_filename = args.judgment_filename or default_judgment_filename(args.source_variant)
    export_llm_call_log_env(llm_call_log)

    client = create_openrouter_client(stage="judge")
    records = []
    for case_dir in case_dirs_for_run(run_dir, args.case_ids, args.prompt_ids, args.limit):
        record = judge_case(
            case_dir=case_dir,
            client=client,
            judge_model=args.judge_model,
            llm_reproducibility_config=llm_reproducibility_config,
            request_settings_log=request_settings_log,
            llm_call_log=llm_call_log,
            max_code_chars=args.max_code_chars,
            skip_existing=args.skip_existing,
            source_variant=args.source_variant,
            judgment_filename=judgment_filename,
        )
        records.append(record)
        print(
            f"{record['case_id']}: {record['judge_status']} "
            f"task_success={record['final_task_success']}"
        )
    write_outputs(records=records, jsonl_path=jsonl_path, csv_path=csv_path, summary_path=summary_path)
    print(f"Wrote task accuracy results to {jsonl_path}")
    print(f"Wrote task accuracy summary to {summary_path}")


if __name__ == "__main__":
    main()
