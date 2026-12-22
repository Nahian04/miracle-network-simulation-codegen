from __future__ import annotations

import argparse
import csv
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from io import TextIOBase
from pathlib import Path
from typing import Any

from dataset_layout import (
    COMMON_ARTIFACTS_ROOT,
    clean_run_label,
    common_artifact_case_root,
    common_artifact_profile_name,
    common_artifact_profile_root,
    infer_dataset_name_from_prompt_dir,
    normalize_module_settings,
)
from frameworks import FRAMEWORK_NAMES
from llm_request_settings import (
    export_llm_reproducibility_config_env,
    write_effective_llm_reproducibility_config,
)
from run_stage1_retrieval import normalize_query_mode


PIPELINE_ROOT = Path(__file__).resolve().parent
MANIFEST_FIELDNAMES = [
    "logged_at_utc",
    "prompt_id",
    "case_id",
    "prompt_path",
    "case_dir",
    "return_code",
    "status",
    "error",
    "elapsed_s",
    "log_path",
    "llm_call_log_path",
]

try:
    from tqdm.auto import tqdm
except Exception:  # pragma: no cover - fallback when tqdm is unavailable
    tqdm = None


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run MIRACLE over a prompt directory and store one case directory per prompt."
    )
    parser.add_argument("--prompt-dir", required=True, help="Directory containing .txt prompts.")
    parser.add_argument("--run-dir", required=True, help="Output directory for this dataset run.")
    parser.add_argument(
        "--framework",
        default="ns3",
        choices=FRAMEWORK_NAMES,
        help="Framework adapter used for build/run execution.",
    )
    parser.add_argument("--framework-root", default="", help="Framework root directory for the selected adapter.")
    parser.add_argument(
        "--case-prefix",
        default="",
        help="Optional prefix for case ids. Defaults to the run directory name.",
    )
    parser.add_argument(
        "--prompt-ids",
        default="",
        help="Optional comma-separated prompt stems to run, for example 1,71,248.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="Optional maximum number of prompts after filtering. 0 means no limit.",
    )
    parser.add_argument(
        "--source-type",
        default="full",
        choices=("example", "doc", "full"),
        help="Retrieval source type passed to run_case_full_flow.py.",
    )
    parser.add_argument(
        "--index-dir",
        default="",
        help="Optional Stage-1 index directory override passed to run_case_full_flow.py.",
    )
    parser.add_argument(
        "--ejc-input",
        default="",
        help="Optional EJC JSONL override passed to run_case_full_flow.py.",
    )
    parser.add_argument(
        "--query-mode",
        required=True,
        help="Attempt-0 Stage-1 query mode.",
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
        default="required_facets,selected_records,dependency_evidence,symbols",
        help="Evidence sections passed to coder and repair coder.",
    )
    parser.add_argument("--coder-model", required=True, help="Coder model name, or a real model id.")
    parser.add_argument(
        "--ir-model",
        dest="ir_model",
        required=True,
        help="IR model name, or none when --use-ir 0.",
    )
    parser.add_argument("--repair-model", required=True, help="Repair model name, or none when --repair-budget 0.")
    parser.add_argument(
        "--parsed-error-model",
        required=True,
        help="Parsed-error model name, or none when --repair-budget 0.",
    )
    parser.add_argument("--coder-max-attempts", type=int, default=None)
    parser.add_argument("--repair-max-attempts", type=int, default=None)
    parser.add_argument("--repair-budget", type=int, required=True)
    parser.add_argument(
        "--run-timeout-sec",
        type=float,
        default=None,
        help="Wall-clock timeout for executing each generated simulation. Omit to disable; 0 also disables.",
    )
    parser.add_argument("--dataset-name", default="", help="Optional dataset name override for common artifact storage.")
    parser.add_argument(
        "--common-artifacts-root",
        default=str(COMMON_ARTIFACTS_ROOT),
        help="Root directory for shared common IR/context artifacts.",
    )
    parser.add_argument(
        "--exclude-ir",
        action="store_true",
        help="Disable the task IR path and run the dataset flow from raw prompt plus retrieved context only.",
    )
    parser.add_argument(
        "--raw-prompt-baseline",
        action="store_true",
        help="Run a pure raw-prompt baseline: no IR, no retrieval context, no repair loop.",
    )
    parser.add_argument(
        "--attempt1-exclude-inputs",
        default="",
        help="Optional Attempt-1 ablation inputs forwarded to run_case_full_flow.py.",
    )
    parser.add_argument(
        "--reuse-common-from-run",
        default="",
        help=(
            "Optional previous run directory whose common_ir.json/common_context.json "
            "should be reused by prompt id when possible."
        ),
    )
    parser.add_argument(
        "--reuse-common-case-prefix",
        default="",
        help=(
            "Optional source case prefix inside --reuse-common-from-run. "
            "If omitted, the source case is resolved by prompt-id suffix."
        ),
    )
    parser.add_argument(
        "--llm-reproducibility-config",
        default="",
        help="Optional JSON file that overrides the default LLM reproducibility settings.",
    )
    parser.add_argument(
        "--skip-existing",
        action="store_true",
        help="Skip prompts whose case directory already contains attempt_log.csv.",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help=(
            "Resume an interrupted dataset run safely: skip cases with a completion marker, "
            "and rerun incomplete case directories from scratch."
        ),
    )
    args = parser.parse_args()
    args.query_mode = normalize_query_mode(args.query_mode)
    return args


def numeric_stem_key(path: Path) -> tuple[int, str]:
    try:
        return (0, f"{int(path.stem):09d}")
    except ValueError:
        return (1, path.stem)


def discover_prompts(prompt_dir: Path, prompt_ids: str, limit: int) -> list[Path]:
    prompt_paths = sorted(prompt_dir.glob("*.txt"), key=numeric_stem_key)
    if not prompt_paths:
        raise FileNotFoundError(f"No .txt prompts found in {prompt_dir}")

    if prompt_ids.strip():
        wanted = {item.strip() for item in prompt_ids.split(",") if item.strip()}
        prompt_paths = [path for path in prompt_paths if path.stem in wanted]
        missing = sorted(wanted - {path.stem for path in prompt_paths})
        if missing:
            raise ValueError(f"Unknown prompt ids under {prompt_dir}: {', '.join(missing)}")

    if limit > 0:
        prompt_paths = prompt_paths[:limit]
    return prompt_paths


def resolve_source_case_dir(source_cases_root: Path, prompt_id: str, source_case_prefix: str) -> Path | None:
    if source_case_prefix.strip():
        candidate = source_cases_root / f"{source_case_prefix.strip()}_{prompt_id}"
        return candidate if candidate.is_dir() else None
    matches = sorted(path for path in source_cases_root.glob(f"*_{prompt_id}") if path.is_dir())
    if len(matches) == 1:
        return matches[0]
    return None


def copy_common_artifacts(source_case_dir: Path, target_case_dir: Path) -> bool:
    copied_any = False
    for name in ("common_ir.json", "common_context.json", "common_artifacts.meta.json"):
        source_path = source_case_dir / name
        if source_path.exists():
            shutil.copy2(source_path, target_case_dir / name)
            copied_any = True
    if copied_any:
        normalize_common_artifacts_in_place(target_case_dir)
    return copied_any


def normalize_common_artifacts_in_place(case_dir: Path) -> None:
    meta_path = case_dir / "common_artifacts.meta.json"
    if not meta_path.exists():
        return
    try:
        payload = json.loads(meta_path.read_text(encoding="utf-8"))
    except Exception:
        return
    if not isinstance(payload, dict):
        return

    index_dir = payload.pop("index_dir", "")
    ejc_input = payload.pop("ejc_input", "")
    retrieval_assets = payload.get("retrieval_assets")
    if not isinstance(retrieval_assets, dict):
        retrieval_assets = {}
    if index_dir and "index_dir" not in retrieval_assets:
        retrieval_assets["index_dir"] = index_dir
    if ejc_input and "ejc_input" not in retrieval_assets:
        retrieval_assets["ejc_input"] = ejc_input
    if retrieval_assets:
        payload["retrieval_assets"] = retrieval_assets

    meta_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def write_common_artifact_profile_manifest(
    *,
    profile_root: Path,
    framework: str,
    dataset_name: str,
    profile_name: str,
    ir_model: str,
    query_mode: str,
    source_type: str,
    top_k: int,
    context_top_k: int,
    use_ir: bool,
    use_retrieval: bool,
    retrieval_mode: str,
) -> None:
    profile_root.mkdir(parents=True, exist_ok=True)
    manifest_path = profile_root / "profile_manifest.json"
    payload = {
        "framework": framework,
        "dataset_name": dataset_name,
        "profile_name": profile_name,
        "ir_model": ir_model,
        "query_mode": query_mode,
        "use_ir": int(use_ir),
        "use_retrieval": int(use_retrieval),
        "retrieval_mode": retrieval_mode,
        "source_type": source_type,
        "top_k": int(top_k),
        "context_top_k": int(context_top_k) if use_retrieval else 0,
    }
    manifest_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def persist_common_artifacts(source_case_dir: Path, target_common_case_dir: Path) -> bool:
    normalize_common_artifacts_in_place(source_case_dir)
    copied_any = False
    for name in ("common_ir.json", "common_context.json", "common_artifacts.meta.json"):
        source_path = source_case_dir / name
        if source_path.exists():
            if not copied_any:
                target_common_case_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source_path, target_common_case_dir / name)
            copied_any = True
    return copied_any


def write_manifest_row(path: Path, row: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        with path.open(newline="", encoding="utf-8") as handle:
            reader = csv.DictReader(handle)
            existing_rows = list(reader)
            existing_fieldnames = reader.fieldnames or []
        if existing_fieldnames and existing_fieldnames != MANIFEST_FIELDNAMES:
            with path.open("w", newline="", encoding="utf-8") as handle:
                writer = csv.DictWriter(handle, fieldnames=MANIFEST_FIELDNAMES, extrasaction="ignore")
                writer.writeheader()
                writer.writerows(existing_rows)
    file_exists = path.exists() and path.stat().st_size > 0
    with path.open("a", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=MANIFEST_FIELDNAMES, extrasaction="ignore")
        if not file_exists:
            writer.writeheader()
        writer.writerow(row)


def maybe_write_llm_call_summaries(run_dir: Path, output_stream: TextIOBase) -> None:
    if not any((run_dir / "cases").glob("*/llm_calls.jsonl")):
        return
    cmd = [
        sys.executable,
        str(PIPELINE_ROOT / "summarize_llm_call_logs.py"),
        "--run-dir",
        str(run_dir),
    ]
    completed = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if completed.stdout.strip():
        emit(completed.stdout.strip(), output_stream)
    if completed.returncode != 0:
        emit(f"LLM call summary generation failed with return_code={completed.returncode}", output_stream)


def archive_case_llm_calls_before_reset(case_dir: Path, run_dir: Path) -> None:
    llm_call_log = case_dir / "llm_calls.jsonl"
    if not llm_call_log.exists():
        return
    archive_path = run_dir / "llm_calls_abandoned.jsonl"
    archived_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    with llm_call_log.open(encoding="utf-8", errors="replace") as source, archive_path.open(
        "a", encoding="utf-8"
    ) as target:
        for line in source:
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                record = {"raw_line": line.rstrip("\n")}
            record["abandoned"] = 1
            record["abandoned_at_utc"] = archived_at
            record["abandoned_reason"] = "case_dir_reset_before_resume_rerun"
            record["abandoned_case_dir"] = str(case_dir)
            target.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")


class TeeStream(TextIOBase):
    def __init__(self, terminal: Any, log_handle: Any) -> None:
        self._terminal = terminal
        self._log_handle = log_handle

    def write(self, text: str) -> int:
        self._terminal.write(text)
        self._terminal.flush()
        self._log_handle.write(text)
        self._log_handle.flush()
        return len(text)

    def flush(self) -> None:
        self._terminal.flush()
        self._log_handle.flush()

    def isatty(self) -> bool:
        isatty = getattr(self._terminal, "isatty", None)
        return bool(isatty()) if callable(isatty) else False

    @property
    def encoding(self) -> str:
        return getattr(self._terminal, "encoding", "utf-8")


def run_case_command(*, cmd: list[str], env: dict[str, str]) -> tuple[int, str]:
    completed = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    )
    return completed.returncode, completed.stdout


def last_output_line(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1][:500] if lines else ""


def load_attempt_rows(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    with path.open(newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def select_latest_case_row(rows: list[dict[str, str]], case_id: str) -> dict[str, str] | None:
    for row in reversed(rows):
        if row.get("case_id", "").strip() == case_id.strip():
            return row
    return None


def resolve_effective_models(args: argparse.Namespace, module_settings: dict[str, Any]) -> dict[str, str]:
    coder_model = args.coder_model.strip()
    ir_model = str(module_settings["effective_ir_model"])
    repair_model = str(module_settings["effective_repair_model"])
    parsed_error_model = str(module_settings["effective_parsed_error_model"])
    return {
        "coder_model": coder_model,
        "repair_model": repair_model,
        "parsed_error_model": parsed_error_model,
        "ir_model": ir_model,
    }


def format_final_case_status(case_dir: Path, case_id: str) -> tuple[str, str, str]:
    rows = load_attempt_rows(case_dir / "attempt_log.csv")
    row = select_latest_case_row(rows, case_id)
    if row is None:
        return "unknown", "unknown", ""
    return (
        row.get("build_status", "").strip() or "unknown",
        row.get("run_status", "").strip() or "unknown",
        row.get("variant", "").strip(),
    )


def summarize_final_status_counts(case_ids: list[str], cases_root: Path) -> dict[str, int]:
    build_ok = 0
    run_ok = 0
    missing = 0
    for case_id in case_ids:
        build_status, run_status, _ = format_final_case_status(cases_root / case_id, case_id)
        if build_status == "build_ok":
            build_ok += 1
        elif build_status == "unknown":
            missing += 1
        if run_status == "run_ok":
            run_ok += 1
    return {
        "build_ok": build_ok,
        "run_ok": run_ok,
        "missing": missing,
        "total": len(case_ids),
    }


def case_complete_marker(case_dir: Path) -> Path:
    return case_dir / "case_complete.json"


def case_is_complete(case_dir: Path) -> bool:
    return case_complete_marker(case_dir).exists() and (case_dir / "attempt_log.csv").exists()


def write_case_completion(case_dir: Path, row: dict[str, str]) -> None:
    marker = case_complete_marker(case_dir)
    payload = {
        "case_id": row["case_id"],
        "prompt_id": row["prompt_id"],
        "logged_at_utc": row["logged_at_utc"],
        "status": row["status"],
        "return_code": row["return_code"],
        "log_path": row["log_path"],
    }
    marker.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def emit(message: str, stream: Any) -> None:
    print(message, file=stream, flush=True)


def main() -> None:
    args = parse_args()
    if args.run_timeout_sec is not None and args.run_timeout_sec < 0:
        raise ValueError("--run-timeout-sec must be >= 0")
    args.llm_reproducibility_config = (
        args.llm_reproducibility_config
    )
    module_settings = normalize_module_settings(
        use_ir=args.use_ir,
        use_retrieval=args.use_retrieval,
        retrieval_mode=args.retrieval_mode,
        repair_budget=args.repair_budget,
        ir_model=args.ir_model,
        coder_model=args.coder_model,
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
    if not module_settings["use_ir"] and args.query_mode != "raw_prompt":
        raise ValueError("--use-ir 0 requires --query-mode raw_prompt.")
    if not module_settings["use_retrieval"] and args.query_mode != "raw_prompt":
        raise ValueError("--use-retrieval 0 requires --query-mode raw_prompt because retrieval query mode is unused.")
    resolved_llm_reproducibility_config = export_llm_reproducibility_config_env(args.llm_reproducibility_config)
    prompt_dir = Path(args.prompt_dir).expanduser().resolve()
    run_dir = Path(args.run_dir).expanduser().resolve()
    common_artifacts_root = Path(args.common_artifacts_root).expanduser().resolve()
    reuse_common_run_dir = Path(args.reuse_common_from_run).expanduser().resolve() if args.reuse_common_from_run.strip() else None
    reuse_common_cases_root = (reuse_common_run_dir / "cases") if reuse_common_run_dir is not None else None
    framework_root_value = args.framework_root.strip()
    if not framework_root_value:
        raise ValueError("--framework-root is required")
    framework_root = Path(framework_root_value).expanduser().resolve()
    prompts = discover_prompts(prompt_dir, args.prompt_ids, args.limit)

    run_dir.mkdir(parents=True, exist_ok=True)
    cases_root = run_dir / "cases"
    cases_root.mkdir(parents=True, exist_ok=True)
    manifest_path = run_dir / "run_manifest.csv"
    run_log_path = run_dir / "dataset_run.log"
    config_path = run_dir / "run_config.json"
    effective_llm_reproducibility_config_path = run_dir / "effective_llm_reproducibility_config.json"
    config_payload = dict(vars(args))
    config_payload["module_settings"] = module_settings
    config_payload["ir_model"] = str(module_settings["effective_ir_model"])
    config_payload["repair_model"] = str(module_settings["effective_repair_model"])
    config_payload["parsed_error_model"] = str(module_settings["effective_parsed_error_model"])
    config_payload["resolved_llm_reproducibility_config"] = (
        str(resolved_llm_reproducibility_config) if resolved_llm_reproducibility_config else ""
    )
    config_payload["effective_llm_reproducibility_config_path"] = str(effective_llm_reproducibility_config_path)
    config_path.write_text(json.dumps(config_payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    write_effective_llm_reproducibility_config(
        output_path=effective_llm_reproducibility_config_path,
        config_path=args.llm_reproducibility_config or None,
    )
    effective_models = resolve_effective_models(args, module_settings)
    effective_models_path = run_dir / "effective_models.json"
    effective_models_path.write_text(json.dumps(effective_models, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    dataset_name = args.dataset_name.strip() or infer_dataset_name_from_prompt_dir(prompt_dir)
    profile_name = common_artifact_profile_name(
        ir_model=effective_models["ir_model"],
        query_mode=args.query_mode,
        source_type=args.source_type,
        top_k=args.top_k,
        context_top_k=args.context_top_k,
        use_ir=bool(module_settings["use_ir"]),
        use_retrieval=bool(module_settings["use_retrieval"]),
        retrieval_mode=str(module_settings["retrieval_mode"]),
    )
    profile_root = common_artifact_profile_root(
        framework=args.framework,
        dataset_name=dataset_name,
        profile_name=profile_name,
        common_artifacts_root=common_artifacts_root,
    )
    write_common_artifact_profile_manifest(
        profile_root=profile_root,
        framework=args.framework,
        dataset_name=dataset_name,
        profile_name=profile_name,
        ir_model=effective_models["ir_model"],
        query_mode=args.query_mode,
        source_type=args.source_type,
        top_k=args.top_k,
        context_top_k=args.context_top_k,
        use_ir=bool(module_settings["use_ir"]),
        use_retrieval=bool(module_settings["use_retrieval"]),
        retrieval_mode=str(module_settings["retrieval_mode"]),
    )

    generated_run_label = clean_run_label(
        dataset_name=dataset_name,
        framework=args.framework,
        use_ir=bool(module_settings["use_ir"]),
        use_retrieval=bool(module_settings["use_retrieval"]),
        repair_budget=int(module_settings["repair_budget"]),
        retrieval_mode=str(module_settings["retrieval_mode"]),
        ir_model=effective_models["ir_model"],
        coder_model=effective_models["coder_model"],
        repair_model=effective_models["repair_model"],
        parsed_error_model=effective_models["parsed_error_model"],
        source_type=args.source_type,
        top_k=args.top_k,
        context_top_k=args.context_top_k,
    )
    case_prefix = args.case_prefix.strip() or generated_run_label
    config_payload["clean_run_label"] = generated_run_label
    config_payload["case_prefix"] = case_prefix
    config_path.write_text(json.dumps(config_payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    base_env = dict(os.environ)
    if not module_settings["use_ir"]:
        base_env.pop("MIRACLE_IR_MODEL", None)
    else:
        base_env["MIRACLE_IR_MODEL"] = effective_models["ir_model"]

    with run_log_path.open("w", encoding="utf-8") as run_log_handle:
        output_stream = TeeStream(sys.stderr, run_log_handle)
        emit("Effective models:", output_stream)
        emit(f"  ir_model: {effective_models['ir_model']}", output_stream)
        emit(f"  parsed_error_model: {effective_models['parsed_error_model']}", output_stream)
        emit(f"  coder_model: {effective_models['coder_model']}", output_stream)
        emit(f"  repair_model: {effective_models['repair_model']}", output_stream)
        emit(f"  dataset_name: {dataset_name}", output_stream)
        emit(f"  common_artifact_profile: {profile_name}", output_stream)
        emit(
            "Module settings: "
            f"use_ir={int(module_settings['use_ir'])} "
            f"use_retrieval={int(module_settings['use_retrieval'])} "
            f"retrieval_mode={module_settings['retrieval_mode']} "
            f"repair_budget={module_settings['repair_budget']}",
            output_stream,
        )
        run_started_at = time.perf_counter()
        case_ids = [f"{case_prefix}_{prompt_path.stem}" for prompt_path in prompts]
        progress_bar = (
            tqdm(prompts, total=len(prompts), desc="MIRACLE", unit="case", dynamic_ncols=True, file=output_stream)
            if tqdm
            else None
        )
        iterator = progress_bar if progress_bar is not None else prompts
        for prompt_path in iterator:
            prompt_id = prompt_path.stem
            case_id = f"{case_prefix}_{prompt_id}"
            case_dir = cases_root / case_id
            attempt_log = case_dir / "attempt_log.csv"
            if args.resume and case_is_complete(case_dir):
                final_build_status, final_run_status, final_variant = format_final_case_status(case_dir, case_id)
                if progress_bar is not None:
                    progress_bar.set_postfix_str(f"{prompt_id}: skipped {final_build_status}/{final_run_status}")
                emit(
                    f"{case_id}: skipped (complete) | final_build={final_build_status} | "
                    f"final_run={final_run_status}"
                    + (f" | final_variant={final_variant}" if final_variant else ""),
                    output_stream,
                )
                continue
            if args.skip_existing and attempt_log.exists():
                final_build_status, final_run_status, final_variant = format_final_case_status(case_dir, case_id)
                if progress_bar is not None:
                    progress_bar.set_postfix_str(f"{prompt_id}: skipped {final_build_status}/{final_run_status}")
                emit(
                    f"{case_id}: skipped (attempt_log exists) | final_build={final_build_status} | "
                    f"final_run={final_run_status}"
                    + (f" | final_variant={final_variant}" if final_variant else ""),
                    output_stream,
                )
                continue
            if case_dir.exists():
                archive_case_llm_calls_before_reset(case_dir, run_dir)
                shutil.rmtree(case_dir)
            case_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(prompt_path, case_dir / "prompt.txt")
            reused_common = False
            common_case_dir = common_artifact_case_root(
                framework=args.framework,
                dataset_name=dataset_name,
                profile_name=profile_name,
                prompt_id=prompt_id,
                common_artifacts_root=common_artifacts_root,
            )
            if common_case_dir.is_dir():
                reused_common = copy_common_artifacts(common_case_dir, case_dir)
            if reuse_common_cases_root is not None:
                source_case_dir = resolve_source_case_dir(
                    reuse_common_cases_root,
                    prompt_id,
                    args.reuse_common_case_prefix,
                )
                if source_case_dir is not None and not reused_common:
                    reused_common = copy_common_artifacts(source_case_dir, case_dir)

            case_started_at = time.perf_counter()
            cmd = [
                sys.executable,
                str(PIPELINE_ROOT / "run_case_full_flow.py"),
                "--case-id",
                case_id,
                "--case-dir",
                str(case_dir),
                "--framework",
                args.framework,
                "--framework-root",
                str(framework_root),
                "--source-type",
                args.source_type,
                "--query-mode",
                args.query_mode,
                "--use-ir",
                str(int(module_settings["use_ir"])),
                "--use-retrieval",
                str(int(module_settings["use_retrieval"])),
                "--retrieval-mode",
                str(module_settings["retrieval_mode"]),
                "--top-k",
                str(args.top_k),
                "--context-top-k",
                str(args.context_top_k),
                "--evidence-sections",
                args.evidence_sections,
                "--repair-budget",
                str(module_settings["repair_budget"]),
                "--ir-model",
                effective_models["ir_model"],
                "--model",
                effective_models["coder_model"],
                "--repair-model",
                effective_models["repair_model"],
                "--parsed-error-model",
                effective_models["parsed_error_model"],
            ]
            if args.coder_max_attempts is not None:
                cmd.extend(["--coder-max-attempts", str(args.coder_max_attempts)])
            if args.repair_max_attempts is not None:
                cmd.extend(["--repair-max-attempts", str(args.repair_max_attempts)])
            if args.run_timeout_sec is not None:
                cmd.extend(["--run-timeout-sec", str(args.run_timeout_sec)])
            if not reused_common:
                cmd.append("--force-rebuild-common")
            if args.index_dir.strip():
                cmd.extend(["--index-dir", args.index_dir.strip()])
            if args.ejc_input.strip():
                cmd.extend(["--ejc-input", args.ejc_input.strip()])
            if args.exclude_ir:
                cmd.append("--exclude-ir")
            if args.raw_prompt_baseline:
                cmd.append("--raw-prompt-baseline")
            if args.attempt1_exclude_inputs.strip():
                cmd.extend(["--attempt1-exclude-inputs", args.attempt1_exclude_inputs.strip()])
            if args.llm_reproducibility_config.strip():
                cmd.extend(["--llm-reproducibility-config", args.llm_reproducibility_config.strip()])

            return_code, combined_output = run_case_command(cmd=cmd, env=base_env)

            completed_ok = return_code == 0 and attempt_log.exists()
            elapsed_s = time.perf_counter() - case_started_at
            manifest_row = {
                "logged_at_utc": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
                "prompt_id": prompt_id,
                "case_id": case_id,
                "prompt_path": str(prompt_path),
                "case_dir": str(case_dir),
                "return_code": str(return_code),
                "status": "ok" if completed_ok else "failed",
                "error": "" if completed_ok else last_output_line(combined_output),
                "elapsed_s": f"{elapsed_s:.6f}",
                "log_path": str(run_log_path),
                "llm_call_log_path": str(case_dir / "llm_calls.jsonl"),
            }
            write_manifest_row(manifest_path, manifest_row)
            persist_common_artifacts(case_dir, common_case_dir)
            if completed_ok:
                write_case_completion(case_dir, manifest_row)
            else:
                marker = case_complete_marker(case_dir)
                if marker.exists():
                    marker.unlink()
            final_build_status, final_run_status, final_variant = format_final_case_status(case_dir, case_id)
            if progress_bar is not None:
                progress_bar.set_postfix_str(
                    f"{prompt_id}: {manifest_row['status']} {final_build_status}/{final_run_status} ({elapsed_s:.1f}s)"
                )
            emit(
                f"{case_id}: {manifest_row['status']} | final_build={final_build_status} | "
                f"final_run={final_run_status}"
                + (f" | final_variant={final_variant}" if final_variant else ""),
                output_stream,
            )

        if progress_bar is not None:
            progress_bar.close()
        total_elapsed_s = time.perf_counter() - run_started_at
        totals = summarize_final_status_counts(case_ids, cases_root)
        emit(
            f"Final build success: {totals['build_ok']}/{totals['total']} | "
            f"Final run success: {totals['run_ok']}/{totals['total']}",
            output_stream,
        )
        if totals["missing"]:
            emit(f"Cases with missing final status: {totals['missing']}", output_stream)
        maybe_write_llm_call_summaries(run_dir, output_stream)
        emit(f"Dataset run completed in {total_elapsed_s:.1f}s", output_stream)


if __name__ == "__main__":
    main()
