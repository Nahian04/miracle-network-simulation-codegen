from __future__ import annotations

import argparse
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
from run_attempt0_coder import load_context_package, load_ir, save_code
from src.ejc_core import create_openrouter_client


POSTPROCESS_SYSTEM_PROMPT = """You are the Attempt-1 Error Post-Processor.

You receive deterministic raw parsed errors from build/run logs.

Your job:
- preserve every raw error_id exactly once
- group related child errors under probable root causes
- prioritize fixes
- produce framework-specific repair query terms and repair focus that help code repair retrieval

Rules:
- Output JSON only.
- Never drop an error_id.
- Never invent extra error_ids.
- Keep the same order unless a stronger priority ordering is obvious.
- Use framework-specific query terms when the raw errors make them clear.
- If multiple errors are caused by one root issue, group them, but still keep one error item per error_id.
- Prefer exact APIs, classes, functions, types, and subsystem phrases over generic words.
- Keep query_terms compact and concrete; prefer the smallest exact terms that still identify the failing API or type.
- When the raw error suggests a return type, signature, or ownership mismatch, include those exact type or method names in query_terms.
- Do not use boilerplate query terms such as repair, error, compiler, framework, code, function, or cross-error unless they are part of an exact symbol.
- Do not restate generic split tokens when a more exact symbol or API name is available.
"""


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Post-process deterministic parsed errors with an LLM while preserving all raw error IDs."
    )
    parser.add_argument("--parsed-errors-input", required=True, help="Deterministic parsed-errors JSON path.")
    parser.add_argument("--context-input", default="", help="Optional Attempt-0 common_context.json path.")
    parser.add_argument("--ir-input", default="", help="Optional common_ir.json path.")
    parser.add_argument("--model", required=True, help="LLM model for parsed-error refinement.")
    parser.add_argument("--max-attempts", type=int, default=None, help="Retry count for request failures.")
    parser.add_argument("--output", required=True, help="Post-processed parsed-errors JSON output path.")
    parser.add_argument("--dump-prompt", default="", help="Optional path to save the exact post-processing prompt.")
    parser.add_argument("--dump-raw-output", default="", help="Optional path to save the raw model output.")
    parser.add_argument(
        "--llm-reproducibility-config",
        default="",
        help="Optional JSON file that overrides the default LLM reproducibility settings.",
    )
    parser.add_argument(
        "--llm-request-settings-log",
        default="",
        help="Optional path to save the resolved LLM request settings used for this parsed-error refinement call.",
    )
    parser.add_argument(
        "--llm-call-log",
        default="",
        help="Optional append-only JSONL path for LLM call timing/token/cost metadata.",
    )
    parser.add_argument("--case-id", default="", help="Optional case id stored as LLM call metadata.")
    parser.add_argument("--variant", default="", help="Optional variant label stored as LLM call metadata.")
    parser.add_argument("--sample-label", default="", help="Optional sample label stored as LLM call metadata.")
    return parser.parse_args()


def dedupe_preserve(values: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for value in values:
        cleaned = str(value).strip()
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        out.append(cleaned)
    return out


def load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def build_prompt(
    *,
    parsed_payload: dict[str, Any],
    context_package: dict[str, Any] | None,
    ir_payload: dict[str, Any] | None,
) -> str:
    prompt_sections = [
        "Return refined repair-oriented JSON for Attempt-1.",
        "",
        "Required output schema:",
        json.dumps(
            {
                "root_cause_groups": [
                    {
                        "root_cause_id": "root_1",
                        "label": "short root-cause label",
                        "priority": 1,
                        "member_error_ids": ["error_1"],
                        "repair_strategy": "concise strategy",
                        "query_terms": ["framework-specific", "repair", "terms"],
                    }
                ],
                "error_items": [
                    {
                        "error_id": "error_1",
                        "root_cause_id": "root_1",
                        "priority": 1,
                        "repair_focus": ["specific focus"],
                        "query_terms": ["framework-specific", "terms"],
                        "framework_hints": ["framework-specific hint"],
                    }
                ],
                "global_query_terms": ["ExactClassName", "ExactMethodName", "specific subsystem phrase"],
            },
            indent=2,
            ensure_ascii=True,
        ),
        "",
        "Constraints:",
        "- Every raw error_id must appear exactly once in error_items.",
        "- root_cause_groups may group errors, but member_error_ids must reference only existing raw error_ids.",
        "- query_terms should be specific enough to help retrieval and repair.",
        "",
        "Deterministic parsed errors:",
        json.dumps(
            {
                "source_variant": parsed_payload.get("source_variant", ""),
                "source_sample_label": parsed_payload.get("source_sample_label", ""),
                "first_error": parsed_payload.get("first_error", ""),
                "raw_errors": parsed_payload.get("raw_errors", parsed_payload.get("errors", [])),
                "feedback_excerpt": parsed_payload.get("feedback_excerpt", ""),
            },
            indent=2,
            ensure_ascii=True,
        ),
    ]
    if ir_payload is not None:
        prompt_sections.extend(
            [
                "",
                "Task IR:",
                json.dumps(ir_payload, indent=2, ensure_ascii=True),
            ]
        )
    return "\n".join(prompt_sections)


def call_model(
    client: dict[str, str],
    *,
    model: str,
    user_prompt: str,
    llm_reproducibility_config: str | None = None,
    llm_request_settings_log: str | Path | None = None,
    llm_call_log: str | Path | None = None,
    llm_call_metadata: dict[str, Any] | None = None,
) -> str:
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": POSTPROCESS_SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ],
    }
    payload, resolved_settings = apply_llm_reproducibility_settings_to_payload(
        payload=payload,
        model=model,
        base_url=client["base_url"],
        stage="parsed_error_postprocess",
        config_path=llm_reproducibility_config,
    )
    maybe_write_llm_request_settings_log(
        log_path=llm_request_settings_log,
        resolved_settings=resolved_settings,
        stage="parsed_error_postprocess",
    )
    response_payload = request_chat_completion(
        client=client,
        payload=payload,
        stage="parsed_error_postprocess",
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


def parse_json_response(raw_output: str) -> dict[str, Any]:
    cleaned = raw_output.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        parts = cleaned.split("\n", 1)
        cleaned = parts[1] if len(parts) == 2 else cleaned
        if cleaned.endswith("```"):
            cleaned = cleaned[:-3]
        cleaned = cleaned.strip()
    return json.loads(cleaned)


def build_fallback_view(parsed_payload: dict[str, Any]) -> dict[str, Any]:
    raw_errors = list(parsed_payload.get("raw_errors", parsed_payload.get("errors", [])))
    root_cause_groups: list[dict[str, Any]] = []
    error_items: list[dict[str, Any]] = []
    global_terms: list[str] = []
    for index, error in enumerate(raw_errors, start=1):
        error_id = str(error.get("error_id", error.get("error_key", f"error_{index}"))).strip() or f"error_{index}"
        root_id = f"root_{index}"
        query_terms = dedupe_preserve(
            [str(item).strip() for item in error.get("evidence_keywords", []) if str(item).strip()]
            + [str(error.get("symbol", "")).strip()]
        )[:10]
        repair_focus = dedupe_preserve([str(item).strip() for item in error.get("repair_focus", []) if str(item).strip()])[:4]
        hint = str(error.get("repair_hint", "")).strip()
        root_cause_groups.append(
            {
                "root_cause_id": root_id,
                "label": str(error.get("error_type", "generic_failure")).replace("_", " "),
                "priority": index,
                "member_error_ids": [error_id],
                "repair_strategy": hint,
                "query_terms": query_terms,
            }
        )
        error_items.append(
            {
                "error_id": error_id,
                "root_cause_id": root_id,
                "priority": index,
                "repair_focus": repair_focus,
                "query_terms": query_terms,
                "framework_hints": [hint] if hint else [],
            }
        )
        global_terms.extend(query_terms)
    return {
        "root_cause_groups": root_cause_groups,
        "error_items": error_items,
        "global_query_terms": dedupe_preserve(global_terms)[:20],
    }


def merge_refined_view(parsed_payload: dict[str, Any], refined_view: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    raw_errors = list(parsed_payload.get("raw_errors", parsed_payload.get("errors", [])))
    raw_map = {}
    raw_ids: list[str] = []
    for index, error in enumerate(raw_errors, start=1):
        error_id = str(error.get("error_id", error.get("error_key", f"error_{index}"))).strip() or f"error_{index}"
        copied = dict(error)
        copied["error_id"] = error_id
        copied["error_key"] = error_id
        raw_map[error_id] = copied
        raw_ids.append(error_id)

    fallback = build_fallback_view(parsed_payload)
    fallback_items = {item["error_id"]: item for item in fallback["error_items"]}
    fallback_groups = {item["root_cause_id"]: item for item in fallback["root_cause_groups"]}

    llm_items = refined_view.get("error_items", [])
    llm_groups = refined_view.get("root_cause_groups", [])
    llm_item_map = {}
    seen_ids: set[str] = set()
    for item in llm_items:
        error_id = str(item.get("error_id", "")).strip()
        if not error_id or error_id in seen_ids:
            continue
        seen_ids.add(error_id)
        llm_item_map[error_id] = item

    llm_group_map = {}
    for item in llm_groups:
        group_id = str(item.get("root_cause_id", "")).strip()
        if not group_id:
            continue
        llm_group_map[group_id] = item

    effective_errors: list[dict[str, Any]] = []
    effective_groups: dict[str, dict[str, Any]] = {}
    missing_ids: list[str] = []

    for position, error_id in enumerate(raw_ids, start=1):
        raw_error = raw_map[error_id]
        llm_item = llm_item_map.get(error_id, {})
        if error_id not in llm_item_map:
            missing_ids.append(error_id)
        fallback_item = fallback_items[error_id]
        root_cause_id = str(llm_item.get("root_cause_id", "")).strip() or fallback_item["root_cause_id"]
        priority = llm_item.get("priority", fallback_item["priority"])
        try:
            priority = int(priority)
        except Exception:
            priority = position
        query_terms = [str(item).strip() for item in llm_item.get("query_terms", []) if str(item).strip()]
        if not query_terms:
            query_terms = list(fallback_item["query_terms"])
        query_terms = dedupe_preserve(query_terms)[:12]
        repair_focus = [str(item).strip() for item in llm_item.get("repair_focus", []) if str(item).strip()]
        if not repair_focus:
            repair_focus = [str(item).strip() for item in raw_error.get("repair_focus", []) if str(item).strip()]
        repair_focus = dedupe_preserve(repair_focus)[:6]
        framework_hints = [str(item).strip() for item in llm_item.get("framework_hints", []) if str(item).strip()]
        if not framework_hints:
            repair_hint = str(raw_error.get("repair_hint", "")).strip()
            framework_hints = [repair_hint] if repair_hint else []
        framework_hints = dedupe_preserve(framework_hints)[:4]
        merged_error = dict(raw_error)
        merged_error.update(
            {
                "error_id": error_id,
                "error_key": error_id,
                "root_cause_id": root_cause_id,
                "priority": priority,
                "query_terms": query_terms,
                "repair_focus": repair_focus,
                "framework_hints": framework_hints,
            }
        )
        effective_errors.append(merged_error)

        llm_group = llm_group_map.get(root_cause_id, {})
        fallback_group = fallback_groups.get(fallback_item["root_cause_id"], {})
        group_entry = effective_groups.setdefault(
            root_cause_id,
            {
                "root_cause_id": root_cause_id,
                "label": str(llm_group.get("label", "")).strip() or str(fallback_group.get("label", "")).strip() or "repair group",
                "priority": llm_group.get("priority", fallback_group.get("priority", priority)),
                "member_error_ids": [],
                "repair_strategy": str(llm_group.get("repair_strategy", "")).strip() or str(fallback_group.get("repair_strategy", "")).strip(),
                "query_terms": [],
            },
        )
        if not group_entry["query_terms"]:
            group_terms = [str(item).strip() for item in llm_group.get("query_terms", []) if str(item).strip()]
            if not group_terms:
                group_terms = [str(item).strip() for item in fallback_group.get("query_terms", []) if str(item).strip()]
            group_entry["query_terms"] = dedupe_preserve(group_terms)[:12]
        group_entry["member_error_ids"].append(error_id)

    effective_errors.sort(key=lambda item: (int(item.get("priority", 9999)), raw_ids.index(item["error_id"])))
    effective_group_list = list(effective_groups.values())
    effective_group_list.sort(key=lambda item: int(item.get("priority", 9999)))
    effective_global_query_terms = [str(item).strip() for item in refined_view.get("global_query_terms", []) if str(item).strip()]
    if not effective_global_query_terms:
        effective_global_query_terms = [term for error in effective_errors for term in error.get("query_terms", []) if str(term).strip()]
    effective_global_query_terms = dedupe_preserve(effective_global_query_terms)[:24]
    debug = {
        "used_llm": bool(llm_items or llm_groups),
        "validation_passed": not missing_ids,
        "missing_error_ids": missing_ids,
        "raw_error_count": len(raw_ids),
        "effective_error_count": len(effective_errors),
    }
    return {
        "root_cause_groups": effective_group_list,
        "error_items": effective_errors,
        "global_query_terms": effective_global_query_terms,
    }, debug


def refine_with_model(
    parsed_payload: dict[str, Any],
    user_prompt: str,
    model: str,
    max_attempts: int,
    *,
    llm_reproducibility_config: str | None = None,
    llm_request_settings_log: str | Path | None = None,
    llm_call_log: str | Path | None = None,
    llm_call_metadata: dict[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, str]:
    try:
        client = create_openrouter_client(stage="repair")
    except Exception as exc:
        return None, str(exc)
    last_error = ""
    for attempt in range(1, max_attempts + 1):
        try:
            raw_output = call_model(
                client,
                model=model,
                user_prompt=user_prompt,
                llm_reproducibility_config=llm_reproducibility_config,
                llm_request_settings_log=llm_request_settings_log,
                llm_call_log=llm_call_log,
                llm_call_metadata=llm_call_metadata,
            )
            return parse_json_response(raw_output), raw_output
        except Exception as exc:
            last_error = str(exc)
            if attempt == max_attempts:
                break
    return None, last_error


def main() -> None:
    args = parse_args()
    llm_reproducibility_config = args.llm_reproducibility_config
    export_llm_reproducibility_config_env(llm_reproducibility_config)
    export_llm_call_log_env(args.llm_call_log)
    parsed_path = Path(args.parsed_errors_input).expanduser().resolve()
    parsed_payload = load_json(parsed_path)
    context_package = load_context_package(Path(args.context_input).expanduser().resolve()) if args.context_input.strip() else None
    ir_input_value = args.ir_input.strip()
    ir_payload = load_ir(Path(ir_input_value).expanduser().resolve()) if ir_input_value else None

    user_prompt = build_prompt(parsed_payload=parsed_payload, context_package=context_package, ir_payload=ir_payload)
    if args.dump_prompt:
        save_code(user_prompt, args.dump_prompt)

    refined_view = None
    raw_output = ""
    if parsed_payload.get("raw_errors") or parsed_payload.get("errors"):
        refined_view, raw_output = refine_with_model(
            parsed_payload,
            user_prompt=user_prompt,
            model=args.model,
            max_attempts=max(
                1,
                args.max_attempts or default_transport_retries(
                    llm_reproducibility_config or None,
                    stage="parsed_error_postprocess",
                ),
            ),
            llm_reproducibility_config=llm_reproducibility_config or None,
            llm_request_settings_log=args.llm_request_settings_log or None,
            llm_call_log=args.llm_call_log or None,
            llm_call_metadata={
                "case_id": args.case_id,
                "variant": args.variant,
                "sample_label": args.sample_label,
                "artifact": str(args.output or ""),
            },
        )
    if args.dump_raw_output and raw_output:
        save_code(raw_output, args.dump_raw_output)

    if refined_view is None:
        refined_view = build_fallback_view(parsed_payload)
    effective_view, debug = merge_refined_view(parsed_payload, refined_view)

    output_payload = dict(parsed_payload)
    output_payload["effective_error_view"] = effective_view
    output_payload["postprocess_debug"] = debug

    output_path = Path(args.output).expanduser().resolve()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(output_payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Saved post-processed parsed errors to {output_path}")


if __name__ == "__main__":
    main()
