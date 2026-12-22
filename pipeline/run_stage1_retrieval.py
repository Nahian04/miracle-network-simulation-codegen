from __future__ import annotations

import argparse
import json
import re
import sqlite3
from pathlib import Path
from typing import Any

import numpy as np

from frameworks import FRAMEWORK_NAMES, get_framework_spec
from src.ejc_core import PIPELINE_ROOT
from src import settings


DEFAULT_VECTOR_MODEL = "sentence-transformers/all-MiniLM-L6-v2"
BASELINE_VECTOR_WEIGHT = settings.DENSE_WEIGHT
BASELINE_SPARSE_WEIGHT = settings.SPARSE_WEIGHT
QUERY_MODES = ("raw_prompt", "ir_only", "raw_plus_ir")
CAMEL_SPLIT_RE = re.compile(r"([a-z0-9])([A-Z])")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run Stage-1 retrieval over the saved sparse and vector indexes."
    )
    parser.add_argument("--prompt", required=True, help="Raw user prompt for Stage-1 retrieval.")
    parser.add_argument(
        "--framework",
        default="ns3",
        choices=FRAMEWORK_NAMES,
        help="Framework asset namespace used to resolve default index paths.",
    )
    parser.add_argument(
        "--source-type",
        required=True,
        choices=["example", "doc", "full"],
        help="Index collection type to query.",
    )
    parser.add_argument(
        "--index-dir",
        default=None,
        help="Optional index directory. Defaults to the framework-specific index asset directory.",
    )
    parser.add_argument("--top-k", type=int, default=5, help="Number of final fused results to print.")
    parser.add_argument(
        "--retrieval-mode",
        required=True,
        choices=("hybrid", "sparse", "dense"),
        help="Retrieval algorithm to run.",
    )
    parser.add_argument(
        "--sparse-k",
        type=int,
        default=settings.SPARSE_POOL,
        help="Number of sparse matches to retrieve before fusion.",
    )
    parser.add_argument(
        "--vector-k",
        type=int,
        default=settings.DENSE_POOL,
        help="Number of vector matches to retrieve before fusion.",
    )
    parser.add_argument(
        "--vector-model",
        default=DEFAULT_VECTOR_MODEL,
        help="SentenceTransformer model name used to encode the prompt.",
    )
    parser.add_argument(
        "--query-mode",
        default="raw_prompt",
        help="What text to use for retrieval. Canonical values: raw_prompt, ir_only, raw_plus_ir.",
    )
    args = parser.parse_args()
    args.query_mode = normalize_query_mode(args.query_mode)
    return args


def normalize_query_mode(query_mode: str) -> str:
    cleaned = query_mode.strip()
    if cleaned in QUERY_MODES:
        return cleaned
    raise ValueError(
        f"Unsupported --query-mode {query_mode!r}. "
        "Use one of: raw_prompt, ir_only, raw_plus_ir."
    )


def collection_prefix(source_type: str, framework: str) -> str:
    return get_framework_spec(framework).asset_prefix(source_type)


def default_index_dir(source_type: str, framework: str) -> Path:
    return get_framework_spec(framework).default_index_dir(pipeline_root=PIPELINE_ROOT, source_type=source_type)


def default_ejc_path(source_type: str, framework: str) -> Path:
    return get_framework_spec(framework).default_ejc_path(pipeline_root=PIPELINE_ROOT, source_type=source_type)


def get_index_paths(index_dir: Path, source_type: str, framework: str) -> tuple[Path, Path, Path]:
    prefix = collection_prefix(source_type, framework)
    sparse_path = index_dir / f"{prefix}_sparse.db"
    meta_path = index_dir / f"{prefix}_vector_meta.jsonl"
    matrix_path = index_dir / f"{prefix}_vectors.npy"
    return sparse_path, meta_path, matrix_path


def load_jsonl_rows(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON in {path} line {line_number}: {exc}") from exc
    if not rows:
        raise RuntimeError(f"No JSONL rows found in {path}")
    return rows


def load_ejc_row_map(path: Path) -> dict[str, dict[str, Any]]:
    return {row["id"]: row for row in load_jsonl_rows(path)}


def load_vector_metadata(path: Path) -> list[dict[str, Any]]:
    return load_jsonl_rows(path)


def split_identifier_terms(text: str) -> list[str]:
    flattened = (
        str(text)
        .replace("::", " ")
        .replace("/", " ")
        .replace("\\", " ")
        .replace("-", " ")
        .replace(".", " ")
    )
    parts = re.split(r"[^A-Za-z0-9_]+", flattened)
    tokens: list[str] = []
    for part in parts:
        if not part:
            continue
        camel_split = CAMEL_SPLIT_RE.sub(r"\1 \2", part)
        for token in camel_split.split():
            cleaned = token.strip()
            lowered = cleaned.lower()
            if len(lowered) <= 1 or lowered.isdigit():
                continue
            tokens.append(lowered)
    deduped: list[str] = []
    seen: set[str] = set()
    for token in tokens:
        if token in seen:
            continue
        seen.add(token)
        deduped.append(token)
    return deduped


def tokenize_sparse_query(prompt: str) -> list[str]:
    tokens: list[str] = []
    for raw_token in re.findall(r"[A-Za-z0-9_:+./-]+", prompt):
        tokens.extend(split_identifier_terms(raw_token))
    return tokens


def build_sparse_query(tokens: list[str]) -> str:
    if not tokens:
        raise ValueError("Sparse query tokenization produced no usable terms")
    return " OR ".join(f'"{token}"' for token in tokens[:32])

def run_sparse_retrieval(sparse_db_path: Path, prompt: str, top_k: int) -> list[dict[str, Any]]:
    query_tokens = tokenize_sparse_query(prompt)
    query = build_sparse_query(query_tokens)
    connection = sqlite3.connect(str(sparse_db_path))
    connection.row_factory = sqlite3.Row
    try:
        rows = connection.execute(
            """
            SELECT
                records.id,
                records.framework,
                records.source_type,
                records.task_intent,
                -bm25(records_fts) AS sparse_score
            FROM records_fts
            JOIN records ON records.id = records_fts.id
            WHERE records_fts MATCH ?
            ORDER BY bm25(records_fts)
            LIMIT ?
            """,
            (query, top_k),
        ).fetchall()
    finally:
        connection.close()
    return [dict(row) for row in rows]


def load_embedding_model(vector_model_name: str) -> Any:
    try:
        from sentence_transformers import SentenceTransformer
    except ModuleNotFoundError as exc:
        raise RuntimeError(
            "sentence_transformers is not installed in the active Python environment. "
            "Activate the project environment or install sentence-transformers first."
        ) from exc
    try:
        return SentenceTransformer(vector_model_name, local_files_only=True)
    except Exception:
        return SentenceTransformer(vector_model_name)


def encode_normalized_texts(model: Any, texts: list[str]) -> np.ndarray:
    return model.encode(
        texts,
        convert_to_numpy=True,
        normalize_embeddings=True,
        show_progress_bar=False,
    ).astype(np.float32)


def load_vector_matrix_and_metadata(matrix_path: Path, meta_path: Path) -> tuple[list[dict[str, Any]], np.ndarray]:
    metadata = load_vector_metadata(meta_path)
    matrix = np.load(matrix_path)
    if len(metadata) != len(matrix):
        raise RuntimeError(
            f"Vector metadata row count {len(metadata)} does not match matrix rows {len(matrix)}"
        )
    return metadata, matrix


def run_vector_retrieval_cached(
    metadata: list[dict[str, Any]],
    matrix: np.ndarray,
    query_embedding: np.ndarray,
    top_k: int,
) -> list[dict[str, Any]]:
    scores = matrix @ query_embedding
    order = np.argsort(scores)[::-1][:top_k]

    results: list[dict[str, Any]] = []
    for index in order:
        row = metadata[int(index)]
        results.append(
            {
                "id": row["id"],
                "framework": row["framework"],
                "source_type": row["source_type"],
                "embedding_text": row["embedding_text"],
                "vector_score": float(scores[int(index)]),
            }
        )
    return results


def build_query_text(
    prompt: str,
    query_mode: str,
    ir_query_text: str = "",
) -> str:
    query_mode = normalize_query_mode(query_mode)
    if query_mode == "raw_prompt":
        return prompt

    if not ir_query_text.strip():
        return prompt

    if query_mode == "ir_only":
        return ir_query_text
    if query_mode == "raw_plus_ir":
        return f"{prompt}\n{ir_query_text}"
    raise ValueError(f"Unsupported query_mode: {query_mode}")


def normalize_score_map(score_map: dict[str, float]) -> dict[str, float]:
    if not score_map:
        return {}
    values = list(score_map.values())
    minimum = min(values)
    maximum = max(values)
    if maximum - minimum <= 1e-12:
        return {key: 1.0 for key in score_map}
    return {key: (value - minimum) / (maximum - minimum) for key, value in score_map.items()}


def fuse_results(
    sparse_results: list[dict[str, Any]],
    vector_results: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    sparse_score_map = {row["id"]: float(row["sparse_score"]) for row in sparse_results}
    vector_score_map = {row["id"]: float(row["vector_score"]) for row in vector_results}

    normalized_sparse = normalize_score_map(sparse_score_map)
    normalized_vector = normalize_score_map(vector_score_map)

    merged: dict[str, dict[str, Any]] = {}

    for row in sparse_results:
        merged[row["id"]] = {
            "id": row["id"],
            "framework": row["framework"],
            "source_type": row["source_type"],
            "task_intent": row["task_intent"],
            "sparse_score": float(row["sparse_score"]),
            "vector_score": None,
            "normalized_sparse": normalized_sparse.get(row["id"], 0.0),
            "normalized_vector": 0.0,
        }

    for row in vector_results:
        target = merged.setdefault(
            row["id"],
            {
                "id": row["id"],
                "framework": row["framework"],
                "source_type": row["source_type"],
                "task_intent": row["embedding_text"],
                "sparse_score": None,
                "vector_score": None,
                "normalized_sparse": 0.0,
                "normalized_vector": 0.0,
            },
        )
        target["vector_score"] = float(row["vector_score"])
        target["normalized_vector"] = normalized_vector.get(row["id"], 0.0)
        if not target.get("task_intent"):
            target["task_intent"] = row["embedding_text"]

    fused: list[dict[str, Any]] = []
    for row in merged.values():
        row["final_score"] = (
            BASELINE_VECTOR_WEIGHT * row["normalized_vector"]
            + BASELINE_SPARSE_WEIGHT * row["normalized_sparse"]
        )
        fused.append(row)

    fused.sort(key=lambda item: item["final_score"], reverse=True)
    return fused


def print_results(
    prompt: str,
    query_mode: str,
    retrieval_mode: str,
    query_text: str,
    sparse_results: list[dict[str, Any]],
    vector_results: list[dict[str, Any]],
    fused_results: list[dict[str, Any]],
    top_k: int,
    ir_query_text: str = "",
) -> None:
    print(f"Prompt: {prompt}")
    print(f"Query mode: {query_mode}")
    print(f"Retrieval mode: {retrieval_mode}")
    if query_text != prompt:
        print("")
        print("Expanded query:")
        print(query_text)
    if ir_query_text.strip():
        print("")
        print("Task IR query text:")
        print(ir_query_text)

    print("")
    print("Sparse results:")
    for rank, row in enumerate(sparse_results, start=1):
        print(f"{rank}. {row['id']} | sparse_score={row['sparse_score']:.6f} | {row['task_intent']}")

    print("")
    print("Vector results:")
    for rank, row in enumerate(vector_results, start=1):
        print(f"{rank}. {row['id']} | vector_score={row['vector_score']:.6f} | {row['embedding_text']}")

    print("")
    print("Fused shortlist:")
    for rank, row in enumerate(fused_results[:top_k], start=1):
        sparse_score = "None" if row["sparse_score"] is None else f"{row['sparse_score']:.6f}"
        vector_score = "None" if row["vector_score"] is None else f"{row['vector_score']:.6f}"
        print(
            f"{rank}. {row['id']} | final={row['final_score']:.6f} | "
            f"vec={vector_score} | sparse={sparse_score} | "
            f"{row['task_intent']}"
        )


def main() -> None:
    args = parse_args()
    index_dir = Path(args.index_dir) if args.index_dir else default_index_dir(args.source_type, args.framework)
    sparse_path, meta_path, matrix_path = get_index_paths(index_dir, args.source_type, args.framework)

    required_paths = []
    if args.retrieval_mode in {"hybrid", "sparse"}:
        required_paths.append(sparse_path)
    if args.retrieval_mode in {"hybrid", "dense"}:
        required_paths.extend([meta_path, matrix_path])
    for path in required_paths:
        if not path.exists():
            raise FileNotFoundError(f"Required Stage-1 index artifact does not exist: {path}")

    if args.query_mode != "raw_prompt":
        raise ValueError(
            "The direct Stage-1 CLI supports only --query-mode raw_prompt. "
            "IR-driven query shaping is performed through build_attempt0_context.py."
        )

    query_text = build_query_text(
        prompt=args.prompt,
        query_mode=args.query_mode,
        ir_query_text="",
    )

    sparse_results = (
        run_sparse_retrieval(sparse_path, query_text, args.sparse_k)
        if args.retrieval_mode in {"hybrid", "sparse"}
        else []
    )
    if args.retrieval_mode in {"hybrid", "dense"}:
        model = load_embedding_model(args.vector_model)
        metadata, matrix = load_vector_matrix_and_metadata(matrix_path, meta_path)
        query_embedding = encode_normalized_texts(model, [query_text])[0]
        vector_results = run_vector_retrieval_cached(
            metadata=metadata,
            matrix=matrix,
            query_embedding=query_embedding,
            top_k=args.vector_k,
        )
    else:
        vector_results = []

    fused_results = fuse_results(
        sparse_results=sparse_results,
        vector_results=vector_results,
    )
    print_results(
        args.prompt,
        args.query_mode,
        args.retrieval_mode,
        query_text,
        sparse_results,
        vector_results,
        fused_results,
        args.top_k,
        ir_query_text="",
    )


if __name__ == "__main__":
    main()
