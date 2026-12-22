from __future__ import annotations

import argparse
import json
import re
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
from src.ejc_core import create_openrouter_client, validate_ir
BUNDLE_SOURCE_EXTENSIONS = {".inet"}


def is_project_bundle_extension(source_extension: str) -> bool:
    return source_extension.strip().lower() in BUNDLE_SOURCE_EXTENSIONS


def project_bundle_rules(source_extension: str) -> str:
    if not is_project_bundle_extension(source_extension):
        return ""
    return """- Output exactly one plain-text project bundle, not a single source file.
- Do not use Markdown fences.
- Split files using marker lines exactly like: // FILE: omnetpp.ini
- Include at least // FILE: omnetpp.ini and // FILE: Network.ned.
- Include // FILE: Simulation.cc only if custom C++ simple modules are required.
- Keep all file paths relative; do not use absolute paths or parent-directory paths.
"""

def build_coder_system_prompt(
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
    return f"""You are the Attempt-0 Coder LLM.

Generate one {output_kind} for the requested {framework_name} simulation task.

Rules:
- Output code only. Do not use markdown fences.
- Produce a complete compilable/runnable {output_kind}, not pseudocode.
- Use the retrieved APIs and code units as primary grounding.
- Prefer retrieved setup patterns over unstated alternatives from memory.
- Avoid unsupported helper families unless required by the task.
- If the retrieved context is incomplete, fill the gap conservatively using framework-consistent code.
- Keep the code focused on the requested task.
- Prefer the simplest valid implementation that satisfies the task.
- Do not add optional logging macros unless the required logging component definition/registration is also present.
- Prefer plain program output for required summaries over framework logging infrastructure.
- Do not add duplicate listeners, duplicate sockets, or parallel instrumentation on the same server port unless the task explicitly requires it.
- Prefer existing application accessors or trace sources over custom instrumentation when they are available.
- For framework-sensitive interaction code, prefer exact retrieved syntax over invented variants.
- If exact retrieved syntax is not available for an optional hook-up or instrumentation step, omit that step instead of inventing a new framework idiom.
- Return exactly one output whose normal extension is {source_extension}.
{bundle_rules.rstrip()}
{bundle_contract_block}
{source_file_contract_block}
"""

VALID_INPUT_MODES = (
    "raw_prompt_only",
    "raw_prompt_plus_ir",
    "raw_prompt_plus_ir_evidence",
    "raw_prompt_plus_ir_context",
    "raw_prompt_plus_context",
    "full_context",
    "full_context_plus_ir",
)

VALID_EVIDENCE_SECTIONS = (
    "required_facets",
    "selected_records",
    "dependency_evidence",
    "symbols",
    "snippets",
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run the Attempt-0 coder LLM from a saved retrieval context package."
    )
    parser.add_argument(
        "--context-input",
        required=True,
        help="Attempt-0 context package JSON produced by build_attempt0_context.py",
    )
    parser.add_argument(
        "--ir-input",
        default=None,
        help="Optional task IR JSON produced by run_ir.py",
    )
    parser.add_argument(
        "--model",
        required=True,
        help="LLM model used for Attempt-0 code generation.",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Optional output source path. If omitted, the generated code is printed.",
    )
    parser.add_argument(
        "--max-attempts",
        type=int,
        default=None,
        help="Retry count for request failures.",
    )
    parser.add_argument(
        "--input-mode",
        default="full_context",
        help="How much of the saved package to pass into the coder prompt. Canonical values use IR terminology.",
    )
    parser.add_argument(
        "--dump-prompt",
        default=None,
        help="Optional path to save the exact user prompt sent to the coder model.",
    )
    parser.add_argument(
        "--dump-raw-output",
        default=None,
        help="Optional path to save the last raw model output, including rejected output.",
    )
    parser.add_argument(
        "--evidence-sections",
        default="required_facets,selected_records,dependency_evidence,symbols",
        help=(
            "Comma-separated evidence-pack sections to expose to the coder. "
            "Use 'all' for every section. Default omits raw code snippets."
        ),
    )
    parser.add_argument("--framework-name", default="ns-3", help="Framework name used in the coder prompt.")
    parser.add_argument("--language", default="C++", help="Source language used in the coder prompt.")
    parser.add_argument("--source-extension", default=".cc", help="Target source extension used in the coder prompt.")
    parser.add_argument("--framework-contract", default="", help="Optional selected framework generation contract.")
    parser.add_argument(
        "--llm-reproducibility-config",
        default="",
        help="Optional JSON file that overrides the default LLM reproducibility settings.",
    )
    parser.add_argument(
        "--llm-request-settings-log",
        default="",
        help="Optional path to save the resolved LLM request settings used for this coder call.",
    )
    parser.add_argument(
        "--llm-call-log",
        default="",
        help="Optional append-only JSONL path for LLM call timing/token/cost metadata.",
    )
    parser.add_argument("--case-id", default="", help="Optional case id stored as LLM call metadata.")
    parser.add_argument("--variant", default="", help="Optional variant label stored as LLM call metadata.")
    return parser.parse_args()


def load_context_package(path: Path) -> dict[str, Any]:
    package = json.loads(path.read_text(encoding="utf-8"))
    required_keys = {"prompt", "stage1", "attempt0_context"}
    missing = sorted(required_keys - set(package))
    if missing:
        raise ValueError(f"Context package is missing required keys: {missing}")
    return package


def load_ir(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    return validate_ir(payload)


def load_targeted_evidence_pack(context_package: dict[str, Any]) -> dict[str, Any]:
    attempt0_context = dict(context_package.get("attempt0_context", {}))
    evidence_pack = dict(attempt0_context.get("evidence_pack", {}))
    if not evidence_pack:
        return {}
    return evidence_pack


def parse_evidence_sections(raw_value: str) -> tuple[str, ...]:
    cleaned = (raw_value or "").strip()
    if not cleaned or cleaned.lower() == "all":
        return VALID_EVIDENCE_SECTIONS
    parts = tuple(part.strip() for part in cleaned.split(",") if part.strip())
    invalid = sorted(set(parts) - set(VALID_EVIDENCE_SECTIONS))
    if invalid:
        raise ValueError(
            f"Unsupported evidence section(s): {invalid}. "
            f"Valid sections are: {list(VALID_EVIDENCE_SECTIONS)} or 'all'."
        )
    return parts


def normalize_input_mode(input_mode: str) -> str:
    cleaned = input_mode.strip()
    if cleaned in VALID_INPUT_MODES:
        return cleaned
    raise ValueError(f"Unsupported input mode: {input_mode}")


def select_evidence_pack_sections(
    evidence_pack: dict[str, Any],
    selected_sections: tuple[str, ...],
) -> dict[str, Any]:
    filtered: dict[str, Any] = {}
    for key in VALID_EVIDENCE_SECTIONS:
        if key in selected_sections and key in evidence_pack:
            filtered[key] = evidence_pack[key]
    return filtered


def build_coder_user_prompt(
    context_package: dict[str, Any],
    input_mode: str = "full_context",
    evidence_sections: tuple[str, ...] = VALID_EVIDENCE_SECTIONS,
    validation_error: str | None = None,
) -> str:
    input_mode = normalize_input_mode(input_mode)

    include_ir = input_mode in {
        "raw_prompt_plus_ir",
        "raw_prompt_plus_ir_evidence",
        "raw_prompt_plus_ir_context",
        "full_context_plus_ir",
    }
    include_stage1 = input_mode in {"full_context", "full_context_plus_ir"}
    include_context = input_mode in {"raw_prompt_plus_context", "full_context", "full_context_plus_ir"}
    if input_mode == "raw_prompt_plus_ir_context":
        include_context = True
    include_evidence_pack = input_mode in {
        "raw_prompt_plus_ir_evidence",
        "raw_prompt_plus_ir_context",
        "raw_prompt_plus_context",
        "full_context",
        "full_context_plus_ir",
    }

    if include_ir and "ir" not in context_package:
        raise ValueError("input mode requires task IR, but no task IR is present")

    prompt_sections = [
        "Generate Attempt-0 code from this context.",
        "",
        "Raw prompt:",
        context_package["prompt"],
    ]

    if include_ir:
        prompt_sections.extend(
            [
                "",
                "Task IR:",
                json.dumps(context_package["ir"], indent=2, ensure_ascii=True),
            ]
        )

    if include_evidence_pack:
        evidence_pack = load_targeted_evidence_pack(context_package)
        filtered_evidence_pack = select_evidence_pack_sections(evidence_pack, evidence_sections)
        if filtered_evidence_pack:
            prompt_sections.extend(
                [
                    "",
                    "Targeted evidence pack:",
                    json.dumps(filtered_evidence_pack, indent=2, ensure_ascii=True),
                ]
            )

    if input_mode in {"raw_prompt_plus_context", "raw_prompt_plus_ir_context"}:
        attempt0_context = dict(context_package["attempt0_context"])
        if include_evidence_pack:
            attempt0_context.pop("evidence_pack", None)
        if attempt0_context:
            prompt_sections.extend(
                [
                    "",
                    "Attempt-0 context:",
                    json.dumps(attempt0_context, indent=2, ensure_ascii=True),
                ]
            )

    if include_stage1:
        prompt_sections.extend(
            [
                "",
                "Stage-1 summary:",
                json.dumps(context_package["stage1"], indent=2, ensure_ascii=True),
                "",
                "Attempt-0 context:",
                json.dumps(context_package["attempt0_context"], indent=2, ensure_ascii=True),
            ]
        )

    output_instruction = (
        f"- Output only the {context_package.get('framework_name', 'framework')} project bundle."
        if is_project_bundle_extension(str(context_package.get("source_extension", "")))
        else f"- Output only the {context_package.get('language', 'C++')} source file."
    )
    prompt_sections.extend(
        [
            "",
            "Important:",
            "- Use the raw prompt as the final task authority.",
            "- Keep the final file self-contained and compilable.",
            output_instruction,
        ]
    )
    framework_guidance = ""
    if is_project_bundle_extension(str(context_package.get("source_extension", ""))):
        framework_guidance = str(context_package.get("framework_contract", "")).strip()
    if framework_guidance:
        prompt_sections.extend(["", framework_guidance])

    if include_context:
        prompt_sections.insert(
            len(prompt_sections) - 3,
            "- Use retrieved APIs and code units as grounding.",
        )
    if include_evidence_pack:
        evidence_has_snippets = "snippets" in evidence_sections
        prompt_sections.insert(
            len(prompt_sections) - 3,
            "- Use the targeted evidence pack first for dependency evidence and exact symbols.",
        )
        prompt_sections.insert(
            len(prompt_sections) - 3,
            "- Prefer evidence-pack evidence over unstated alternatives from memory.",
        )
        if evidence_has_snippets:
            prompt_sections.insert(
                len(prompt_sections) - 3,
                "- Reuse exact retrieved snippets for framework-sensitive interaction code when present.",
            )
    if include_ir:
        prompt_sections.insert(
            len(prompt_sections) - 3,
            "- Treat the task IR ordered_steps and must_include fields as hard requirements.",
        )
        prompt_sections.insert(
            len(prompt_sections) - 3,
            "- Do not change IR-specified counts, duration, application family, or final output.",
        )
        prompt_sections.insert(
            len(prompt_sections) - 3,
            "- If the task IR uses singular roles like one server and one client, instantiate one of each unless the task explicitly requires more.",
        )

    prompt_sections.insert(
        len(prompt_sections) - 3,
        "- Avoid duplicate setup passes, duplicate installs, and duplicate mobility/application configuration blocks.",
    )
    prompt_sections.insert(
        len(prompt_sections) - 3,
        "- Do not bind a custom receive socket to the same address/port as an installed server application just to count packets.",
    )
    prompt_sections.insert(
        len(prompt_sections) - 3,
        "- If packet reception summary is required, prefer an existing application trace source or accessor over extra instrumentation.",
    )
    prompt_sections.insert(
        len(prompt_sections) - 3,
        "- If an optional interaction pattern is not clearly shown by the evidence, prefer omitting it over inventing a new one.",
    )
    prompt_sections.insert(
        len(prompt_sections) - 3,
        "- Avoid framework logging macros for ordinary progress messages; use them only when a proper component definition is included.",
    )

    prompt = "\n".join(prompt_sections)
    if validation_error:
        prompt += f"""

Previous output was rejected for this reason:
{validation_error}

Retry and return corrected code only.
"""
    return prompt


def format_generation_failure(error_message: str, raw_output: str | None) -> str:
    if not raw_output:
        return error_message
    return f"{error_message}\n\nLast raw output:\n{raw_output}"


def call_attempt0_coder(
    client: dict[str, str],
    context_package: dict[str, Any],
    model: str,
    framework_name: str,
    language: str,
    source_extension: str,
    framework_contract: str = "",
    input_mode: str = "full_context",
    evidence_sections: tuple[str, ...] = VALID_EVIDENCE_SECTIONS,
    validation_error: str | None = None,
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
                "content": build_coder_system_prompt(
                    framework_name=framework_name,
                    language=language,
                    source_extension=source_extension,
                    framework_contract=framework_contract,
                ),
            },
            {
                "role": "user",
                "content": build_coder_user_prompt(
                    context_package,
                    input_mode=input_mode,
                    evidence_sections=evidence_sections,
                    validation_error=validation_error,
                ),
            },
        ],
    }
    payload, resolved_settings = apply_llm_reproducibility_settings_to_payload(
        payload=payload,
        model=model,
        base_url=client["base_url"],
        stage="coder",
        config_path=llm_reproducibility_config,
    )
    maybe_write_llm_request_settings_log(
        log_path=llm_request_settings_log,
        resolved_settings=resolved_settings,
        stage="coder",
    )
    response_payload = request_chat_completion(
        client=client,
        payload=payload,
        stage="coder",
        model=model,
        timeout=300,
        llm_call_log=llm_call_log,
        llm_reproducibility_config=llm_reproducibility_config,
        metadata=llm_call_metadata,
    )

    content = (
        response_payload.get("choices", [{}])[0]
        .get("message", {})
        .get("content", "")
        or ""
    )
    return content


def make_attempt0_code(
    client: dict[str, str],
    context_package: dict[str, Any],
    model: str,
    framework_name: str = "ns-3",
    language: str = "C++",
    source_extension: str = ".cc",
    framework_contract: str = "",
    input_mode: str = "full_context",
    evidence_sections: tuple[str, ...] = VALID_EVIDENCE_SECTIONS,
    max_attempts: int = 1,
    llm_reproducibility_config: str | None = None,
    llm_request_settings_log: str | Path | None = None,
    llm_call_log: str | Path | None = None,
    llm_call_metadata: dict[str, Any] | None = None,
) -> tuple[str, str]:
    last_error: str | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            raw_output = call_attempt0_coder(
                client=client,
                context_package=context_package,
                model=model,
                framework_name=framework_name,
                language=language,
                source_extension=source_extension,
                framework_contract=framework_contract,
                input_mode=input_mode,
                evidence_sections=evidence_sections,
                validation_error=None,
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
    raise RuntimeError("Unreachable Attempt-0 coder path")


CODE_FENCE_LINE_RE = re.compile(r"^```\s*[\w.+#-]*\s*$")


def strip_outer_code_fence(code_text: str) -> str:
    """Remove a single Markdown code-fence wrapper from generated source."""
    lines = str(code_text).splitlines()
    first = 0
    while first < len(lines) and not lines[first].strip():
        first += 1
    last = len(lines) - 1
    while last >= first and not lines[last].strip():
        last -= 1
    if first >= last:
        return code_text
    if not CODE_FENCE_LINE_RE.match(lines[first].strip()):
        return code_text
    if lines[last].strip() != "```":
        return code_text
    stripped = "\n".join(lines[first + 1:last]).strip()
    return stripped + ("\n" if stripped else "")


def save_code(code_text: str, output_path: str | Path, *, strip_code_fences: bool = False) -> Path:
    path = Path(output_path).expanduser().resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    output_text = strip_outer_code_fence(code_text) if strip_code_fences else code_text
    path.write_text(output_text, encoding="utf-8")
    return path


def main() -> None:
    args = parse_args()
    context_input = Path(args.context_input)
    if not context_input.exists():
        raise FileNotFoundError(f"Context package does not exist: {context_input}")
    llm_reproducibility_config = args.llm_reproducibility_config
    export_llm_reproducibility_config_env(llm_reproducibility_config)
    export_llm_call_log_env(args.llm_call_log)
    max_attempts = args.max_attempts or default_transport_retries(llm_reproducibility_config or None, stage="coder")
    if max_attempts < 1:
        raise ValueError("--max-attempts must be at least 1")
    evidence_sections = parse_evidence_sections(args.evidence_sections)

    context_package = load_context_package(context_input)
    context_package["framework_name"] = args.framework_name
    context_package["language"] = args.language
    context_package["source_extension"] = args.source_extension
    context_package["framework_contract"] = args.framework_contract
    ir_input_value = args.ir_input
    if ir_input_value:
        ir_input = Path(ir_input_value)
        if not ir_input.exists():
            raise FileNotFoundError(f"Task IR JSON does not exist: {ir_input}")
        context_package["ir"] = load_ir(ir_input)
    normalized_input_mode = normalize_input_mode(args.input_mode)
    if normalized_input_mode in {
        "raw_prompt_plus_ir",
        "raw_prompt_plus_ir_evidence",
        "raw_prompt_plus_ir_context",
        "full_context_plus_ir",
    }:
        if "ir" not in context_package:
            raise ValueError("--input-mode requires --ir-input")
    if args.dump_prompt:
        prompt_text = build_coder_user_prompt(
            context_package,
            input_mode=normalized_input_mode,
            evidence_sections=evidence_sections,
            validation_error=None,
        )
        save_code(prompt_text, args.dump_prompt)
    client = create_openrouter_client(stage="coder")
    raw_output_path = Path(args.dump_raw_output).expanduser().resolve() if args.dump_raw_output else None
    try:
        code_text, raw_output = make_attempt0_code(
            client=client,
            context_package=context_package,
            model=args.model,
            framework_name=args.framework_name,
            language=args.language,
            source_extension=args.source_extension,
            framework_contract=args.framework_contract,
            input_mode=normalized_input_mode,
            evidence_sections=evidence_sections,
            max_attempts=max_attempts,
            llm_reproducibility_config=llm_reproducibility_config or None,
            llm_request_settings_log=args.llm_request_settings_log or None,
            llm_call_log=args.llm_call_log or None,
            llm_call_metadata={
                "case_id": args.case_id,
                "variant": args.variant,
                "artifact": str(args.output or ""),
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

    if args.output:
        output_path = save_code(code_text, args.output, strip_code_fences=True)
        print(f"Saved Attempt-0 code to {output_path}")
        return

    print(code_text, end="")


if __name__ == "__main__":
    main()
