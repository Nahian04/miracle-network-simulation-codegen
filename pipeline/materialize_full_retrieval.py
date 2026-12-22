from __future__ import annotations

import argparse
import json
import os
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path
from typing import Any

from frameworks import FRAMEWORK_NAMES, FrameworkSpec, get_framework_spec
from llm_request_settings import (
    default_transport_retries,
    export_llm_reproducibility_config_env,
    write_effective_llm_reproducibility_config,
)
from src.ejc_core import (
    DEFAULT_CONTEXT_MODEL,
    create_openrouter_client,
    extract_code_units,
    filter_apis,
    make_ejc,
    read_raw_source,
    save_jsonl,
    validate_ejc,
)


PIPELINE_ROOT = Path(__file__).resolve().parent
THREAD_STATE = threading.local()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build full-domain retrieval EJC records using the LLM EJC generator."
    )
    parser.add_argument(
        "--framework",
        default="ns3",
        choices=FRAMEWORK_NAMES,
        help="Framework namespace for source types, asset names, and EJC framework labels.",
    )
    parser.add_argument(
        "--framework-corpus",
        default="",
        help="Combined framework corpus JSONL containing local/example/source/api/official rows.",
    )
    parser.add_argument(
        "--community-corpus",
        default="",
        help="Optional supplemental community corpus JSONL, e.g. Stack Overflow.",
    )
    parser.add_argument(
        "--output",
        default="",
        help="Output framework retrieval JSONL path. Defaults to ejc/<framework>_retrieval_full.jsonl.",
    )
    parser.add_argument(
        "--model",
        default=DEFAULT_CONTEXT_MODEL,
        help="LLM model name used for EJC generation.",
    )
    parser.add_argument(
        "--max-workers",
        type=int,
        default=4,
        help="Concurrent EJC workers.",
    )
    parser.add_argument(
        "--max-attempts",
        type=int,
        default=None,
        help="Per-row EJC retry budget.",
    )
    parser.add_argument(
        "--request-timeout",
        type=int,
        default=90,
        help="Per-request timeout in seconds.",
    )
    parser.add_argument(
        "--heartbeat-seconds",
        type=int,
        default=30,
        help="How often to print pending progress while waiting.",
    )
    parser.add_argument(
        "--failed-output",
        default=None,
        help="Optional JSONL log for failed rows. Defaults to <output>.failed.jsonl.",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Ignore any existing output rows and rebuild from scratch.",
    )
    parser.add_argument(
        "--path-rewrite",
        action="append",
        default=[],
        metavar="FROM=TO",
        help=(
            "Rewrite local source path prefixes before reading files. "
            "May be repeated. Example: "
            "'<LOCAL_PATH>/ns3_41_safe/ns-allinone-3.41/ns-3.41=$NS3_ROOT'."
        ),
    )
    parser.add_argument(
        "--llm-reproducibility-config",
        default="",
        help="Optional JSON file that overrides the default LLM reproducibility settings.",
    )
    return parser.parse_args()


def default_framework_corpus_path(framework: str) -> Path:
    return PIPELINE_ROOT / "corpora" / f"{framework}_framework_corpus.jsonl"


def default_stackoverflow_corpus_path(framework: str) -> Path:
    return PIPELINE_ROOT / "corpora" / f"{framework}_stackoverflow_corpus.jsonl"


def resolve_framework_corpus_path(args: argparse.Namespace) -> Path:
    raw = args.framework_corpus.strip()
    if raw:
        return Path(raw).expanduser().resolve()
    return default_framework_corpus_path(args.framework).expanduser().resolve()


def local_source_types(framework_spec: FrameworkSpec) -> set[str]:
    return framework_spec.local_source_types()


def official_source_type(framework_spec: FrameworkSpec) -> str:
    return framework_spec.official_source_type()


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON in {path} line {line_number}: {exc}") from exc
    return rows


def append_jsonl_row(path: Path, row: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=True) + "\n")


def append_failure_row(path: Path, row: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=True) + "\n")


def load_existing_rows(path: Path) -> dict[str, dict[str, Any]]:
    if not path.exists():
        return {}
    rows: dict[str, dict[str, Any]] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        rows[str(row["id"])] = row
    return rows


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


def strip_chunk_suffix(text: str) -> str:
    import re

    return re.sub(r"\s+chunk\s+\d+\s*$", "", str(text).strip(), flags=re.IGNORECASE)


def slugify(value: str) -> str:
    import re

    return re.sub(r"[^A-Za-z0-9_.-]+", "_", value).strip("_") or "item"


def row_source_locator(row: dict[str, Any]) -> str:
    metadata = dict(row.get("metadata", {}))
    for key in ("source_path", "example_path", "api_path", "doc_path", "source_impl_path"):
        value = str(metadata.get(key, "")).strip()
        if value:
            return value
    return str(row.get("source_name", "")).strip() or strip_chunk_suffix(str(row.get("title", "")).strip())


def parse_path_rewrites(raw_rewrites: list[str]) -> list[tuple[str, str]]:
    rewrites: list[tuple[str, str]] = []
    for raw in raw_rewrites:
        if "=" not in raw:
            raise ValueError(f"--path-rewrite must use FROM=TO form, got: {raw}")
        source_prefix, target_prefix = raw.split("=", 1)
        source_prefix = os.path.expandvars(source_prefix.strip()).rstrip("/")
        target_prefix = os.path.expandvars(target_prefix.strip()).rstrip("/")
        if not source_prefix or not target_prefix:
            raise ValueError(f"--path-rewrite requires non-empty FROM and TO, got: {raw}")
        rewrites.append((source_prefix, str(Path(target_prefix).expanduser().resolve())))
    return sorted(rewrites, key=lambda item: len(item[0]), reverse=True)


def apply_path_rewrites(locator: str, rewrites: list[tuple[str, str]]) -> str:
    expanded = os.path.expandvars(str(locator).strip())
    for source_prefix, target_prefix in rewrites:
        if expanded == source_prefix:
            return target_prefix
        if expanded.startswith(source_prefix + "/"):
            return target_prefix + expanded[len(source_prefix) :]
    return expanded


def infer_retrieval_tier(source_type: str, framework_spec: FrameworkSpec) -> str:
    if source_type in local_source_types(framework_spec):
        return "local"
    if source_type == official_source_type(framework_spec):
        return "official"
    if source_type == "stackoverflow":
        return "community"
    return "other"


def merge_local_code_rows(rows: list[dict[str, Any]], framework_spec: FrameworkSpec) -> list[dict[str, Any]]:
    grouped: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    passthrough: list[dict[str, Any]] = []
    local_types = local_source_types(framework_spec)

    for row in rows:
        source_type = str(row.get("source_type", "")).strip()
        source_name = row_source_locator(row)
        module = str(row.get("module", "")).strip()
        if source_type in local_types and source_name:
            grouped.setdefault((source_type, source_name, module), []).append(row)
        else:
            passthrough.append(row)

    merged: list[dict[str, Any]] = []
    for (source_type, source_name, module), group_rows in grouped.items():
        ordered = sorted(group_rows, key=lambda item: int(dict(item.get("metadata", {})).get("chunk_index", 0) or 0))
        head = dict(ordered[0])
        merged_text = "\n\n".join(
            str(item.get("text", "")).strip() for item in ordered if str(item.get("text", "")).strip()
        )
        merged_tags = dedupe_preserve(
            [str(tag).strip() for item in ordered for tag in item.get("tags", []) if str(tag).strip()]
        )
        merged_metadata = dict(head.get("metadata", {}))
        merged_metadata["merged_chunk_indexes"] = [
            int(dict(item.get("metadata", {})).get("chunk_index", 0) or 0) for item in ordered
        ]
        merged_metadata["merged_chunk_count"] = len(ordered)
        merged_metadata["chunk_index"] = 0
        merged_title = strip_chunk_suffix(str(head.get("title", "")).strip())
        merged.append(
            {
                **head,
                "source_type": source_type,
                "source_name": source_name,
                "title": merged_title,
                "module": module,
                "text": merged_text,
                "tags": merged_tags,
                "metadata": merged_metadata,
            }
        )
    return passthrough + merged


def stable_row_id(row: dict[str, Any]) -> str:
    source_type = str(row.get("source_type", "")).strip()
    source_name = row_source_locator(row)
    title = strip_chunk_suffix(str(row.get("title", "")).strip())
    chunk_index = int(dict(row.get("metadata", {})).get("chunk_index", 0) or 0)
    return slugify(f"{source_type}_{source_name}_{chunk_index}_{title}")[:160]


def build_final_metadata(row: dict[str, Any], source_name: str, title: str) -> dict[str, Any]:
    metadata = dict(row.get("metadata", {}))
    return {
        "source_name": source_name,
        "title": title,
        "url": str(row.get("url", "")).strip(),
        "version": str(row.get("version", "")).strip(),
        "module": str(row.get("module", "")).strip(),
        "tags": [str(tag).strip() for tag in row.get("tags", []) if str(tag).strip()],
        "old_metadata": metadata,
    }


def build_local_source_spec(
    row: dict[str, Any],
    framework_spec: FrameworkSpec,
    path_rewrites: list[tuple[str, str]],
) -> dict[str, Any]:
    source_type = str(row.get("source_type", "")).strip()
    source_path = Path(apply_path_rewrites(row_source_locator(row), path_rewrites)).expanduser().resolve()
    title = strip_chunk_suffix(str(row.get("title", "")).strip())
    row_id = stable_row_id(row)
    source = read_raw_source(
        source_path=source_path,
        source_type=source_type,
        framework=framework_spec.display_name,
        source_id=row_id,
        title=title,
    )
    return {
        "id": row_id,
        "final_source_type": source_type,
        "source": source,
        "metadata": build_final_metadata(row, str(source_path), title),
    }


def build_doclike_source_spec(row: dict[str, Any], framework_spec: FrameworkSpec) -> dict[str, Any]:
    source_name = row_source_locator(row)
    title = strip_chunk_suffix(str(row.get("title", "")).strip())
    row_id = stable_row_id(row)
    raw_meta = dict(row.get("metadata", {}))
    raw_path = str(raw_meta.get("raw_path", "")).strip()
    suffix = Path(raw_path).suffix or Path(source_name).suffix or ".txt"
    source = {
        "source_id": row_id,
        "framework": framework_spec.display_name,
        "source_type": "doc",
        "path": raw_path or source_name,
        "title": title or source_name,
        "raw_text": str(row.get("text", "")),
        "metadata": {
            "file_name": Path(raw_path or source_name or title).name,
            "suffix": suffix,
        },
    }
    return {
        "id": row_id,
        "final_source_type": str(row.get("source_type", "")).strip(),
        "source": source,
        "metadata": build_final_metadata(row, source_name, title),
    }


def build_source_specs(
    rows: list[dict[str, Any]],
    framework_spec: FrameworkSpec,
    path_rewrites: list[tuple[str, str]],
) -> list[dict[str, Any]]:
    specs: list[dict[str, Any]] = []
    local_types = local_source_types(framework_spec)
    for row in rows:
        source_type = str(row.get("source_type", "")).strip()
        if source_type in local_types:
            specs.append(build_local_source_spec(row, framework_spec, path_rewrites))
        else:
            specs.append(build_doclike_source_spec(row, framework_spec))
    return specs


def ensure_unique_spec_ids(specs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: dict[str, int] = {}
    for spec in specs:
        base_id = str(spec["id"]).strip()
        count = seen.get(base_id, 0)
        if count == 0:
            seen[base_id] = 1
            continue
        new_id = f"{base_id}_{count + 1}"
        seen[base_id] = count + 1
        spec["id"] = new_id
        spec["source"]["source_id"] = new_id
    return specs


def merge_preserving_existing_order(
    existing_rows: dict[str, dict[str, Any]],
    specs: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    ordered: list[dict[str, Any]] = []
    seen: set[str] = set()
    for spec in specs:
        row = existing_rows.get(spec["id"])
        if row is None:
            continue
        ordered.append(row)
        seen.add(spec["id"])
    for row_id, row in existing_rows.items():
        if row_id in seen:
            continue
        ordered.append(row)
    return ordered


def get_thread_client() -> dict[str, str]:
    client = getattr(THREAD_STATE, "client", None)
    if client is None:
        client = create_openrouter_client()
        THREAD_STATE.client = client
    return client


def verify_verbatim_code_units(code_units: dict[str, str], source_text: str, source_label: str) -> None:
    bad_units = [key for key, value in code_units.items() if value not in source_text]
    if bad_units:
        raise RuntimeError(f"Non-verbatim code_units detected for {source_label}: {bad_units}")


def process_spec(spec: dict[str, Any], model: str, max_attempts: int, framework_spec: FrameworkSpec) -> dict[str, Any]:
    source = dict(spec["source"])
    final_source_type = str(spec["final_source_type"]).strip()
    is_doclike = final_source_type not in local_source_types(framework_spec)
    code_units = {} if is_doclike else extract_code_units(source)
    if not is_doclike:
        verify_verbatim_code_units(code_units, str(source["raw_text"]), str(source.get("path", source["source_id"])))

    ejc = make_ejc(
        client=get_thread_client(),
        source=source,
        model=model,
        max_attempts=max_attempts,
        code_units_override=code_units,
    )
    ejc["id"] = spec["id"]
    ejc["framework"] = framework_spec.display_name
    ejc["source_type"] = final_source_type
    ejc["apis"] = filter_apis(ejc["apis"], str(source["raw_text"]))
    ejc["code_units"] = code_units
    normalized = validate_ejc(ejc, allow_empty_code_units=is_doclike)
    normalized["retrieval_tier"] = infer_retrieval_tier(final_source_type, framework_spec)
    normalized["metadata"] = spec["metadata"]

    if not is_doclike:
        verify_verbatim_code_units(
            normalized["code_units"],
            str(source["raw_text"]),
            str(source.get("path", source["source_id"])),
        )
    return normalized


def main() -> None:
    args = parse_args()
    llm_reproducibility_config = args.llm_reproducibility_config
    export_llm_reproducibility_config_env(llm_reproducibility_config)
    if args.max_workers < 1:
        raise ValueError("--max-workers must be at least 1")
    if args.request_timeout < 1:
        raise ValueError("--request-timeout must be at least 1")
    if args.heartbeat_seconds < 1:
        raise ValueError("--heartbeat-seconds must be at least 1")
    effective_max_attempts = args.max_attempts or default_transport_retries(
        llm_reproducibility_config or None,
        stage="ejc",
    )
    if effective_max_attempts < 1:
        raise ValueError("--max-attempts must be at least 1")

    framework_spec = get_framework_spec(args.framework)
    framework_corpus = resolve_framework_corpus_path(args)
    community_raw = (args.community_corpus or "").strip()
    if community_raw:
        community_corpus = Path(community_raw).expanduser().resolve()
    else:
        default_community = default_stackoverflow_corpus_path(args.framework).expanduser().resolve()
        community_corpus = default_community if default_community.exists() else None
    output_path = (
        Path(args.output).expanduser().resolve()
        if args.output.strip()
        else framework_spec.default_ejc_path(pipeline_root=PIPELINE_ROOT, source_type="full").resolve()
    )
    failed_output = (
        Path(args.failed_output).expanduser().resolve()
        if args.failed_output
        else output_path.with_suffix(output_path.suffix + ".failed.jsonl")
    )
    os.environ["OPENROUTER_HTTP_TIMEOUT"] = str(args.request_timeout)
    write_effective_llm_reproducibility_config(
        output_path=output_path.with_suffix(output_path.suffix + ".effective_llm_reproducibility_config.json"),
        config_path=llm_reproducibility_config or None,
    )
    if args.overwrite and output_path.exists():
        output_path.unlink()

    all_rows = load_jsonl(framework_corpus)
    if community_corpus is not None and community_corpus.exists():
        all_rows += load_jsonl(community_corpus)
    rows = merge_local_code_rows(all_rows, framework_spec)
    path_rewrites = parse_path_rewrites(args.path_rewrite)
    specs = ensure_unique_spec_ids(build_source_specs(rows, framework_spec, path_rewrites))
    existing_rows = {} if args.overwrite else load_existing_rows(output_path)
    pending_specs = [spec for spec in specs if spec["id"] not in existing_rows]

    if args.overwrite and failed_output.exists():
        failed_output.unlink()

    if not pending_specs:
        ordered_rows = merge_preserving_existing_order(existing_rows, specs)
        saved_path = save_jsonl(ordered_rows, output_path)
        print(f"No pending rows. Rewrote {len(ordered_rows)} retrieval row(s) to {saved_path}")
        return

    mode = "overwrite" if args.overwrite else "resume"
    print(
        f"Mode={mode}; loaded {len(existing_rows)} existing row(s); "
        f"processing {len(pending_specs)} pending row(s) with {args.max_workers} worker(s); "
        f"timeout={args.request_timeout}s attempts={effective_max_attempts}"
    )

    append_lock = threading.Lock()
    failed_count = 0
    with ThreadPoolExecutor(max_workers=args.max_workers) as executor:
        future_to_spec = {
            executor.submit(process_spec, spec, args.model, effective_max_attempts, framework_spec): spec
            for spec in pending_specs
        }
        completed = 0
        pending = set(future_to_spec)
        last_heartbeat = time.monotonic()
        while pending:
            done, pending = wait(pending, timeout=1, return_when=FIRST_COMPLETED)
            now = time.monotonic()
            if not done and (now - last_heartbeat) >= args.heartbeat_seconds:
                print(
                    f"[heartbeat] completed={completed}/{len(pending_specs)} "
                    f"pending={len(pending)} failed={failed_count}"
                )
                last_heartbeat = now
                continue
            for future in done:
                spec = future_to_spec[future]
                try:
                    row = future.result()
                except Exception as exc:
                    failed_count += 1
                    append_failure_row(
                        failed_output,
                        {
                            "id": spec["id"],
                            "final_source_type": spec["final_source_type"],
                            "path": spec["source"].get("path", ""),
                            "title": spec["source"].get("title", ""),
                            "error": str(exc),
                        },
                    )
                    completed += 1
                    print(f"[fail {completed}/{len(pending_specs)}] {spec['id']} :: {exc}")
                    continue

                with append_lock:
                    if row["id"] not in existing_rows:
                        append_jsonl_row(output_path, row)
                        existing_rows[row["id"]] = row
                completed += 1
                print(f"[done {completed}/{len(pending_specs)}] {spec['id']}")
                last_heartbeat = now

    ordered_rows = merge_preserving_existing_order(existing_rows, specs)
    saved_path = save_jsonl(ordered_rows, output_path)
    print(
        f"Saved {len(ordered_rows)} retrieval row(s) to {saved_path}; "
        f"failed={failed_count}; failures_log={failed_output}"
    )


if __name__ == "__main__":
    main()
