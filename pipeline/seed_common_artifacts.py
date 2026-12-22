from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

from build_attempt0_context import (
    DEFAULT_VECTOR_MODEL,
    build_attempt0_package_from_resources,
    load_attempt0_resources,
    normalize_query_mode,
)
from dataset_layout import (
    COMMON_ARTIFACTS_ROOT,
    common_artifact_case_root,
    common_artifact_profile_name,
    common_artifact_profile_root,
    infer_dataset_name_from_prompt_dir,
)
from frameworks import FRAMEWORK_NAMES, get_framework_spec
from llm_request_settings import (
    export_llm_call_log_env,
    export_llm_reproducibility_config_env,
    maybe_write_llm_request_settings_log,
    resolve_llm_reproducibility_settings,
    write_effective_llm_reproducibility_config,
)
from src.ejc_core import create_openrouter_client, make_ir
from src import settings


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Batch-generate common task IR and Attempt-0 retrieval context artifacts for a framework dataset."
    )
    parser.add_argument("--prompt-dir", required=True, help="Directory containing .txt prompt files.")
    parser.add_argument(
        "--framework",
        default="ns3",
        choices=FRAMEWORK_NAMES,
        help="Framework namespace used to resolve retrieval assets.",
    )
    parser.add_argument(
        "--dataset-name",
        default="",
        help="Optional dataset name override. Defaults to the prompt directory's parent dataset folder name.",
    )
    parser.add_argument(
        "--common-artifacts-root",
        default=str(COMMON_ARTIFACTS_ROOT),
        help="Root directory where common artifacts are stored.",
    )
    parser.add_argument(
        "--profile-name",
        default="",
        help="Optional explicit profile directory name. Defaults to a name derived from IR/retrieval settings.",
    )
    parser.add_argument(
        "--prompt-ids",
        default="",
        help="Optional comma-separated prompt stems to seed, for example 1,2,3.",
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
        help="Retrieval source type used to build Attempt-0 context.",
    )
    parser.add_argument(
        "--ir-model",
        required=True,
        help="Model used to generate the task IR, or none when --use-ir 0.",
    )
    parser.add_argument(
        "--use-ir",
        choices=("0", "1"),
        default="1",
        help="Set to 1 to generate/use task IR; set to 0 for raw-prompt retrieval artifacts.",
    )
    parser.add_argument(
        "--use-retrieval",
        choices=("0", "1"),
        default="1",
        help="Set to 1 to build retrieval context; set to 0 to seed IR-only artifacts.",
    )
    parser.add_argument(
        "--query-mode",
        required=True,
        help="Attempt-0 query mode. Canonical values: raw_prompt, ir_only, raw_plus_ir.",
    )
    parser.add_argument(
        "--retrieval-mode",
        required=True,
        choices=("none", "hybrid", "sparse", "dense"),
        help="Retrieval algorithm used to build Attempt-0 context. Use none when --use-retrieval 0.",
    )
    parser.add_argument("--top-k", type=int, default=10, help="Stage-1 fused shortlist size.")
    parser.add_argument("--context-top-k", type=int, default=3, help="Compact context record count.")
    parser.add_argument("--sparse-k", type=int, default=settings.SPARSE_POOL, help="Sparse retrieval candidate count.")
    parser.add_argument("--vector-k", type=int, default=settings.DENSE_POOL, help="Vector retrieval candidate count.")
    parser.add_argument(
        "--vector-model",
        default=DEFAULT_VECTOR_MODEL,
        help="SentenceTransformer model used for retrieval reranking.",
    )
    parser.add_argument("--max-apis-per-record", type=int, default=8)
    parser.add_argument("--max-docs-per-record", type=int, default=4)
    parser.add_argument("--max-code-units-per-record", type=int, default=4)
    parser.add_argument("--index-dir", default="", help="Optional Stage-1 index directory override.")
    parser.add_argument("--ejc-input", default="", help="Optional EJC JSONL override.")
    parser.add_argument(
        "--overwrite-existing",
        action="store_true",
        help="Regenerate existing common_ir/common_context/meta files instead of skipping them.",
    )
    parser.add_argument(
        "--llm-reproducibility-config",
        default="",
        help="Optional JSON file that overrides the default LLM reproducibility settings.",
    )
    parser.add_argument(
        "--llm-call-log",
        default="",
        help="Optional append-only JSONL path for IR-generation timing/token/cost metadata. Defaults to <profile>/llm_calls.jsonl.",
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


def write_profile_manifest(
    *,
    profile_root: Path,
    framework: str,
    dataset_name: str,
    profile_name: str,
    ir_model: str,
    query_mode: str,
    use_ir: bool,
    use_retrieval: bool,
    retrieval_mode: str,
    source_type: str,
    top_k: int,
    context_top_k: int,
) -> None:
    profile_root.mkdir(parents=True, exist_ok=True)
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
    (profile_root / "profile_manifest.json").write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def main() -> None:
    args = parse_args()
    llm_reproducibility_config = args.llm_reproducibility_config
    export_llm_reproducibility_config_env(llm_reproducibility_config)
    prompt_dir = Path(args.prompt_dir).expanduser().resolve()
    common_artifacts_root = Path(args.common_artifacts_root).expanduser().resolve()
    dataset_name = args.dataset_name.strip() or infer_dataset_name_from_prompt_dir(prompt_dir)
    use_ir = args.use_ir == "1"
    use_retrieval = args.use_retrieval == "1"
    if use_retrieval and args.retrieval_mode == "none":
        raise ValueError("--use-retrieval 1 requires --retrieval-mode hybrid, sparse, or dense.")
    if not use_retrieval and args.retrieval_mode != "none":
        raise ValueError("--use-retrieval 0 requires --retrieval-mode none.")
    if not use_ir and args.query_mode != "raw_prompt":
        raise ValueError("--use-ir 0 requires --query-mode raw_prompt.")
    if not use_ir and args.ir_model.strip().lower() not in {"none", "ir_none", "none_raw_prompt"}:
        raise ValueError("--use-ir 0 requires --ir-model none.")
    profile_name = args.profile_name.strip() or common_artifact_profile_name(
        ir_model=args.ir_model,
        query_mode=args.query_mode,
        source_type=args.source_type,
        top_k=args.top_k,
        context_top_k=args.context_top_k,
        use_ir=use_ir,
        use_retrieval=use_retrieval,
        retrieval_mode=args.retrieval_mode,
    )
    profile_root = common_artifact_profile_root(
        framework=args.framework,
        dataset_name=dataset_name,
        profile_name=profile_name,
        common_artifacts_root=common_artifacts_root,
    )
    write_profile_manifest(
        profile_root=profile_root,
        framework=args.framework,
        dataset_name=dataset_name,
        profile_name=profile_name,
        ir_model=args.ir_model,
        query_mode=args.query_mode,
        use_ir=use_ir,
        use_retrieval=use_retrieval,
        retrieval_mode=args.retrieval_mode,
        source_type=args.source_type,
        top_k=args.top_k,
        context_top_k=args.context_top_k,
    )
    write_effective_llm_reproducibility_config(
        output_path=profile_root / "effective_llm_reproducibility_config.json",
        config_path=llm_reproducibility_config or None,
    )
    llm_call_log = Path(args.llm_call_log).expanduser().resolve() if args.llm_call_log.strip() else profile_root / "llm_calls.jsonl"
    export_llm_call_log_env(llm_call_log)

    prompt_paths = discover_prompts(prompt_dir, args.prompt_ids, args.limit)
    framework_spec = get_framework_spec(args.framework)
    framework_contract = framework_spec.generation_contract()
    framework_name = framework_spec.display_name if framework_contract.strip() else ""
    resources = (
        load_attempt0_resources(
            framework=args.framework,
            source_type=args.source_type,
            retrieval_mode=args.retrieval_mode,
            vector_model=args.vector_model,
            index_dir=args.index_dir.strip() or None,
            ejc_input=args.ejc_input.strip() or None,
        )
        if use_retrieval
        else None
    )
    ir_client = create_openrouter_client(stage="ir") if use_ir else None

    seeded = 0
    skipped = 0
    for prompt_path in prompt_paths:
        prompt_id = prompt_path.stem
        prompt_text = prompt_path.read_text(encoding="utf-8")
        case_root = common_artifact_case_root(
            framework=args.framework,
            dataset_name=dataset_name,
            profile_name=profile_name,
            prompt_id=prompt_id,
            common_artifacts_root=common_artifacts_root,
        )
        case_root.mkdir(parents=True, exist_ok=True)

        ir_path = case_root / "common_ir.json"
        context_path = case_root / "common_context.json"
        meta_path = case_root / "common_artifacts.meta.json"

        if (
            not args.overwrite_existing
            and ((not use_ir) or ir_path.exists())
            and context_path.exists()
            and meta_path.exists()
        ):
            skipped += 1
            print(f"skip {prompt_id}")
            continue

        ir_payload = None
        if use_ir:
            ir_payload = make_ir(
                client=ir_client,
                prompt_text=prompt_text,
                model=args.ir_model,
                framework_name=framework_name,
                framework_contract=framework_contract,
                llm_call_log=llm_call_log,
                llm_call_metadata={
                    "case_id": f"{dataset_name}_{prompt_id}",
                    "prompt_id": prompt_id,
                    "dataset_name": dataset_name,
                    "profile_name": profile_name,
                    "artifact": str(ir_path),
                },
            )
            ir_path.write_text(json.dumps(ir_payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            maybe_write_llm_request_settings_log(
                log_path=case_root / "common_ir_request_settings.json",
                resolved_settings=resolve_llm_reproducibility_settings(
                    model=args.ir_model,
                    base_url=ir_client["base_url"],
                    stage="ir",
                    config_path=llm_reproducibility_config or None,
                ),
                stage="ir",
            )
        elif ir_path.exists():
            ir_path.unlink()

        if use_retrieval:
            context_payload = build_attempt0_package_from_resources(
                prompt=prompt_text,
                ir_payload=ir_payload,
                query_mode=args.query_mode,
                retrieval_mode=args.retrieval_mode,
                top_k=args.top_k,
                context_top_k=args.context_top_k,
                sparse_k=args.sparse_k,
                vector_k=args.vector_k,
                max_apis_per_record=args.max_apis_per_record,
                max_docs_per_record=args.max_docs_per_record,
                max_code_units_per_record=args.max_code_units_per_record,
                resources=resources,
            )
        else:
            context_payload = {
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
        context_path.write_text(json.dumps(context_payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

        meta = {
            "prompt_sha256": hashlib.sha256(prompt_text.encode("utf-8")).hexdigest(),
            "raw_prompt_baseline": 0,
            "framework": args.framework,
            "dataset_name": dataset_name,
            "profile_name": profile_name,
            "source_type": args.source_type,
            "query_mode": args.query_mode if use_retrieval else "none",
            "use_ir": int(use_ir),
            "use_retrieval": int(use_retrieval),
            "retrieval_mode": args.retrieval_mode,
            "top_k": int(args.top_k),
            "context_top_k": int(args.context_top_k) if use_retrieval else 0,
            "ir_enabled": int(use_ir),
            "ir_model": args.ir_model,
            "framework_contract_sha256": hashlib.sha256(framework_contract.encode("utf-8")).hexdigest()
            if framework_contract
            else "",
            "retrieval_assets": {
                "index_dir": str(resources["index_dir"]) if resources is not None else "",
                "ejc_input": str(resources["ejc_input"]) if resources is not None else "",
            },
        }
        meta_path.write_text(json.dumps(meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        seeded += 1
        print(f"seeded {prompt_id}")

    print(f"done | seeded={seeded} skipped={skipped} total={len(prompt_paths)}")


if __name__ == "__main__":
    main()
