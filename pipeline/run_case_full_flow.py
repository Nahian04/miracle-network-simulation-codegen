from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

from dataset_layout import normalize_module_settings
from frameworks import FRAMEWORK_NAMES, FrameworkSpec, get_framework_spec
from log_attempt_result import append_result_row, build_result_row
from llm_request_settings import (
    export_llm_reproducibility_config_env,
    write_effective_llm_reproducibility_config,
)
from print_attempt_flow import format_status, is_success, load_rows, select_latest_row


PIPELINE_ROOT = Path(__file__).resolve().parent
DEFAULT_EVIDENCE_SECTIONS = "required_facets,selected_records,dependency_evidence,symbols"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Run the full MIRACLE flow for one prompt case: task IR, context, "
            "Attempt-0, and conditional repair."
        )
    )
    parser.add_argument("--case-id", required=True, help="Case identifier, for example cmp_267.")
    parser.add_argument("--case-dir", required=True, help="Case directory containing prompt.txt.")
    parser.add_argument(
        "--framework",
        default="ns3",
        choices=FRAMEWORK_NAMES,
        help="Framework adapter used for build/run execution.",
    )
    parser.add_argument("--framework-root", default="", help="Framework root directory for the selected adapter.")
    parser.add_argument(
        "--prompt-file",
        default="",
        help="Optional prompt path. Defaults to <case-dir>/prompt.txt.",
    )
    parser.add_argument(
        "--source-type",
        default="full",
        choices=("example", "doc", "full"),
        help="Retrieval source type for build_attempt0_context.py.",
    )
    parser.add_argument(
        "--index-dir",
        default="",
        help="Stage-1 index directory.",
    )
    parser.add_argument(
        "--ejc-input",
        default="",
        help="EJC JSONL input path.",
    )
    parser.add_argument(
        "--query-mode",
        required=True,
        help="Retrieval query mode for build_attempt0_context.py. User-facing aliases: raw_prompt, ir_only, raw_plus_ir.",
    )
    parser.add_argument(
        "--use-ir",
        required=True,
        choices=("0", "1"),
        help="Set to 1 to generate/use task IR; set to 0 to disable IR.",
    )
    parser.add_argument(
        "--use-retrieval",
        required=True,
        choices=("0", "1"),
        help="Set to 1 to build/use retrieval context; set to 0 to disable retrieval context.",
    )
    parser.add_argument(
        "--retrieval-mode",
        required=True,
        choices=("none", "hybrid", "sparse", "dense"),
        help="Retrieval algorithm label. Use none when --use-retrieval 0.",
    )
    parser.add_argument("--top-k", type=int, default=10, help="Stage-1 fused shortlist size.")
    parser.add_argument("--context-top-k", type=int, default=3, help="Compact context record count.")
    parser.add_argument(
        "--evidence-sections",
        default=DEFAULT_EVIDENCE_SECTIONS,
        help="Context-pack sections exposed to the coder and repair coder.",
    )
    parser.add_argument(
        "--model",
        required=True,
        help="Attempt-0 coder model.",
    )
    parser.add_argument(
        "--ir-model",
        dest="ir_model",
        required=True,
        help="IR model name, or none when --use-ir 0.",
    )
    parser.add_argument(
        "--repair-model",
        required=True,
        help="Repair coder model, or none when --repair-budget 0.",
    )
    parser.add_argument(
        "--parsed-error-model",
        required=True,
        help="Parsed-error postprocess model, or none when --repair-budget 0.",
    )
    parser.add_argument(
        "--coder-max-attempts",
        type=int,
        default=None,
        help="Request retry count for Attempt-0 generation.",
    )
    parser.add_argument(
        "--repair-max-attempts",
        type=int,
        default=None,
        help="Request retry count for each repair-stage coder generation.",
    )
    parser.add_argument(
        "--repair-budget",
        type=int,
        required=True,
        help="Number of repair stages allowed after Attempt-0. 1 means Attempt-1 only, 2 means Attempt-1 and Attempt-2, and so on.",
    )
    parser.add_argument(
        "--run-timeout-sec",
        type=float,
        default=None,
        help="Wall-clock timeout for executing a generated simulation. Omit to disable; 0 also disables.",
    )
    parser.add_argument(
        "--attempt1-exclude-inputs",
        default="",
        help=(
            "Comma-separated Attempt-1 prompt inputs to omit for ablation. "
            "Passed through to run_attempt1_repair.py"
        ),
    )
    parser.add_argument(
        "--exclude-ir",
        action="store_true",
        help="Disable the task IR path and run the main flow from raw prompt plus retrieved context only.",
    )
    parser.add_argument(
        "--raw-prompt-baseline",
        action="store_true",
        help="Run a pure raw-prompt baseline: no IR, no retrieval context, no repair loop.",
    )
    parser.add_argument(
        "--force-rebuild-common",
        action="store_true",
        help="Rebuild common IR/context artifacts even if matching cached artifacts already exist.",
    )
    parser.add_argument(
        "--llm-reproducibility-config",
        default="",
        help="Optional JSON file that overrides the default LLM reproducibility settings.",
    )
    return parser.parse_args()


def run_cmd(cmd: list[str]) -> None:
    subprocess.run(cmd, check=True)


def resolve_framework(args: argparse.Namespace) -> tuple[FrameworkSpec, Path]:
    framework_spec = get_framework_spec(args.framework)
    root_value = args.framework_root.strip()
    if not root_value:
        raise ValueError("--framework-root is required")
    framework_root = Path(root_value).expanduser().resolve()
    framework_spec.validate_root(framework_root)
    return framework_spec, framework_root


def resolve_repair_model(args: argparse.Namespace) -> str:
    return args.repair_model.strip()


def resolve_parsed_error_model(args: argparse.Namespace) -> str:
    return args.parsed_error_model.strip()


def normalize_query_mode(query_mode: str) -> str:
    aliases = {
        "raw_prompt": "raw_prompt",
        "ir_only": "ir_only",
        "raw_plus_ir": "raw_plus_ir",
    }
    cleaned = query_mode.strip()
    if cleaned not in aliases:
        raise ValueError(
            f"Unsupported --query-mode {query_mode!r}. "
            "Use one of: raw_prompt, ir_only, raw_plus_ir."
        )
    return aliases[cleaned]


def latest_variant_row(case_dir: Path, case_id: str, variant: str) -> dict[str, str]:
    rows = load_rows(case_dir / "attempt_log.csv")
    row = select_latest_row(rows, case_id, variant)
    if row is None:
        raise ValueError(f"No logged row found for case_id={case_id!r}, variant={variant!r}")
    return row


def resolve_next_sample_label(case_dir: Path, case_id: str, variant: str, requested_label: str = "") -> str:
    cleaned = requested_label.strip()
    if cleaned:
        return cleaned

    log_path = case_dir / "attempt_log.csv"
    if not log_path.exists():
        return "sample_001"

    next_index = 1
    for row in load_rows(log_path):
        if row.get("case_id", "").strip() != case_id.strip():
            continue
        if row.get("variant", "").strip() != variant.strip():
            continue
        label = row.get("sample_label", "").strip()
        if not label.startswith("sample_"):
            continue
        try:
            next_index = max(next_index, int(label.rsplit("_", 1)[1]) + 1)
        except ValueError:
            continue
    return f"sample_{next_index:03d}"


def source_is_empty(source_path: Path) -> bool:
    if not source_path.exists():
        return False
    return source_path.read_text(encoding="utf-8", errors="replace").strip() == ""


def log_empty_generation_attempt(
    *,
    case_dir: Path,
    case_id: str,
    variant: str,
    source_path: Path,
    context_path: Path,
    ir_path: Path | None,
    sample_label: str = "",
    notes: str = "",
    run_timeout_sec: float | None = None,
) -> dict[str, str]:
    resolved_sample_label = resolve_next_sample_label(case_dir, case_id, variant, sample_label)
    note_parts = [notes.strip()] if notes.strip() else []
    note_parts.append("generation_validation=empty_source")
    row = build_result_row(
        case_id=case_id,
        variant=variant,
        sample_label=resolved_sample_label,
        build_status="build_fail",
        run_status="not_run",
        first_error="GENERATION_EMPTY_OUTPUT: coder returned empty source",
        cc_path=str(source_path),
        context_path=str(context_path),
        ir_path=str(ir_path) if ir_path is not None else "",
        notes=" | ".join(note_parts),
    )
    append_result_row(case_dir, row)
    return row


def print_repair_chain(case_dir: Path, case_id: str, branch_name: str, repair_budget: int) -> None:
    attempt0_variant = f"attempt0_{branch_name}"
    rows = load_rows(case_dir / "attempt_log.csv")
    attempt0 = select_latest_row(rows, case_id, attempt0_variant)
    if attempt0 is None:
        print(f"Attempt 0 [{attempt0_variant}]")
        print("not run yet")
        return
    print(f"Attempt 0 [{attempt0_variant}]")
    print(format_status(attempt0))
    if is_success(attempt0):
        print("Attempt 1")
        print("not needed")
        return

    for repair_stage in range(1, repair_budget + 1):
        variant = build_repair_variant_name(branch_name, repair_stage)
        print(f"Attempt {repair_stage}")
        row = select_latest_row(rows, case_id, variant)
        if row is None:
            print("not run yet")
            return
        print(f"[{variant}]")
        print(format_status(row))
        if is_success(row):
            return


def build_repair_variant_name(branch_name: str, repair_stage: int) -> str:
    if repair_stage < 1:
        raise ValueError("repair_stage must be at least 1")
    return f"attempt{repair_stage}_{branch_name}_repair"


def build_sampled_artifact_path(
    *,
    case_dir: Path,
    source_variant: str,
    sample_label: str,
    suffix: str,
) -> Path:
    if sample_label.strip():
        return case_dir / f"{source_variant}_{sample_label}_{suffix}"
    return case_dir / f"{source_variant}_{suffix}"


def compute_common_artifact_metadata(
    prompt_text: str,
    args: argparse.Namespace,
    *,
    resolved_index_dir: Path,
    resolved_ejc_input: Path,
    framework_spec: FrameworkSpec | None = None,
    module_settings: dict[str, object],
) -> dict[str, object]:
    framework_contract = framework_spec.generation_contract() if framework_spec is not None else ""
    use_retrieval = bool(module_settings["use_retrieval"])
    return {
        "prompt_sha256": hashlib.sha256(prompt_text.encode("utf-8")).hexdigest(),
        "raw_prompt_baseline": int(args.raw_prompt_baseline),
        "framework": args.framework,
        "source_type": args.source_type,
        "query_mode": normalize_query_mode(args.query_mode) if use_retrieval else "none",
        "use_ir": int(bool(module_settings["use_ir"])),
        "use_retrieval": int(use_retrieval),
        "retrieval_mode": str(module_settings["retrieval_mode"]),
        "top_k": int(args.top_k),
        "context_top_k": int(args.context_top_k) if use_retrieval else 0,
        "ir_enabled": int(bool(module_settings["use_ir"])),
        "ir_model": str(module_settings["effective_ir_model"]),
        "framework_contract_sha256": hashlib.sha256(framework_contract.encode("utf-8")).hexdigest()
        if framework_contract
        else "",
        "retrieval_assets": {
            "index_dir": str(resolved_index_dir),
            "ejc_input": str(resolved_ejc_input),
        },
    }


def load_json_if_exists(path: Path) -> dict[str, object] | None:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def canonicalize_common_artifact_metadata(meta: dict[str, object] | None) -> dict[str, object] | None:
    if not isinstance(meta, dict):
        return None

    query_mode_raw = str(meta.get("query_mode", "")).strip()
    try:
        normalized_query_mode = normalize_query_mode(query_mode_raw)
    except ValueError:
        normalized_query_mode = query_mode_raw

    return {
        "prompt_sha256": str(meta.get("prompt_sha256", "")),
        "raw_prompt_baseline": int(meta.get("raw_prompt_baseline", 0)),
        "framework": str(meta.get("framework", "")),
        "source_type": str(meta.get("source_type", "")),
        "query_mode": normalized_query_mode,
        "use_ir": int(meta.get("use_ir", meta.get("ir_enabled", 0))),
        "use_retrieval": int(meta.get("use_retrieval", 1 if normalized_query_mode != "none" else 0)),
        "retrieval_mode": str(meta.get("retrieval_mode", "hybrid" if normalized_query_mode != "none" else "none")),
        "top_k": int(meta.get("top_k", 0)),
        "context_top_k": int(meta.get("context_top_k", 0)),
        "ir_enabled": int(meta.get("ir_enabled", 0)),
        "ir_model": str(meta.get("ir_model", "")),
        "framework_contract_sha256": str(meta.get("framework_contract_sha256", "")),
    }


def common_artifact_metadata_matches(
    cached_meta: dict[str, object] | None,
    current_meta: dict[str, object],
) -> bool:
    return canonicalize_common_artifact_metadata(cached_meta) == canonicalize_common_artifact_metadata(current_meta)


def build_common_artifacts(
    *,
    prompt_text: str,
    case_dir: Path,
    framework_spec: FrameworkSpec,
    args: argparse.Namespace,
    module_settings: dict[str, object],
) -> tuple[Path | None, Path]:
    index_dir = (
        Path(args.index_dir).expanduser().resolve()
        if args.index_dir.strip()
        else framework_spec.default_index_dir(pipeline_root=PIPELINE_ROOT, source_type=args.source_type).resolve()
    )
    ejc_input = (
        Path(args.ejc_input).expanduser().resolve()
        if args.ejc_input.strip()
        else framework_spec.default_ejc_path(pipeline_root=PIPELINE_ROOT, source_type=args.source_type).resolve()
    )
    use_ir = bool(module_settings["use_ir"])
    use_retrieval = bool(module_settings["use_retrieval"])
    ir_path = case_dir / "common_ir.json"
    context_path = case_dir / "common_context.json"
    metadata_path = case_dir / "common_artifacts.meta.json"
    current_meta = compute_common_artifact_metadata(
        prompt_text,
        args,
        resolved_index_dir=index_dir,
        resolved_ejc_input=ejc_input,
        framework_spec=framework_spec,
        module_settings=module_settings,
    )
    cached_meta = load_json_if_exists(metadata_path)

    if (
        not args.force_rebuild_common
        and context_path.exists()
        and common_artifact_metadata_matches(cached_meta, current_meta)
        and ((use_ir and ir_path.exists()) or not use_ir)
    ):
        print(f"Reusing common artifacts from {case_dir}")
        return (ir_path if use_ir else None), context_path

    if use_ir:
        framework_contract = framework_spec.generation_contract()
        ir_cmd = [
            sys.executable,
            str(PIPELINE_ROOT / "run_ir.py"),
            "--prompt",
            prompt_text,
            "--model",
            args.ir_model.strip(),
            "--output",
            str(ir_path),
            "--llm-request-settings-log",
            str(case_dir / "common_ir_request_settings.json"),
            "--llm-call-log",
            str(case_dir / "llm_calls.jsonl"),
            "--case-id",
            args.case_id,
            "--variant",
            "common_ir",
        ]
        if framework_contract.strip():
            ir_cmd.extend(
                [
                    "--framework-name",
                    framework_spec.display_name,
                    "--framework-contract",
                    framework_contract,
                ]
            )
        if args.llm_reproducibility_config.strip():
            ir_cmd.extend(["--llm-reproducibility-config", args.llm_reproducibility_config.strip()])
        run_cmd(ir_cmd)

    if not use_retrieval:
        no_retrieval_context = {
            "prompt": prompt_text,
            "stage1": {
                "query_mode": "none",
                "retrieval_mode": "none",
                "records": [],
            },
            "attempt0_context": {
                "records": [],
            },
        }
        context_path.write_text(
            json.dumps(no_retrieval_context, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        metadata_path.write_text(json.dumps(current_meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return (ir_path if use_ir else None), context_path

    context_cmd = [
        sys.executable,
        str(PIPELINE_ROOT / "build_attempt0_context.py"),
        "--prompt",
        prompt_text,
        "--framework",
        framework_spec.name,
        "--source-type",
        args.source_type,
        "--index-dir",
        str(index_dir),
        "--ejc-input",
        str(ejc_input),
        "--query-mode",
        normalize_query_mode(args.query_mode),
        "--retrieval-mode",
        str(module_settings["retrieval_mode"]),
        "--top-k",
        str(args.top_k),
        "--context-top-k",
        str(args.context_top_k),
        "--output",
        str(context_path),
    ]
    if use_ir:
        context_cmd.extend(["--ir-input", str(ir_path)])
    run_cmd(context_cmd)
    metadata_path.write_text(json.dumps(current_meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return (ir_path if use_ir else None), context_path


def generate_attempt0(
    *,
    case_dir: Path,
    context_path: Path,
    ir_path: Path | None,
    variant: str,
    input_mode: str,
    framework_spec: FrameworkSpec,
    args: argparse.Namespace,
) -> Path:
    output_path = case_dir / f"{variant}{framework_spec.source_extension}"
    cmd = [
        sys.executable,
        str(PIPELINE_ROOT / "run_attempt0_coder.py"),
        "--context-input",
        str(context_path),
        "--input-mode",
        input_mode,
        "--evidence-sections",
        args.evidence_sections,
        "--output",
        str(output_path),
        "--framework-name",
        framework_spec.display_name,
        "--language",
        framework_spec.language,
        "--source-extension",
        framework_spec.source_extension,
        "--llm-request-settings-log",
        str(case_dir / f"{variant}_request_settings.json"),
        "--llm-call-log",
        str(case_dir / "llm_calls.jsonl"),
        "--case-id",
        args.case_id,
        "--variant",
        variant,
    ]
    framework_contract = framework_spec.generation_contract()
    if framework_contract.strip():
        cmd.extend(["--framework-contract", framework_contract])
    if args.coder_max_attempts is not None:
        cmd.extend(["--max-attempts", str(args.coder_max_attempts)])
    if ir_path is not None:
        cmd.extend(["--ir-input", str(ir_path)])
    cmd.extend(["--model", args.model.strip()])
    if args.llm_reproducibility_config.strip():
        cmd.extend(["--llm-reproducibility-config", args.llm_reproducibility_config.strip()])
    run_cmd(cmd)
    return output_path


def log_attempt(
    *,
    case_dir: Path,
    framework_spec: FrameworkSpec,
    framework_root: Path,
    case_id: str,
    variant: str,
    source_path: Path,
    context_path: Path,
    ir_path: Path | None,
    sample_label: str = "",
    notes: str = "",
    run_timeout_sec: float | None = None,
) -> dict[str, str]:
    cmd = [
        sys.executable,
        str(PIPELINE_ROOT / "run_and_log_attempt.py"),
        "--output-dir",
        str(case_dir),
        "--framework",
        framework_spec.name,
        "--framework-root",
        str(framework_root),
        "--case-id",
        case_id,
        "--variant",
        variant,
        "--source-path",
        str(source_path),
        "--context-path",
        str(context_path),
    ]
    if sample_label.strip():
        cmd.extend(["--sample-label", sample_label.strip()])
    if ir_path is not None:
        cmd.extend(["--ir-path", str(ir_path)])
    if notes.strip():
        cmd.extend(["--notes", notes.strip()])
    if run_timeout_sec is not None:
        cmd.extend(["--run-timeout-sec", str(run_timeout_sec)])
    run_cmd(cmd)
    return latest_variant_row(case_dir, case_id, variant)


def generate_attempt1_repair(
    *,
    case_dir: Path,
    case_id: str,
    source_variant: str,
    output_variant: str,
    framework_spec: FrameworkSpec,
    args: argparse.Namespace,
) -> Path:
    return case_dir / f"{output_variant}{framework_spec.source_extension}"


def build_parsed_errors(
    *,
    case_dir: Path,
    case_id: str,
    source_variant: str,
    sample_label: str = "",
) -> Path:
    output_path = build_sampled_artifact_path(
        case_dir=case_dir,
        source_variant=source_variant,
        sample_label=sample_label,
        suffix="parsed_errors_raw.json",
    )
    cmd = [
        sys.executable,
        str(PIPELINE_ROOT / "parse_attempt_feedback.py"),
        "--output-dir",
        str(case_dir),
        "--case-id",
        case_id,
        "--variant",
        source_variant,
        "--output",
        str(output_path),
    ]
    if sample_label.strip():
        cmd.extend(["--sample-label", sample_label.strip()])
    run_cmd(cmd)
    return output_path


def postprocess_parsed_errors(
    *,
    case_dir: Path,
    case_id: str,
    source_variant: str,
    sample_label: str,
    context_path: Path,
    parsed_errors_raw_path: Path,
    ir_path: Path | None,
    model: str,
    llm_reproducibility_config: str = "",
) -> Path:
    output_path = build_sampled_artifact_path(
        case_dir=case_dir,
        source_variant=source_variant,
        sample_label=sample_label,
        suffix="parsed_errors.json",
    )
    cmd = [
        sys.executable,
        str(PIPELINE_ROOT / "postprocess_parsed_errors.py"),
        "--parsed-errors-input",
        str(parsed_errors_raw_path),
        "--context-input",
        str(context_path),
        "--output",
        str(output_path),
        "--llm-request-settings-log",
        str(build_sampled_artifact_path(
            case_dir=case_dir,
            source_variant=source_variant,
            sample_label=sample_label,
            suffix="parsed_errors_request_settings.json",
        )),
        "--llm-call-log",
        str(case_dir / "llm_calls.jsonl"),
        "--case-id",
        case_id,
        "--variant",
        source_variant,
        "--sample-label",
        sample_label,
    ]
    if ir_path is not None:
        cmd.extend(["--ir-input", str(ir_path)])
    cmd.extend(["--model", model.strip()])
    if llm_reproducibility_config.strip():
        cmd.extend(["--llm-reproducibility-config", llm_reproducibility_config.strip()])
    run_cmd(cmd)
    return output_path


def build_attempt1_context(
    *,
    case_dir: Path,
    context_path: Path,
    parsed_errors_path: Path,
    ir_path: Path | None,
    source_variant: str,
    sample_label: str,
) -> Path:
    output_path = build_sampled_artifact_path(
        case_dir=case_dir,
        source_variant=source_variant,
        sample_label=sample_label,
        suffix="attempt1_context.json",
    )
    cmd = [
        sys.executable,
        str(PIPELINE_ROOT / "build_attempt1_context.py"),
        "--context-input",
        str(context_path),
        "--parsed-errors-input",
        str(parsed_errors_path),
        "--output",
        str(output_path),
    ]
    if ir_path is not None:
        cmd.extend(["--ir-input", str(ir_path)])
    run_cmd(cmd)
    return output_path


def run_variant_flow(
    *,
    case_dir: Path,
    framework_spec: FrameworkSpec,
    framework_root: Path,
    case_id: str,
    context_path: Path,
    ir_path: Path | None,
    branch_name: str,
    attempt0_variant: str,
    attempt0_mode: str,
    args: argparse.Namespace,
) -> None:
    ablation_note = (
        f"attempt1_exclude_inputs={args.attempt1_exclude_inputs.strip() or 'none'}"
        f"|ir_enabled={int(ir_path is not None)}"
    )
    attempt0_cc = generate_attempt0(
        case_dir=case_dir,
        context_path=context_path,
        ir_path=ir_path,
        variant=attempt0_variant,
        input_mode=attempt0_mode,
        framework_spec=framework_spec,
        args=args,
    )
    if source_is_empty(attempt0_cc):
        log_empty_generation_attempt(
            case_dir=case_dir,
            case_id=case_id,
            variant=attempt0_variant,
            source_path=attempt0_cc,
            context_path=context_path,
            ir_path=ir_path,
            notes=ablation_note,
        )
        return

    attempt0_row = log_attempt(
        case_dir=case_dir,
        framework_spec=framework_spec,
        framework_root=framework_root,
        case_id=case_id,
        variant=attempt0_variant,
        source_path=attempt0_cc,
        context_path=context_path,
        ir_path=ir_path,
        notes=ablation_note,
        run_timeout_sec=args.run_timeout_sec,
    )
    if is_success(attempt0_row):
        return

    source_sample_label = attempt0_row.get("sample_label", "").strip()
    source_variant = attempt0_variant
    current_row = attempt0_row

    effective_repair_budget = args.repair_budget
    for repair_stage in range(1, effective_repair_budget + 1):
        if is_success(current_row):
            return
        repair_variant = build_repair_variant_name(branch_name, repair_stage)
        parsed_errors_raw_path = build_parsed_errors(
            case_dir=case_dir,
            case_id=case_id,
            source_variant=source_variant,
            sample_label=source_sample_label,
        )
        parsed_errors_path = postprocess_parsed_errors(
            case_dir=case_dir,
            case_id=case_id,
            source_variant=source_variant,
            sample_label=source_sample_label,
            context_path=context_path,
            parsed_errors_raw_path=parsed_errors_raw_path,
            ir_path=ir_path,
            model=resolve_parsed_error_model(args),
            llm_reproducibility_config=args.llm_reproducibility_config,
        )
        repair_context_path = build_attempt1_context(
            case_dir=case_dir,
            context_path=context_path,
            parsed_errors_path=parsed_errors_path,
            ir_path=ir_path,
            source_variant=source_variant,
            sample_label=source_sample_label,
        )
        repair_cc = generate_attempt1_repair(
            case_dir=case_dir,
            case_id=case_id,
            source_variant=source_variant,
            output_variant=repair_variant,
            framework_spec=framework_spec,
            args=args,
        )
        repair_cmd = [
            sys.executable,
            str(PIPELINE_ROOT / "run_attempt1_repair.py"),
            "--output-dir",
            str(case_dir),
            "--case-id",
            case_id,
            "--variant",
            source_variant,
            "--sample-label",
            source_sample_label,
            "--repair-context-input",
            str(repair_context_path),
            "--evidence-sections",
            args.evidence_sections,
            "--output",
            str(repair_cc),
            "--framework-name",
            framework_spec.display_name,
            "--language",
            framework_spec.language,
            "--source-extension",
            framework_spec.source_extension,
            "--llm-request-settings-log",
            str(case_dir / f"{repair_variant}_request_settings.json"),
            "--llm-call-log",
            str(case_dir / "llm_calls.jsonl"),
            "--output-variant",
            repair_variant,
        ]
        framework_contract = framework_spec.generation_contract()
        if framework_contract.strip():
            repair_cmd.extend(["--framework-contract", framework_contract])
        if args.repair_max_attempts is not None:
            repair_cmd.extend(["--max-attempts", str(args.repair_max_attempts)])
        repair_model = resolve_repair_model(args)
        repair_cmd.extend(["--model", repair_model])
        if args.attempt1_exclude_inputs.strip():
            repair_cmd.extend(["--exclude-inputs", args.attempt1_exclude_inputs.strip()])
        if args.llm_reproducibility_config.strip():
            repair_cmd.extend(["--llm-reproducibility-config", args.llm_reproducibility_config.strip()])
        run_cmd(repair_cmd)
        if source_is_empty(repair_cc):
            log_empty_generation_attempt(
                case_dir=case_dir,
                case_id=case_id,
                variant=repair_variant,
                source_path=repair_cc,
                context_path=repair_context_path,
                ir_path=ir_path,
                sample_label=source_sample_label,
                notes=ablation_note,
            )
            return

        current_row = log_attempt(
            case_dir=case_dir,
            framework_spec=framework_spec,
            framework_root=framework_root,
            case_id=case_id,
            variant=repair_variant,
            source_path=repair_cc,
            context_path=repair_context_path,
            ir_path=ir_path,
            sample_label=source_sample_label,
            notes=ablation_note,
            run_timeout_sec=args.run_timeout_sec,
        )
        source_variant = repair_variant


def main() -> None:
    args = parse_args()
    if args.run_timeout_sec is not None and args.run_timeout_sec < 0:
        raise ValueError("--run-timeout-sec must be >= 0")
    args.llm_reproducibility_config = (
        args.llm_reproducibility_config
    )
    export_llm_reproducibility_config_env(args.llm_reproducibility_config)
    module_settings = normalize_module_settings(
        use_ir=args.use_ir,
        use_retrieval=args.use_retrieval,
        retrieval_mode=args.retrieval_mode,
        repair_budget=args.repair_budget,
        ir_model=args.ir_model,
        coder_model=args.model,
        repair_model=args.repair_model,
        parsed_error_model=args.parsed_error_model,
    )
    if args.raw_prompt_baseline and args.exclude_ir:
        raise ValueError("--raw-prompt-baseline already disables IR; do not combine it with --exclude-ir.")
    if args.raw_prompt_baseline and (
        module_settings["use_ir"]
        or module_settings["use_retrieval"]
        or int(module_settings["repair_budget"]) != 0
    ):
        raise ValueError(
            "--raw-prompt-baseline requires --use-ir 0 --use-retrieval 0 "
            "--retrieval-mode none --repair-budget 0."
        )
    if args.exclude_ir and module_settings["use_ir"]:
        raise ValueError("--exclude-ir requires --use-ir 0.")
    if args.exclude_ir and normalize_query_mode(args.query_mode) != "raw_prompt":
        raise ValueError("--exclude-ir requires --query-mode raw_prompt.")
    if args.raw_prompt_baseline and normalize_query_mode(args.query_mode) != "raw_prompt":
        raise ValueError("--raw-prompt-baseline requires --query-mode raw_prompt.")
    if not module_settings["use_ir"] and normalize_query_mode(args.query_mode) != "raw_prompt":
        raise ValueError("--use-ir 0 requires --query-mode raw_prompt.")
    if not module_settings["use_retrieval"] and normalize_query_mode(args.query_mode) != "raw_prompt":
        raise ValueError("--use-retrieval 0 requires --query-mode raw_prompt because retrieval query mode is unused.")
    case_dir = Path(args.case_dir).expanduser().resolve()
    framework_spec, framework_root = resolve_framework(args)
    prompt_path = Path(args.prompt_file).expanduser().resolve() if args.prompt_file.strip() else case_dir / "prompt.txt"

    if not prompt_path.exists():
        raise FileNotFoundError(f"Prompt file does not exist: {prompt_path}")
    case_dir.mkdir(parents=True, exist_ok=True)
    write_effective_llm_reproducibility_config(
        output_path=case_dir / "effective_llm_reproducibility_config.json",
        config_path=args.llm_reproducibility_config or None,
    )
    prompt_text = prompt_path.read_text(encoding="utf-8")

    ir_path, context_path = build_common_artifacts(
        prompt_text=prompt_text,
        case_dir=case_dir,
        framework_spec=framework_spec,
        args=args,
        module_settings=module_settings,
    )

    if module_settings["use_ir"] and module_settings["use_retrieval"]:
        attempt0_mode = "raw_prompt_plus_ir_context"
    elif module_settings["use_ir"]:
        attempt0_mode = "raw_prompt_plus_ir"
    elif module_settings["use_retrieval"]:
        attempt0_mode = "raw_prompt_plus_context"
    else:
        attempt0_mode = "raw_prompt_only"

    run_variant_flow(
        case_dir=case_dir,
        framework_spec=framework_spec,
        framework_root=framework_root,
        case_id=args.case_id,
        context_path=context_path,
        ir_path=ir_path,
        branch_name="main",
        attempt0_variant="attempt0_main",
        attempt0_mode=attempt0_mode,
        args=args,
    )
    print_repair_chain(case_dir, args.case_id, "main", args.repair_budget)


if __name__ == "__main__":
    main()
