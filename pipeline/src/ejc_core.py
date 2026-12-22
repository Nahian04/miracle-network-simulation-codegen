from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any
from urllib import error as urllib_error
from urllib import request as urllib_request

from dotenv import load_dotenv
from llm_request_settings import (
    apply_llm_reproducibility_settings_to_payload,
    default_transport_retries,
    request_chat_completion,
)


PROJECT_ROOT = Path(__file__).resolve().parents[2]
PIPELINE_ROOT = Path(__file__).resolve().parents[1]

load_dotenv(PROJECT_ROOT / ".env")


DEFAULT_CONTEXT_MODEL = os.getenv(
    "MIRACLE_CONTEXT_MODEL",
    os.getenv("OPENROUTER_OPENAI_MODEL", "openai/gpt-5.4-nano-20260317"),
)
DEFAULT_IR_MODEL = os.getenv(
    "MIRACLE_IR_MODEL",
    os.getenv("OPENROUTER_OPENAI_MODEL", "openai/gpt-5.4-nano-20260317"),
)
DEFAULT_OPENROUTER_BASE_URL = os.getenv(
    "OPENROUTER_BASE_URL",
    "https://openrouter.ai/api/v1",
)


def openrouter_timeout_seconds() -> int:
    raw = os.getenv("OPENROUTER_HTTP_TIMEOUT", "180").strip()
    try:
        value = int(raw)
    except ValueError:
        return 180
    return max(1, value)


EJC_SYSTEM_PROMPT = """You are the Enhanced JSON Context Maker.

Return exactly one JSON object and nothing else.

Use this schema exactly:
{
  "id": "string",
  "framework": "string",
  "source_type": "example|doc|header|source",
  "task_intent": "string",
  "concepts": ["string"],
  "apis": ["string"],
  "code_units": {
    "unit_name": "non-empty code string"
  },
  "docs": ["string"]
}

Rules:
- Return valid JSON only, with double quotes.
- Keep the schema fixed. Do not add fields.
- `task_intent` must be a concise but informative semantic description of what the source does.
- `concepts` should be short semantic tags.
- `apis` should list exact framework classes/helpers/functions if present and relevant.
- Set `code_units` to an empty object `{}`. Exact code blocks are extracted separately by the pipeline.
- `docs` should contain concise supporting natural-language facts or constraints from the source.
- Never use markdown fences.
"""


IR_SYSTEM_PROMPT = """You are the Task IR Agent.

Return exactly one JSON object and nothing else.

Use this schema exactly:
{
  "task_goal": "string",
  "scenario_profile": {
    "framework": "string",
    "entity_count": 0,
    "topology": "string",
    "routing_protocol": "string",
    "application": "string",
    "duration": "string",
    "output": "string"
  },
  "ordered_steps": [
    {
      "step_id": 1,
      "subsystem": "string",
      "action": "string"
    }
  ],
  "must_include": ["string"]
}

Rules:
- Return valid JSON only, with double quotes.
- Keep the schema fixed. Do not add fields.
- This task IR is prompt-specific, not generic.
- The task IR must help a coder obey the raw prompt with minimal hallucination.
- Keep the task IR API-free. Do not name framework helper classes, exact function names, or code identifiers.
- `task_goal` must be one concise sentence describing the exact requested deliverable.
- `scenario_profile` should preserve explicit prompt requirements in short phrases using stable machine-friendly field names.
- `scenario_profile.framework` should contain the framework family when the prompt says it directly, otherwise an empty string.
- `scenario_profile.entity_count` must be an integer; use the exact count when the prompt states one directly, otherwise use `0`.
- `scenario_profile.topology` is for the structural setup, e.g. `adhoc wireless`, `grid`, `csma lan`.
- `scenario_profile.routing_protocol` is for the routing family or protocol name only.
- `scenario_profile.application` is for the traffic or application family only.
- `scenario_profile.duration` should prefer compact units like `10s`, `500ms`, `2min`; use an empty string only when no duration is given.
- `scenario_profile.output` is for the requested final output or summary only.
- `ordered_steps` must be a step-ordered structural build plan derived from the prompt, using short snake_case `subsystem` labels.
- `ordered_steps.action` must describe what must happen, not which APIs to call.
- `must_include` must be a concise checklist of required blocks or outcomes that must not be omitted.
- Keep `ordered_steps` and `must_include` specific enough to prevent wrong node counts, wrong durations, wrong traffic families, and missing output blocks.
- Prefer omission over inference. Do not add mobility, tracing, routing-table dumps, or extra applications unless the prompt asks for them.
- Never use markdown fences.
"""


def slugify(value: str) -> str:
    value = value.strip().lower()
    value = re.sub(r"[^a-z0-9]+", "_", value)
    value = re.sub(r"_+", "_", value).strip("_")
    return value or "source"


def normalize_whitespace(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def camel_to_snake(name: str) -> str:
    name = name.split("::")[-1].lstrip("~")
    name = re.sub(r"(.)([A-Z][a-z]+)", r"\1_\2", name)
    name = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name)
    name = re.sub(r"[^a-zA-Z0-9]+", "_", name)
    return name.strip("_").lower() or "unit"


KEEP_EXACT_APIS = {
    "BuildingsHelper::Install",
    "CommandLine::AddValue",
    "CommandLine::Parse",
    "CreateObject",
    "CreateObjectWithAttributes",
    "Simulator::Destroy",
    "Simulator::Run",
    "Simulator::Schedule",
}

KEEP_QUALIFIED_METHOD_APIS = {
    "BuildingsHelper::Install",
    "CommandLine::AddValue",
    "CommandLine::Parse",
    "Simulator::Destroy",
    "Simulator::Run",
    "Simulator::Schedule",
}


def is_comment_or_whitespace_line(line: str) -> bool:
    stripped = line.strip()
    if not stripped:
        return True
    return stripped.startswith(("//", "/*", "*", "*/"))


def is_attachable_block_comment_line(line: str) -> bool:
    stripped = line.strip()
    if not stripped:
        return True
    return stripped.startswith(("/*", "*", "*/"))


def has_meaningful_code(text: str) -> bool:
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if is_comment_or_whitespace_line(line):
            continue
        if stripped == ";":
            continue
        return True
    return False


def split_context_before_unit(text: str) -> tuple[str, str]:
    if not text.strip():
        return "", text

    lines = text.splitlines(keepends=True)
    attach_start = len(lines)

    while attach_start > 0 and is_attachable_block_comment_line(lines[attach_start - 1]):
        attach_start -= 1

    keep_text = "".join(lines[:attach_start]).rstrip()
    attach_text = "".join(lines[attach_start:])
    return keep_text, attach_text


def extract_local_symbol_names(source_text: str) -> set[str]:
    locals_found: set[str] = set()

    for match in re.finditer(r"\b(?:struct|class)\s+([A-Za-z_][A-Za-z0-9_]*)", source_text):
        locals_found.add(match.group(1))

    for match in re.finditer(
        r"([A-Za-z_~][A-Za-z0-9_:~]*)\s*\([^;{}]*\)\s*(?:const\b\s*)?\{",
        source_text,
        re.S,
    ):
        name = match.group(1).split("::")[-1].lstrip("~")
        if name not in {"if", "for", "while", "switch", "catch"}:
            locals_found.add(name)

    return locals_found


def filter_apis(api_list: list[str], source_text: str) -> list[str]:
    local_symbols = extract_local_symbol_names(source_text)
    generic_noise_bases = {
        "AggregateObject",
        "Begin",
        "End",
        "GetBoundaries",
        "GetObject",
        "GetPosition",
        "Now",
        "SetAttribute",
    }
    filtered: list[str] = []
    seen: set[str] = set()

    for raw_api in api_list:
        api = normalize_whitespace(raw_api)
        if not api or api in seen:
            continue

        base_name = api.split("::")[-1]
        qualifier = api.split("::")[0] if "::" in api else api

        if api.startswith("std::"):
            continue
        if api.startswith("NS_") or "::NS_" in api:
            continue
        if base_name in local_symbols or qualifier in local_symbols:
            continue
        if base_name in generic_noise_bases:
            continue
        if api.count("::") >= 2 and api.split("::")[-1] == api.split("::")[-2]:
            continue
        if api.count("::") >= 2:
            canonical_method = "::".join(api.split("::")[-2:])
            if canonical_method not in KEEP_QUALIFIED_METHOD_APIS:
                continue
        if api.endswith("::ChannelCondition"):
            continue
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*::[a-z][A-Za-z0-9_]*", api) and api not in KEEP_EXACT_APIS:
            continue
        if api in {"Ptr", "Create"}:
            continue
        if api not in KEEP_EXACT_APIS and api not in source_text and base_name not in source_text:
            continue

        seen.add(api)
        filtered.append(api)

    return filtered


def read_raw_source(
    source_path: str | Path,
    source_type: str,
    framework: str = "ns-3",
    source_id: str | None = None,
    title: str | None = None,
) -> dict[str, Any]:
    path = Path(source_path).expanduser().resolve()
    if not path.exists():
        raise FileNotFoundError(f"Source path does not exist: {path}")
    return {
        "source_id": source_id or f"{source_type}_{slugify(path.stem)}",
        "framework": framework,
        "source_type": source_type,
        "path": str(path),
        "title": title or path.stem,
        "raw_text": path.read_text(encoding="utf-8", errors="ignore"),
        "metadata": {
            "file_name": path.name,
            "suffix": path.suffix,
        },
    }


def _stage_env_value(stage: str | None, suffix: str) -> str:
    if not stage:
        return ""
    key = f"MIRACLE_{stage.upper()}_{suffix}"
    return os.getenv(key, "").strip().strip("'").strip('"')


def create_openrouter_client(stage: str | None = None) -> dict[str, str]:
    api_key = _stage_env_value(stage, "API_KEY") or os.getenv("OPENROUTER_API_KEY", "").strip().strip("'").strip('"')
    if not api_key:
        raise RuntimeError("OPENROUTER_API_KEY is not set")
    base_url = _stage_env_value(stage, "BASE_URL") or DEFAULT_OPENROUTER_BASE_URL
    return {
        "api_key": api_key,
        "base_url": base_url.rstrip("/"),
    }


def build_ejc_user_prompt(source: dict[str, Any], validation_error: str | None = None) -> str:
    prompt = f"""Create a fixed-format Enhanced JSON Context for the following source.

Source metadata:
{json.dumps(source, indent=2)}

Important:
- Use the source text itself as evidence.
- Do not invent APIs that are not present or strongly implied by the source.
- Do not generate code text.
- Set `code_units` to an empty object `{{}}`.
"""
    if validation_error:
        prompt += f"""

Previous output was invalid for this reason:
{validation_error}

Retry and correct the JSON strictly.
"""
    return prompt


def build_ir_user_prompt(
    prompt_text: str,
    validation_error: str | None = None,
    framework_name: str = "",
    framework_contract: str = "",
) -> str:
    framework_block = ""
    if framework_name.strip() or framework_contract.strip():
        framework_block = f"""
Selected target framework metadata:
- framework_name: {framework_name.strip()}
{framework_contract.strip()}

Use this metadata only to identify the selected implementation framework. Do not copy API names or implementation details from it into the IR.
"""
    prompt = f"""Create a fixed-format task intermediate representation (IR) for the following user prompt.

User prompt:
{prompt_text}
{framework_block}

Important:
- Use only evidence from the raw prompt.
- Make the IR prompt-specific and structurally informative.
- Keep the IR API-free: do not name helper classes or code identifiers.
- Preserve exact hard requirements like counts, topology, routing, application family, runtime, and required output when the prompt states them.
- Use stable `scenario_profile` field meanings: `framework`, `entity_count`, `topology`, `routing_protocol`, `application`, `duration`, `output`.
- `ordered_steps` should describe the program structure the coder must implement.
- `must_include` should be a hard checklist of required blocks or outcomes.
"""
    if validation_error:
        prompt += f"""

Previous output was invalid for this reason:
{validation_error}

Retry and correct the JSON strictly.
"""
    return prompt


def extract_first_json_object(text: str) -> dict[str, Any]:
    start = text.find("{")
    if start < 0:
        raise ValueError("No JSON object found in model response")
    depth = 0
    in_string = False
    escape = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return json.loads(text[start : index + 1])
    raise ValueError("Unterminated JSON object in model response")


def call_context_maker(
    client: dict[str, str],
    source: dict[str, Any],
    model: str,
    validation_error: str | None = None,
    llm_call_log: str | Path | None = None,
    llm_call_metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": EJC_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": build_ejc_user_prompt(source, validation_error=validation_error),
            },
        ],
    }
    payload, _ = apply_llm_reproducibility_settings_to_payload(
        payload=payload,
        model=model,
        base_url=client["base_url"],
        stage="ejc",
    )
    response_payload = request_chat_completion(
        client=client,
        payload=payload,
        stage="ejc",
        model=model,
        timeout=openrouter_timeout_seconds(),
        llm_call_log=llm_call_log,
        metadata=llm_call_metadata,
    )

    content = (
        response_payload.get("choices", [{}])[0]
        .get("message", {})
        .get("content", "")
        or ""
    )
    return extract_first_json_object(content)


def call_ir_agent(
    client: dict[str, str],
    prompt_text: str,
    model: str,
    validation_error: str | None = None,
    framework_name: str = "",
    framework_contract: str = "",
    llm_call_log: str | Path | None = None,
    llm_call_metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": IR_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": build_ir_user_prompt(
                    prompt_text,
                    validation_error=validation_error,
                    framework_name=framework_name,
                    framework_contract=framework_contract,
                ),
            },
        ],
    }
    payload, _ = apply_llm_reproducibility_settings_to_payload(
        payload=payload,
        model=model,
        base_url=client["base_url"],
        stage="ir",
    )
    response_payload = request_chat_completion(
        client=client,
        payload=payload,
        stage="ir",
        model=model,
        timeout=openrouter_timeout_seconds(),
        llm_call_log=llm_call_log,
        metadata=llm_call_metadata,
    )

    content = (
        response_payload.get("choices", [{}])[0]
        .get("message", {})
        .get("content", "")
        or ""
    )
    return extract_first_json_object(content)


def ensure_string_list(value: Any, field_name: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(f"Expected list for {field_name}")
    result = []
    for item in value:
        if not isinstance(item, str):
            raise ValueError(f"Expected string items in {field_name}")
        normalized = normalize_whitespace(item)
        if normalized:
            result.append(normalized)
    return result


def ensure_optional_string(value: Any, field_name: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"Expected string for {field_name}")
    return normalize_whitespace(value)


def ensure_nonnegative_int(value: Any, field_name: str) -> int:
    if value in {None, ""}:
        return 0
    if isinstance(value, bool):
        raise ValueError(f"Expected integer for {field_name}")
    if isinstance(value, int):
        if value < 0:
            raise ValueError(f"Expected non-negative integer for {field_name}")
        return value
    if isinstance(value, str):
        normalized = normalize_whitespace(value)
        if not normalized:
            return 0
        if re.fullmatch(r"\d+", normalized):
            return int(normalized)
    raise ValueError(f"Expected non-negative integer for {field_name}")


def dedupe_preserve_order(items: list[str]) -> list[str]:
    deduped: list[str] = []
    seen: set[str] = set()
    for item in items:
        key = item.lower()
        if not item or key in seen:
            continue
        seen.add(key)
        deduped.append(item)
    return deduped


def normalize_framework_label(value: str) -> str:
    lowered = value.lower()
    if "ns-3" in lowered or "ns3" in lowered:
        return "ns-3"
    if "simpy" in lowered:
        return "SimPy"
    if "omnet" in lowered:
        return "OMNeT++"
    if "glomosim" in lowered:
        return "GloMoSim"
    return value


def normalize_time_horizon(value: str) -> str:
    if not value:
        return ""
    lowered = value.lower()
    match = re.search(r"\b(\d+(?:\.\d+)?)\s*(seconds?|secs?|s)\b", lowered)
    if match:
        return f"{match.group(1)}s"
    match = re.search(r"\b(\d+(?:\.\d+)?)\s*(milliseconds?|msecs?|ms)\b", lowered)
    if match:
        return f"{match.group(1)}ms"
    match = re.search(r"\b(\d+(?:\.\d+)?)\s*(microseconds?|usecs?|us)\b", lowered)
    if match:
        return f"{match.group(1)}us"
    match = re.search(r"\b(\d+(?:\.\d+)?)\s*(minutes?|mins?|m)\b", lowered)
    if match:
        return f"{match.group(1)}min"
    return value


def coerce_code_unit_text(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        parts = [str(item).strip() for item in value if str(item).strip()]
        return "\n".join(parts).strip()
    if isinstance(value, dict):
        for key in ("code", "snippet", "text", "value", "content"):
            candidate = value.get(key)
            if isinstance(candidate, str) and candidate.strip():
                return candidate.strip()
        parts = []
        for dict_value in value.values():
            if isinstance(dict_value, str) and dict_value.strip():
                parts.append(dict_value.strip())
        return "\n".join(parts).strip()
    return ""


def normalize_code_units(value: Any, allow_empty: bool) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError("Expected object for code_units")
    result: dict[str, str] = {}
    for raw_key, raw_value in value.items():
        if not isinstance(raw_key, str):
            raise ValueError("Expected string keys in code_units")
        key = slugify(raw_key)
        text = coerce_code_unit_text(raw_value)
        if text:
            result[key] = text
    if not result and not allow_empty:
        raise ValueError("Expected at least one non-empty code_units entry")
    return result


def validate_ejc(payload: dict[str, Any], *, allow_empty_code_units: bool) -> dict[str, Any]:
    source_type = normalize_whitespace(str(payload.get("source_type", "")))
    allowed_source_types = {"example", "doc", "header", "source", "stackoverflow"}
    generic_framework_match = re.fullmatch(r"[a-z0-9]+_(example|source|api|official)", source_type)
    if source_type not in allowed_source_types and generic_framework_match is None:
        raise ValueError(
            "source_type must be one of: "
            "example, doc, header, source, stackoverflow, "
            "or a generic framework form like <framework>_example, <framework>_source, <framework>_api, <framework>_official"
        )

    normalized = {
        "id": normalize_whitespace(str(payload.get("id", ""))),
        "framework": normalize_whitespace(str(payload.get("framework", ""))),
        "source_type": source_type,
        "task_intent": normalize_whitespace(str(payload.get("task_intent", ""))),
        "concepts": ensure_string_list(payload.get("concepts"), "concepts"),
        "apis": ensure_string_list(payload.get("apis"), "apis"),
        "code_units": normalize_code_units(
            payload.get("code_units"),
            allow_empty=allow_empty_code_units,
        ),
        "docs": ensure_string_list(payload.get("docs"), "docs"),
    }

    if not normalized["id"]:
        raise ValueError("id must be non-empty")
    if not normalized["framework"]:
        raise ValueError("framework must be non-empty")
    if not normalized["task_intent"]:
        raise ValueError("task_intent must be non-empty")
    return normalized


def validate_ir(payload: dict[str, Any], prompt_text: str = "") -> dict[str, Any]:
    scenario_profile = payload.get("scenario_profile")
    ordered_steps = payload.get("ordered_steps")
    if not isinstance(scenario_profile, dict):
        raise ValueError("scenario_profile must be an object")
    if not isinstance(ordered_steps, list):
        raise ValueError("ordered_steps must be a list")

    normalized_steps: list[dict[str, Any]] = []
    seen_step_ids: set[int] = set()
    for index, item in enumerate(ordered_steps, start=1):
        if not isinstance(item, dict):
            raise ValueError("ordered_steps items must be objects")
        step_id = ensure_nonnegative_int(item.get("step_id"), f"ordered_steps[{index}].step_id")
        if step_id < 1:
            raise ValueError("ordered_steps step_id values must start at 1")
        if step_id in seen_step_ids:
            raise ValueError("ordered_steps step_id values must be unique")
        seen_step_ids.add(step_id)
        subsystem = slugify(ensure_optional_string(item.get("subsystem"), f"ordered_steps[{index}].subsystem"))
        action = ensure_optional_string(item.get("action"), f"ordered_steps[{index}].action")
        if not action:
            raise ValueError("ordered_steps actions must be non-empty")
        normalized_steps.append(
            {
                "step_id": step_id,
                "subsystem": subsystem,
                "action": action,
            }
        )

    normalized_steps.sort(key=lambda step: step["step_id"])
    for expected_step_id, step in enumerate(normalized_steps, start=1):
        if step["step_id"] != expected_step_id:
            raise ValueError("ordered_steps must use consecutive step_id values starting at 1")

    normalized = {
        "task_goal": ensure_optional_string(payload.get("task_goal"), "task_goal"),
        "scenario_profile": {
            "framework": normalize_framework_label(
                ensure_optional_string(
                    scenario_profile.get("framework"),
                    "scenario_profile.framework",
                )
            ),
            "entity_count": ensure_nonnegative_int(scenario_profile.get("entity_count"), "scenario_profile.entity_count"),
            "topology": ensure_optional_string(
                scenario_profile.get("topology"),
                "scenario_profile.topology",
            ),
            "routing_protocol": ensure_optional_string(
                scenario_profile.get("routing_protocol"),
                "scenario_profile.routing_protocol",
            ),
            "application": ensure_optional_string(
                scenario_profile.get("application"),
                "scenario_profile.application",
            ),
            "duration": normalize_time_horizon(
                ensure_optional_string(scenario_profile.get("duration"), "scenario_profile.duration")
            ),
            "output": ensure_optional_string(
                scenario_profile.get("output"),
                "scenario_profile.output",
            ),
        },
        "ordered_steps": normalized_steps,
        "must_include": dedupe_preserve_order(ensure_string_list(payload.get("must_include"), "must_include")),
    }

    if not normalized["task_goal"]:
        raise ValueError("task_goal must be non-empty")
    if not normalized["ordered_steps"]:
        raise ValueError("ordered_steps must be non-empty")
    if not normalized["must_include"]:
        raise ValueError("must_include must be non-empty")
    return normalized


def parser_extract_cpp_code_units(source_text: str) -> dict[str, str]:
    from tree_sitter_languages import get_parser

    parser = get_parser("cpp")
    tree = parser.parse(source_text.encode("utf-8"))
    root = tree.root_node

    units: dict[str, str] = {}
    pending_misc: list[str] = []
    after_first_named = False
    trailing_index = 0
    misc_counter = 0

    for child in root.children:
        if child.start_byte > trailing_index:
            gap = source_text[trailing_index : child.start_byte]
            if gap.strip():
                pending_misc.append(gap)

        raw_snippet = source_text[child.start_byte : child.end_byte]
        snippet = raw_snippet.rstrip()
        trailing_index = child.end_byte
        if not snippet.strip():
            continue

        unit_name = infer_unit_name(snippet)
        if unit_name:
            if pending_misc:
                misc_text = "".join(part for part in pending_misc if part.strip()).rstrip()
                keep_text, attach_text = split_context_before_unit(misc_text)
                if keep_text and has_meaningful_code(keep_text):
                    if not after_first_named:
                        units["file_preamble"] = keep_text
                    else:
                        misc_counter += 1
                        units[f"global_declarations_{misc_counter}"] = keep_text
                snippet = f"{attach_text}{raw_snippet}".rstrip()
                pending_misc = []
            units[unit_name] = snippet
            after_first_named = True
        else:
            pending_misc.append(raw_snippet)

    if trailing_index < len(source_text):
        tail = source_text[trailing_index:]
        if tail.strip():
            pending_misc.append(tail)

    if pending_misc:
        misc_text = "\n".join(part for part in pending_misc if part.strip()).rstrip()
        if misc_text and has_meaningful_code(misc_text):
            if not after_first_named:
                units["full_source"] = source_text.rstrip()
                return units
            misc_counter += 1
            units[f"global_declarations_{misc_counter}"] = misc_text

    if not units:
        units["full_source"] = source_text.rstrip()
    return units


def fallback_extract_cpp_code_units(source_text: str) -> dict[str, str]:
    brace_pairs = find_top_level_brace_pairs(source_text)
    if not brace_pairs:
        return {"full_source": source_text.rstrip()}

    units: dict[str, str] = {}
    previous_end = 0
    misc_counter = 0

    for index, (open_index, close_index) in enumerate(brace_pairs):
        block_start = find_block_start(source_text, open_index, previous_end)
        block_end = close_index + 1
        if block_end < len(source_text) and source_text[block_end] == ";":
            block_end += 1

        leading_context = source_text[previous_end:block_start]
        keep_text, attach_text = split_context_before_unit(leading_context)
        if keep_text and has_meaningful_code(keep_text):
            cleaned_keep = keep_text.rstrip()
            if not units:
                units["file_preamble"] = cleaned_keep
            else:
                misc_counter += 1
                units[f"global_declarations_{misc_counter}"] = cleaned_keep

        snippet = f"{attach_text}{source_text[block_start:block_end]}".lstrip("\n").rstrip()
        if not snippet.strip():
            previous_end = block_end
            continue
        unit_name = infer_unit_name(snippet)
        if unit_name:
            units[unit_name] = snippet
        previous_end = block_end

    tail = source_text[previous_end:].rstrip()
    if tail and has_meaningful_code(tail):
        if not units:
            units["full_source"] = source_text.rstrip()
            return units
        misc_counter += 1
        units[f"global_declarations_{misc_counter}"] = tail

    return units or {"full_source": source_text.rstrip()}


def find_block_start(source_text: str, open_index: int, lower_bound: int) -> int:
    line_start = source_text.rfind("\n", lower_bound, open_index)
    if line_start == -1:
        line_start = lower_bound
    else:
        line_start += 1

    separator = source_text.rfind("\n\n", lower_bound, line_start)
    if separator == -1:
        return lower_bound
    return separator + 2


def find_top_level_brace_pairs(source_text: str) -> list[tuple[int, int]]:
    pairs: list[tuple[int, int]] = []
    stack: list[int] = []
    in_line_comment = False
    in_block_comment = False
    in_string = False
    in_char = False
    escape = False

    for index, char in enumerate(source_text):
        nxt = source_text[index + 1] if index + 1 < len(source_text) else ""

        if in_line_comment:
            if char == "\n":
                in_line_comment = False
            continue
        if in_block_comment:
            if char == "*" and nxt == "/":
                in_block_comment = False
                continue
            continue
        if in_string:
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == '"':
                in_string = False
            continue
        if in_char:
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == "'":
                in_char = False
            continue

        if char == "/" and nxt == "/":
            in_line_comment = True
            continue
        if char == "/" and nxt == "*":
            in_block_comment = True
            continue
        if char == '"':
            in_string = True
            continue
        if char == "'":
            in_char = True
            continue

        if char == "{":
            if not stack:
                stack.append(index)
            else:
                stack.append(index)
            continue
        if char == "}":
            if not stack:
                continue
            open_index = stack.pop()
            if not stack:
                pairs.append((open_index, index))
            continue

    return pairs


def infer_unit_name(snippet: str) -> str:
    header = snippet.split("{", 1)[0]
    struct_match = re.search(r"\b(?:struct|class)\s+([A-Za-z_][A-Za-z0-9_]*)", header)
    if struct_match:
        return camel_to_snake(struct_match.group(1))
    function_match = re.search(
        r"([A-Za-z_~][A-Za-z0-9_:~]*)\s*\([^;{}]*\)\s*(?:const\b\s*)?$",
        header,
        re.S,
    )
    if function_match:
        name = function_match.group(1).split("::")[-1]
        if name not in {"if", "for", "while", "switch", "catch"}:
            return camel_to_snake(name)
    return ""


def find_non_verbatim_code_units(units: dict[str, str], source_text: str) -> list[str]:
    return [key for key, value in units.items() if value not in source_text]


def extract_code_units(source: dict[str, Any]) -> dict[str, str]:
    if source["source_type"] == "doc":
        return {}

    source_text = str(source["raw_text"])
    suffix = str(source.get("metadata", {}).get("suffix", "")).lower()
    if suffix in {".cc", ".cpp", ".cxx", ".h", ".hpp", ".hh"}:
        parser_units: dict[str, str] | None = None
        try:
            parser_units = parser_extract_cpp_code_units(source_text)
            if not find_non_verbatim_code_units(parser_units, source_text):
                return parser_units
        except Exception:
            parser_units = None

        fallback_units = fallback_extract_cpp_code_units(source_text)
        if not find_non_verbatim_code_units(fallback_units, source_text):
            return fallback_units

        if parser_units is not None:
            return parser_units
        return fallback_units
    return {"full_source": source_text.rstrip()}


def make_ejc(
    client: dict[str, str],
    source: dict[str, Any],
    model: str = DEFAULT_CONTEXT_MODEL,
    max_attempts: int | None = None,
    code_units_override: dict[str, str] | None = None,
    llm_call_log: str | Path | None = None,
    llm_call_metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    max_attempts = max_attempts or default_transport_retries(stage="ejc")
    extracted_code_units = code_units_override if code_units_override is not None else extract_code_units(source)
    last_error: str | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            payload = call_context_maker(
                client=client,
                source=source,
                model=model,
                validation_error=last_error,
                llm_call_log=llm_call_log,
                llm_call_metadata=llm_call_metadata,
            )
            payload["id"] = source["source_id"]
            payload["framework"] = source["framework"]
            payload["source_type"] = source["source_type"]
            payload["code_units"] = {}
            ejc = validate_ejc(payload, allow_empty_code_units=True)
            ejc["id"] = source["source_id"]
            ejc["framework"] = source["framework"]
            ejc["source_type"] = source["source_type"]
            ejc["apis"] = filter_apis(ejc["apis"], str(source["raw_text"]))
            ejc["code_units"] = extracted_code_units
            return validate_ejc(
                ejc,
                allow_empty_code_units=(source["source_type"] == "doc"),
            )
        except (ValueError, RuntimeError) as exc:
            last_error = str(exc)
            if attempt == max_attempts:
                raise
    raise RuntimeError("Unreachable EJC generation path")


def make_ir(
    client: dict[str, str],
    prompt_text: str,
    model: str = DEFAULT_IR_MODEL,
    max_attempts: int | None = None,
    framework_name: str = "",
    framework_contract: str = "",
    llm_call_log: str | Path | None = None,
    llm_call_metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    max_attempts = max_attempts or default_transport_retries(stage="ir")
    last_error: str | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            payload = call_ir_agent(
                client=client,
                prompt_text=prompt_text,
                model=model,
                validation_error=last_error,
                framework_name=framework_name,
                framework_contract=framework_contract,
                llm_call_log=llm_call_log,
                llm_call_metadata=llm_call_metadata,
            )
            normalized = validate_ir(payload, prompt_text=prompt_text)
            if framework_name.strip() and framework_contract.strip():
                normalized["scenario_profile"]["framework"] = framework_name.strip()
            return normalized
        except (ValueError, RuntimeError) as exc:
            last_error = str(exc)
            if attempt == max_attempts:
                raise
    raise RuntimeError("Unreachable task IR generation path")


def save_jsonl(rows: list[dict[str, Any]], output_path: str | Path) -> Path:
    path = Path(output_path).expanduser().resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=True) + "\n")
    return path
