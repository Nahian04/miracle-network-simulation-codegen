from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any


PIPELINE_ROOT = Path(__file__).resolve().parent
FRAMEWORK_DATASETS_ROOT = PIPELINE_ROOT / "framework_datasets"
COMMON_ARTIFACTS_ROOT = PIPELINE_ROOT / "common_artifacts"


SIMPY_FRAMEWORK = "simpy"

SIMPY_SMOKE_DATASET_NAME = "simpy_smoke"


MODEL_TAG_ALIASES = {
    "qwen/qwen3-4b-instruct-2507": "qwen3-4b",
    "openai/gpt-5.4-nano": "gpt54nano",
    "openai/gpt-5.4-nano-20260317": "gpt54nano",
    "openai/gpt-4.1": "gpt41",
    "openai/gpt-4.1-2025-04-14": "gpt41",
    "google/gemini-3.1-flash-lite": "gemini31flashlite",
    "google/gemini-3.1-flash-lite-preview": "gemini31flashlite",
    "google/gemini-3.1-flash-lite-preview-20260303": "gemini31flashlite",
}

RETRIEVAL_MODES = ("none", "hybrid", "sparse", "dense")
NONE_MODEL_ALIASES = {"", "none", "none_raw_prompt", "ir_none", "model_none"}


def framework_family_root(framework: str, datasets_root: Path | str = FRAMEWORK_DATASETS_ROOT) -> Path:
    return Path(datasets_root).expanduser().resolve() / framework


def common_artifacts_framework_root(
    framework: str,
    common_artifacts_root: Path | str = COMMON_ARTIFACTS_ROOT,
) -> Path:
    return Path(common_artifacts_root).expanduser().resolve() / framework


def framework_dataset_root(
    framework: str,
    dataset_name: str,
    datasets_root: Path | str = FRAMEWORK_DATASETS_ROOT,
) -> Path:
    return framework_family_root(framework, datasets_root) / dataset_name


def framework_dataset_manifest_path(
    framework: str,
    datasets_root: Path | str = FRAMEWORK_DATASETS_ROOT,
) -> Path:
    return framework_family_root(framework, datasets_root) / "dataset_manifest.json"


def infer_dataset_name_from_prompt_dir(prompt_dir: Path) -> str:
    prompt_dir = Path(prompt_dir).expanduser().resolve()
    if prompt_dir.name == "prompts" and prompt_dir.parent != prompt_dir:
        return prompt_dir.parent.name
    return prompt_dir.name


def _slugify(value: str) -> str:
    lowered = value.strip().lower()
    lowered = lowered.replace("+", "_plus_")
    lowered = re.sub(r"[^a-z0-9]+", "-", lowered)
    lowered = re.sub(r"-{2,}", "-", lowered).strip("-")
    return lowered or "unknown"


def model_tag_for_artifacts(model_name: str) -> str:
    normalized = model_name.strip().lower()
    if normalized in NONE_MODEL_ALIASES:
        return "none"
    if normalized in MODEL_TAG_ALIASES:
        return MODEL_TAG_ALIASES[normalized]
    if "/" in normalized:
        normalized = normalized.split("/", 1)[1]
    normalized = normalized.replace("-instruct", "")
    normalized = normalized.replace("-preview", "")
    normalized = normalized.replace("-latest", "")
    return _slugify(normalized)


def parse_binary_flag(value: str | int | bool | None, *, flag_name: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        if value in (0, 1):
            return bool(value)
        raise ValueError(f"{flag_name} must be 0 or 1.")
    cleaned = "" if value is None else str(value).strip()
    if cleaned not in {"0", "1"}:
        raise ValueError(f"{flag_name} must be explicitly set to 0 or 1.")
    return cleaned == "1"


def normalize_retrieval_mode(value: str | None) -> str:
    cleaned = "" if value is None else str(value).strip().lower()
    if cleaned not in RETRIEVAL_MODES:
        raise ValueError(
            f"--retrieval-mode must be one of: {', '.join(RETRIEVAL_MODES)}."
        )
    return cleaned


def is_none_model(value: str | None) -> bool:
    return ("" if value is None else str(value).strip().lower()) in NONE_MODEL_ALIASES


def normalize_module_settings(
    *,
    use_ir: str | int | bool | None,
    use_retrieval: str | int | bool | None,
    retrieval_mode: str | None,
    repair_budget: int | None,
    ir_model: str,
    coder_model: str,
    repair_model: str,
    parsed_error_model: str,
) -> dict[str, Any]:
    ir_enabled = parse_binary_flag(use_ir, flag_name="--use-ir")
    retrieval_enabled = parse_binary_flag(use_retrieval, flag_name="--use-retrieval")
    normalized_retrieval_mode = normalize_retrieval_mode(retrieval_mode)
    if repair_budget is None:
        raise ValueError("--repair-budget must be explicitly set.")
    if int(repair_budget) < 0:
        raise ValueError("--repair-budget must be at least 0.")

    if retrieval_enabled and normalized_retrieval_mode == "none":
        raise ValueError("--use-retrieval 1 requires --retrieval-mode hybrid, sparse, or dense.")
    if not retrieval_enabled and normalized_retrieval_mode != "none":
        raise ValueError("--use-retrieval 0 requires --retrieval-mode none.")

    if ir_enabled and is_none_model(ir_model):
        raise ValueError("--use-ir 1 requires a real --ir-model.")
    if not ir_enabled and not is_none_model(ir_model):
        raise ValueError("--use-ir 0 requires --ir-model none.")
    if is_none_model(coder_model):
        raise ValueError("--coder-model/--model must be a real model.")

    repair_enabled = int(repair_budget) > 0
    if repair_enabled:
        if is_none_model(repair_model):
            raise ValueError("--repair-budget > 0 requires a real --repair-model.")
        if is_none_model(parsed_error_model):
            raise ValueError("--repair-budget > 0 requires a real --parsed-error-model.")
    else:
        if not is_none_model(repair_model):
            raise ValueError("--repair-budget 0 requires --repair-model none.")
        if not is_none_model(parsed_error_model):
            raise ValueError("--repair-budget 0 requires --parsed-error-model none.")

    effective_context_top_k = 0 if not retrieval_enabled else None
    return {
        "use_ir": ir_enabled,
        "use_retrieval": retrieval_enabled,
        "retrieval_mode": normalized_retrieval_mode,
        "repair_budget": int(repair_budget),
        "repair_enabled": repair_enabled,
        "effective_ir_model": ir_model.strip() if ir_enabled else "none",
        "effective_repair_model": repair_model.strip() if repair_enabled else "none",
        "effective_parsed_error_model": parsed_error_model.strip() if repair_enabled else "none",
        "effective_context_top_k": effective_context_top_k,
    }


def common_artifact_profile_name(
    *,
    ir_model: str,
    query_mode: str,
    source_type: str,
    top_k: int,
    context_top_k: int,
    raw_prompt_baseline: bool = False,
    use_ir: bool | None = None,
    use_retrieval: bool | None = None,
    retrieval_mode: str | None = None,
) -> str:
    if use_ir is not None or use_retrieval is not None or retrieval_mode is not None:
        if use_ir is None or use_retrieval is None or retrieval_mode is None:
            raise ValueError("use_ir, use_retrieval, and retrieval_mode must be provided together.")
        normalized_retrieval_mode = normalize_retrieval_mode(retrieval_mode)
        rt_flag = 1 if use_retrieval else 0
        ir_flag = 1 if use_ir else 0
        if use_retrieval and normalized_retrieval_mode == "none":
            raise ValueError("use_retrieval=True requires retrieval_mode other than none.")
        if not use_retrieval and normalized_retrieval_mode != "none":
            raise ValueError("use_retrieval=False requires retrieval_mode=none.")
        effective_ctx = int(context_top_k) if use_retrieval else 0
        ir_tag = model_tag_for_artifacts(ir_model) if use_ir else "none"
        return (
            f"ir{ir_flag}rt{rt_flag}_retr_{normalized_retrieval_mode}_"
            f"ir_{ir_tag}_{source_type}_top{int(top_k)}_ctx{effective_ctx}"
        )
    if raw_prompt_baseline:
        return f"raw_prompt_no_ir_{source_type}_top{int(top_k)}_ctx{int(context_top_k)}"
    return (
        f"{model_tag_for_artifacts(ir_model)}_ir_"
        f"{query_mode}_{source_type}_top{int(top_k)}_ctx{int(context_top_k)}"
    )


def dataset_scope_tag(dataset_name: str) -> str:
    cleaned = dataset_name.strip().lower()
    aliases = {
        "cross_framework_30": "cross30",
        "ns3_small": "small",
        "ns3_large": "large",
    }
    return aliases.get(cleaned, _slugify(cleaned).replace("-", "_"))


def clean_run_label(
    *,
    dataset_name: str,
    framework: str,
    use_ir: bool,
    use_retrieval: bool,
    repair_budget: int,
    retrieval_mode: str,
    ir_model: str,
    coder_model: str,
    repair_model: str,
    parsed_error_model: str,
    source_type: str,
    top_k: int,
    context_top_k: int,
) -> str:
    return (
        f"{dataset_scope_tag(dataset_name)}_{framework}_"
        f"ir{int(use_ir)}rt{int(use_retrieval)}rp{int(repair_budget)}_"
        f"retr_{normalize_retrieval_mode(retrieval_mode)}_"
        f"ir_{model_tag_for_artifacts(ir_model) if use_ir else 'none'}_"
        f"coder_{model_tag_for_artifacts(coder_model)}_"
        f"repair_{model_tag_for_artifacts(repair_model)}_"
        f"parser_{model_tag_for_artifacts(parsed_error_model)}_"
        f"{source_type}_top{int(top_k)}_ctx{int(context_top_k) if use_retrieval else 0}"
    )


def common_artifact_profile_root(
    *,
    framework: str,
    dataset_name: str,
    profile_name: str,
    common_artifacts_root: Path | str = COMMON_ARTIFACTS_ROOT,
) -> Path:
    return common_artifacts_framework_root(framework, common_artifacts_root) / dataset_name / profile_name


def common_artifact_case_root(
    *,
    framework: str,
    dataset_name: str,
    profile_name: str,
    prompt_id: str,
    common_artifacts_root: Path | str = COMMON_ARTIFACTS_ROOT,
) -> Path:
    return common_artifact_profile_root(
        framework=framework,
        dataset_name=dataset_name,
        profile_name=profile_name,
        common_artifacts_root=common_artifacts_root,
    ) / str(prompt_id)


def build_dataset_manifest_entry(dataset_name: str, dataset_root: Path) -> dict[str, object]:
    prompt_dir = dataset_root / "prompts"
    reference_dir = dataset_root / "references"
    test_dir = dataset_root / "tests"
    prompt_count = len(list(prompt_dir.rglob("*.txt"))) if prompt_dir.exists() else 0
    reference_count = sum(1 for path in reference_dir.rglob("*") if path.is_file()) if reference_dir.exists() else 0
    test_count = sum(1 for path in test_dir.rglob("*") if path.is_file()) if test_dir.exists() else 0
    return {
        "dataset_name": dataset_name,
        "prompt_dir": str(prompt_dir),
        "reference_dir": str(reference_dir),
        "test_dir": str(test_dir) if test_dir.exists() else "",
        "prompt_count": prompt_count,
        "reference_count": reference_count,
        "test_count": test_count,
    }


def read_framework_manifest(
    framework: str,
    datasets_root: Path | str = FRAMEWORK_DATASETS_ROOT,
) -> list[dict[str, object]]:
    manifest_path = framework_dataset_manifest_path(framework, datasets_root)
    if not manifest_path.exists():
        return []
    return json.loads(manifest_path.read_text(encoding="utf-8"))


def write_framework_manifest(
    framework: str,
    entries: list[dict[str, object]],
    datasets_root: Path | str = FRAMEWORK_DATASETS_ROOT,
) -> Path:
    manifest_path = framework_dataset_manifest_path(framework, datasets_root)
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    ordered = sorted(entries, key=lambda entry: str(entry.get("dataset_name", "")))
    manifest_path.write_text(json.dumps(ordered, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return manifest_path


def upsert_framework_manifest_entry(
    framework: str,
    dataset_name: str,
    dataset_root: Path,
    datasets_root: Path | str = FRAMEWORK_DATASETS_ROOT,
) -> Path:
    entries = read_framework_manifest(framework, datasets_root)
    new_entry = build_dataset_manifest_entry(dataset_name, dataset_root)
    replaced = False
    for index, entry in enumerate(entries):
        if entry.get("dataset_name") == dataset_name:
            entries[index] = new_entry
            replaced = True
            break
    if not replaced:
        entries.append(new_entry)
    return write_framework_manifest(framework, entries, datasets_root)
