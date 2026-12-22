from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path
from typing import Any
from urllib import error as urllib_error
from urllib import request as urllib_request

from llm_request_settings import (
    apply_llm_reproducibility_settings_to_payload,
    default_transport_retries,
    export_llm_call_log_env,
    export_llm_reproducibility_config_env,
    maybe_write_llm_request_settings_log,
    request_chat_completion,
)
from run_attempt0_coder import (
    format_generation_failure,
    is_project_bundle_extension,
    load_context_package,
    load_ir,
    load_targeted_evidence_pack,
    project_bundle_rules,
    parse_evidence_sections,
    save_code,
    select_evidence_pack_sections,
)
from src.ejc_core import create_openrouter_client


def build_repair_system_prompt(
    *,
    framework_name: str,
    language: str,
    source_extension: str,
    framework_contract: str = "",
) -> str:
    bundle_rules = project_bundle_rules(source_extension)
    contract_block = framework_contract.strip()
    bundle_contract_block = contract_block if bundle_rules else ""
    source_file_contract_block = "" if bundle_rules else contract_block
    output_kind = "plain-text project bundle" if bundle_rules else f"{language} source file"
    return f"""You are the Repair Coder LLM.

Rewrite the full {output_kind} so it fixes the supplied build/runtime failures for the {framework_name} task.

Rules:
- Output code only. Do not use markdown fences.
- Produce one complete compilable/runnable {output_kind}.
- Preserve the mandatory requirements from the raw prompt.
- Use the task IR and targeted context pack as the main grounding.
- Fix all listed build/runtime issues in one rewrite when possible.
- Prefer exact retrieved framework symbols and setup patterns over memory-based alternatives.
- Do not remove required topology, protocol, application, timing, or output behavior just to make the code compile.
- If an optional detail caused the failure and no supported pattern is shown by the context, simplify or omit only that optional detail.
- Prefer the simplest valid fix over adding new custom helpers, wrappers, or instrumentation.
- If both build and run feedback are present, address both.
- Return exactly one output whose normal extension is {source_extension}.
{bundle_rules.rstrip()}
{bundle_contract_block}
{source_file_contract_block}
"""


VALID_REPAIR_INPUT_NAMES = {
    "ir",
    "parsed_error_json",
    "stage2_repair_package",
    "previous_failed_code",
    "feedback_excerpt",
}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Generate a repaired source file from a logged failed sample and its build/run feedback."
    )
    parser.add_argument("--output-dir", required=True, help="Case directory containing attempt_log.csv and logs/.")
    parser.add_argument("--case-id", required=True, help="Case identifier, for example cmp_267.")
    parser.add_argument("--variant", required=True, help="Source variant to repair.")
    parser.add_argument(
        "--sample-label",
        default="latest",
        help="Specific sample label to repair, or 'latest' to use the newest logged sample for the variant.",
    )
    parser.add_argument("--context-input", default="", help="Optional override for the context JSON path.")
    parser.add_argument(
        "--repair-context-input",
        default="",
        help="Optional Attempt-1 repair context JSON path produced by build_attempt1_context.py.",
    )
    parser.add_argument("--ir-input", default="", help="Optional override for the task IR JSON path.")
    parser.add_argument("--code-input", default="", help="Optional override for the generated source path.")
    parser.add_argument("--build-log", default="", help="Optional override for the build log path.")
    parser.add_argument("--run-log", default="", help="Optional override for the run log path.")
    parser.add_argument(
        "--model",
        required=True,
        help="LLM model used for Attempt-1 repair generation.",
    )
    parser.add_argument("--output", default="", help="Optional repaired source output path.")
    parser.add_argument(
        "--max-attempts",
        type=int,
        default=None,
        help="Retry count for request failures.",
    )
    parser.add_argument(
        "--evidence-sections",
        default="required_facets,selected_records,dependency_evidence,symbols",
        help="Comma-separated context-pack sections to expose to the repair coder.",
    )
    parser.add_argument(
        "--exclude-inputs",
        default="",
        help=(
            "Comma-separated repair-stage prompt inputs to omit for ablation. "
            "Choices: ir,parsed_error_json,stage2_repair_package,"
            "previous_failed_code,feedback_excerpt"
        ),
    )
    parser.add_argument("--dump-prompt", default="", help="Optional path to save the exact repair prompt.")
    parser.add_argument("--dump-raw-output", default="", help="Optional path to save the raw repair model output.")
    parser.add_argument("--framework-name", default="ns-3", help="Framework name used in the repair prompt.")
    parser.add_argument("--language", default="C++", help="Source language used in the repair prompt.")
    parser.add_argument("--source-extension", default=".cc", help="Target source extension used in the repair prompt.")
    parser.add_argument("--framework-contract", default="", help="Optional selected framework generation contract.")
    parser.add_argument(
        "--llm-reproducibility-config",
        default="",
        help="Optional JSON file that overrides the default LLM reproducibility settings.",
    )
    parser.add_argument(
        "--llm-request-settings-log",
        default="",
        help="Optional path to save the resolved LLM request settings used for this repair call.",
    )
    parser.add_argument(
        "--llm-call-log",
        default="",
        help="Optional append-only JSONL path for LLM call timing/token/cost metadata.",
    )
    parser.add_argument(
        "--output-variant",
        default="",
        help="Optional output variant label stored as LLM call metadata.",
    )
    return parser.parse_args()


def load_attempt_rows(log_path: Path) -> list[dict[str, str]]:
    if not log_path.exists():
        raise FileNotFoundError(f"Attempt log does not exist: {log_path}")
    with log_path.open(newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def select_attempt_row(
    rows: list[dict[str, str]],
    case_id: str,
    variant: str,
    sample_label: str,
) -> dict[str, str]:
    matching = [
        row
        for row in rows
        if row.get("case_id", "").strip() == case_id.strip()
        and row.get("variant", "").strip() == variant.strip()
    ]
    if not matching:
        raise ValueError(f"No attempt-log rows found for case_id={case_id!r}, variant={variant!r}")
    if sample_label.strip().lower() == "latest":
        return matching[-1]
    for row in reversed(matching):
        if row.get("sample_label", "").strip() == sample_label.strip():
            return row
    raise ValueError(
        f"No attempt-log row found for case_id={case_id!r}, variant={variant!r}, sample_label={sample_label!r}"
    )


def parse_notes_map(notes: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for part in str(notes).split("|"):
        cleaned = part.strip()
        if "=" not in cleaned:
            continue
        key, value = cleaned.split("=", 1)
        values[key.strip()] = value.strip()
    return values


def read_optional_text(path_value: str) -> str:
    cleaned = str(path_value).strip()
    if not cleaned:
        return ""
    path = Path(cleaned)
    if not path.exists():
        return ""
    return path.read_text(encoding="utf-8", errors="replace")


def parse_excluded_inputs(value: str) -> set[str]:
    items = {
        part.strip()
        for part in str(value).split(",")
        if part.strip()
    }
    unknown = sorted(items - VALID_REPAIR_INPUT_NAMES)
    if unknown:
        raise ValueError(
            "Unknown --exclude-inputs entries: "
            + ", ".join(unknown)
            + ". Valid choices are: "
            + ", ".join(sorted(VALID_REPAIR_INPUT_NAMES))
        )
    return items


def tail_text(text: str, max_lines: int = 200, max_chars: int = 12000) -> str:
    stripped = str(text).strip()
    if not stripped:
        return ""
    lines = stripped.splitlines()
    if len(lines) > max_lines:
        lines = lines[-max_lines:]
    joined = "\n".join(lines)
    if len(joined) > max_chars:
        joined = joined[-max_chars:]
    return joined.strip()


def resolve_source_paths(args: argparse.Namespace, row: dict[str, str]) -> dict[str, Path | None]:
    notes_map = parse_notes_map(row.get("notes", ""))
    code_path = Path(args.code_input or row.get("cc_path", "")).expanduser() if (args.code_input or row.get("cc_path", "")) else None
    context_path = Path(args.context_input or row.get("context_path", "")).expanduser() if (args.context_input or row.get("context_path", "")) else None
    ir_path_value = args.ir_input or row.get("ir_path", "")
    ir_path = Path(ir_path_value).expanduser() if ir_path_value else None
    build_log_path = Path(args.build_log or notes_map.get("build_log", "")).expanduser() if (args.build_log or notes_map.get("build_log", "")) else None
    run_log_path = Path(args.run_log or notes_map.get("run_log", "")).expanduser() if (args.run_log or notes_map.get("run_log", "")) else None

    if code_path is None or not code_path.exists():
        raise FileNotFoundError(f"Source file not found for repair: {code_path}")
    if context_path is None or not context_path.exists():
        raise FileNotFoundError(f"Context JSON not found for repair: {context_path}")
    if ir_path is not None and not ir_path.exists():
        ir_path = None
    if build_log_path is not None and not build_log_path.exists():
        build_log_path = None
    if run_log_path is not None and not run_log_path.exists():
        run_log_path = None

    return {
        "code_path": code_path.resolve(),
        "context_path": context_path.resolve(),
        "ir_path": ir_path.resolve() if ir_path is not None else None,
        "build_log_path": build_log_path.resolve() if build_log_path is not None else None,
        "run_log_path": run_log_path.resolve() if run_log_path is not None else None,
    }


def build_feedback_block(row: dict[str, str], build_output: str, run_output: str) -> str:
    sections: list[str] = []
    first_error = row.get("first_error", "").strip()
    if first_error:
        sections.extend(["Primary failure line:", first_error, ""])
    if build_output:
        sections.extend(["Build feedback:", build_output, ""])
    if run_output:
        sections.extend(["Run feedback:", run_output, ""])
    if not sections:
        sections.extend(["Feedback:", "No build/run logs were available. Use the first failure context conservatively.", ""])
    return "\n".join(sections).strip()


def format_parsed_error_prompt_block(parsed_error_json: dict[str, Any]) -> str:
    payload = {
        "source_variant": parsed_error_json.get("source_variant", ""),
        "source_sample_label": parsed_error_json.get("source_sample_label", ""),
        "first_error": parsed_error_json.get("first_error", ""),
        "raw_errors": parsed_error_json.get("raw_errors", parsed_error_json.get("errors", [])),
        "effective_error_view": parsed_error_json.get("effective_error_view", {}),
    }
    return json.dumps(payload, indent=2, ensure_ascii=True)


def build_repair_user_prompt(
    *,
    prompt_text: str,
    ir_payload: dict[str, Any] | None,
    parsed_error_json: dict[str, Any] | None,
    repair_package: dict[str, Any] | None,
    context_package: dict[str, Any] | None,
    framework_name: str,
    language: str,
    source_extension: str,
    framework_contract: str,
    evidence_sections: tuple[str, ...],
    prior_code: str,
    feedback_block: str,
    row: dict[str, str],
    excluded_inputs: set[str],
) -> str:
    prompt_sections = [
        "Generate repaired code from this context and feedback.",
        "",
        "Raw prompt:",
        prompt_text,
    ]

    if ir_payload and "ir" not in excluded_inputs:
        prompt_sections.extend(
            [
                "",
                "Task IR:",
                json.dumps(ir_payload, indent=2, ensure_ascii=True),
            ]
        )

    if parsed_error_json and "parsed_error_json" not in excluded_inputs:
        prompt_sections.extend(
            [
                "",
                "Parsed error JSON:",
                format_parsed_error_prompt_block(parsed_error_json),
            ]
        )

    if repair_package and "stage2_repair_package" not in excluded_inputs:
        prompt_sections.extend(
            [
                "",
                "Stage-2 repair package:",
                json.dumps(repair_package, indent=2, ensure_ascii=True),
            ]
        )
    elif context_package is not None and "stage2_repair_package" not in excluded_inputs:
        evidence_pack = load_targeted_evidence_pack(context_package)
        filtered_evidence_pack = select_evidence_pack_sections(evidence_pack, evidence_sections)
        if filtered_evidence_pack:
            prompt_sections.extend(
                [
                    "",
                    "Targeted context pack:",
                    json.dumps(filtered_evidence_pack, indent=2, ensure_ascii=True),
                ]
            )

    failed_sample_metadata = {
        "case_id": row.get("case_id", ""),
        "variant": row.get("variant", ""),
        "sample_label": row.get("sample_label", ""),
        "build_status": row.get("build_status", ""),
        "run_status": row.get("run_status", ""),
        "first_error": "" if "feedback_excerpt" in excluded_inputs else row.get("first_error", ""),
        }

    output_instruction = (
        "- Output only the corrected project bundle."
        if is_project_bundle_extension(source_extension)
        else f"- Output only the corrected {language} source file."
    )
    prompt_sections.extend(
        [
            "",
            "Failed sample metadata:",
            json.dumps(failed_sample_metadata, indent=2, ensure_ascii=True),
            "",
            "Important:",
            "- Preserve the requested node count, protocol family, application family, duration, and required outputs.",
            "- Fix the actual reported failure lines first.",
            "- Use exact_match_lines and api_evidence first when resolving signatures, return types, and ownership.",
            "- Prefer supported framework setup patterns over invented shorthand.",
            output_instruction,
        ]
    )
    effective_framework_contract = framework_contract.strip()
    if context_package is not None:
        effective_framework_contract = (
            effective_framework_contract
            or str(context_package.get("framework_contract", "")).strip()
        )
    if effective_framework_contract and is_project_bundle_extension(source_extension):
        prompt_sections.extend(["", effective_framework_contract])
    if feedback_block and "feedback_excerpt" not in excluded_inputs:
        prompt_sections.extend(["", feedback_block])
    if "previous_failed_code" not in excluded_inputs:
        prompt_sections.extend(["", "Previous code:", prior_code])
    return "\n".join(prompt_sections)


def load_repair_context_package(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    required = {"prompt", "parsed_error_json", "attempt1_context"}
    missing = sorted(required - set(payload))
    if missing:
        raise ValueError(f"Repair context package is missing required keys: {missing}")
    return payload


def call_attempt1_repair(
    client: dict[str, str],
    *,
    model: str,
    user_prompt: str,
    framework_name: str,
    language: str,
    source_extension: str,
    framework_contract: str = "",
    llm_reproducibility_config: str | None = None,
    llm_request_settings_log: str | Path | None = None,
    llm_call_log: str | Path | None = None,
    llm_call_metadata: dict[str, Any] | None = None,
) -> str:
    payload = {
        "model": model,
        "messages": [
            {
                "role": "system",
                "content": build_repair_system_prompt(
                    framework_name=framework_name,
                    language=language,
                    source_extension=source_extension,
                    framework_contract=framework_contract,
                ),
            },
            {"role": "user", "content": user_prompt},
        ],
    }
    payload, resolved_settings = apply_llm_reproducibility_settings_to_payload(
        payload=payload,
        model=model,
        base_url=client["base_url"],
        stage="repair",
        config_path=llm_reproducibility_config,
    )
    maybe_write_llm_request_settings_log(
        log_path=llm_request_settings_log,
        resolved_settings=resolved_settings,
        stage="repair",
    )
    response_payload = request_chat_completion(
        client=client,
        payload=payload,
        stage="repair",
        model=model,
        timeout=300,
        llm_call_log=llm_call_log,
        llm_reproducibility_config=llm_reproducibility_config,
        metadata=llm_call_metadata,
    )

    return (
        response_payload.get("choices", [{}])[0]
        .get("message", {})
        .get("content", "")
        or ""
    )


def make_attempt1_code(
    client: dict[str, str],
    *,
    model: str,
    user_prompt: str,
    framework_name: str,
    language: str,
    source_extension: str,
    framework_contract: str = "",
    max_attempts: int,
    llm_reproducibility_config: str | None = None,
    llm_request_settings_log: str | Path | None = None,
    llm_call_log: str | Path | None = None,
    llm_call_metadata: dict[str, Any] | None = None,
) -> tuple[str, str]:
    last_error: str | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            raw_output = call_attempt1_repair(
                client,
                model=model,
                user_prompt=user_prompt,
                framework_name=framework_name,
                language=language,
                source_extension=source_extension,
                framework_contract=framework_contract,
                llm_reproducibility_config=llm_reproducibility_config,
                llm_request_settings_log=llm_request_settings_log,
                llm_call_log=llm_call_log,
                llm_call_metadata=llm_call_metadata,
            )
            return raw_output, raw_output
        except RuntimeError as exc:
            last_error = str(exc)
            if attempt == max_attempts:
                raise RuntimeError(format_generation_failure(last_error, None)) from exc
    raise RuntimeError("Unreachable repair path")


def resolve_output_path(output_dir: Path, variant: str, sample_label: str, output: str, source_extension: str) -> Path:
    cleaned = str(output).strip()
    if cleaned:
        return Path(cleaned).expanduser().resolve()
    filename = f"{variant}_{sample_label}_attempt1{source_extension}"
    return (output_dir / filename).resolve()


def main() -> None:
    args = parse_args()
    llm_reproducibility_config = args.llm_reproducibility_config
    export_llm_reproducibility_config_env(llm_reproducibility_config)
    export_llm_call_log_env(args.llm_call_log)
    max_attempts = args.max_attempts or default_transport_retries(llm_reproducibility_config or None, stage="repair")
    if max_attempts < 1:
        raise ValueError("--max-attempts must be at least 1")

    output_dir = Path(args.output_dir).expanduser().resolve()
    log_path = output_dir / "attempt_log.csv"
    rows = load_attempt_rows(log_path)
    row = select_attempt_row(rows, args.case_id, args.variant, args.sample_label)
    source_paths = resolve_source_paths(args, row)
    evidence_sections = parse_evidence_sections(args.evidence_sections)
    excluded_inputs = parse_excluded_inputs(args.exclude_inputs)

    repair_context_package: dict[str, Any] | None = None
    prompt_text = ""
    ir_payload: dict[str, Any] | None = None
    parsed_error_json: dict[str, Any] | None = None
    repair_package: dict[str, Any] | None = None
    context_package: dict[str, Any] | None = None

    if args.repair_context_input.strip():
        repair_context_package = load_repair_context_package(Path(args.repair_context_input).expanduser().resolve())
        prompt_text = str(repair_context_package["prompt"])
        ir_payload = repair_context_package.get("ir")
        parsed_error_json = dict(repair_context_package["parsed_error_json"])
        repair_package = dict(repair_context_package["attempt1_context"].get("stage2_repair_package", {}))
    else:
        context_package = load_context_package(source_paths["context_path"])
        context_package["framework_name"] = args.framework_name
        context_package["language"] = args.language
        context_package["source_extension"] = args.source_extension
        context_package["framework_contract"] = args.framework_contract
        ir_path = source_paths["ir_path"]
        if ir_path is not None:
            context_package["ir"] = load_ir(ir_path)
        prompt_text = str(context_package["prompt"])
        ir_payload = context_package.get("ir")

    prior_code = source_paths["code_path"].read_text(encoding="utf-8", errors="replace")
    build_output = tail_text(read_optional_text(str(source_paths["build_log_path"] or "")))
    run_output = tail_text(read_optional_text(str(source_paths["run_log_path"] or "")))
    feedback_block = build_feedback_block(row, build_output, run_output)
    user_prompt = build_repair_user_prompt(
        prompt_text=prompt_text,
        ir_payload=ir_payload,
        parsed_error_json=parsed_error_json,
        repair_package=repair_package,
        context_package=context_package,
        framework_name=args.framework_name,
        language=args.language,
        source_extension=args.source_extension,
        framework_contract=args.framework_contract,
        evidence_sections=evidence_sections,
        prior_code=prior_code,
        feedback_block=feedback_block,
        row=row,
        excluded_inputs=excluded_inputs,
    )

    if args.dump_prompt:
        save_code(user_prompt, args.dump_prompt)

    client = create_openrouter_client(stage="repair")
    raw_output_path = Path(args.dump_raw_output).expanduser().resolve() if args.dump_raw_output else None
    output_path = resolve_output_path(
        output_dir=output_dir,
        variant=args.variant,
        sample_label=row.get("sample_label", "").strip() or "sample",
        output=args.output,
        source_extension=args.source_extension,
    )
    try:
        repaired_code, raw_output = make_attempt1_code(
            client,
            model=args.model,
            user_prompt=user_prompt,
            framework_name=args.framework_name,
            language=args.language,
            source_extension=args.source_extension,
            framework_contract=args.framework_contract,
            max_attempts=max_attempts,
            llm_reproducibility_config=llm_reproducibility_config or None,
            llm_request_settings_log=args.llm_request_settings_log or None,
            llm_call_log=args.llm_call_log or None,
            llm_call_metadata={
                "case_id": args.case_id,
                "variant": args.output_variant or output_path.stem,
                "source_variant": args.variant,
                "sample_label": args.sample_label,
                "artifact": str(output_path),
            },
        )
    except Exception as exc:
        if raw_output_path is not None:
            message = str(exc)
            marker = "\n\nLast raw output:\n"
            raw_failure_output = message.split(marker, 1)[1] if marker in message else message
            save_code(raw_failure_output, raw_output_path)
        raise

    if raw_output_path is not None:
        save_code(raw_output, raw_output_path)

    save_code(repaired_code, output_path, strip_code_fences=True)
    print(f"Saved repaired code to {output_path}")


if __name__ == "__main__":
    main()
