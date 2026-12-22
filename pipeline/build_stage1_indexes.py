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


DEFAULT_VECTOR_MODEL = "sentence-transformers/all-MiniLM-L6-v2"
IDENTIFIER_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_:]*")
CAMEL_SPLIT_RE = re.compile(r"([a-z0-9])([A-Z])")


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


def normalize_space(text: str) -> str:
    return re.sub(r"\s+", " ", str(text).strip())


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
            if len(cleaned) <= 1 or cleaned.isdigit():
                continue
            tokens.append(cleaned)
            lowered = cleaned.lower()
            if lowered != cleaned:
                tokens.append(lowered)
    return dedupe_preserve(tokens)


def extract_code_identifier_terms(code_units: dict[str, Any], limit: int = 160) -> list[str]:
    terms: list[str] = []
    for code_text in code_units.values():
        for identifier in IDENTIFIER_RE.findall(str(code_text)):
            terms.extend(split_identifier_terms(identifier))
            if len(terms) >= limit * 2:
                break
        if len(terms) >= limit * 2:
            break
    return dedupe_preserve(terms)[:limit]


def build_metadata_text(row: dict[str, Any]) -> str:
    metadata = dict(row.get("metadata", {}))
    title = normalize_space(metadata.get("title", ""))
    module = normalize_space(metadata.get("module", ""))
    source_name = normalize_space(metadata.get("source_name", ""))
    tags = " ".join(str(tag).strip() for tag in metadata.get("tags", []) if str(tag).strip())
    return "\n".join(part for part in [title, module, source_name, tags] if part).strip()


def build_docs_text(row: dict[str, Any], *, limit: int = 4) -> str:
    docs = [normalize_space(item) for item in row.get("docs", []) if normalize_space(item)]
    return "\n".join(docs[:limit]).strip()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build minimal Stage-1 sparse and vector indexes from an EJC collection."
    )
    parser.add_argument(
        "--framework",
        default="ns3",
        choices=FRAMEWORK_NAMES,
        help="Framework asset namespace used to resolve default EJC and index paths.",
    )
    parser.add_argument(
        "--source-type",
        required=True,
        choices=["example", "doc", "full"],
        help="EJC collection type to index.",
    )
    parser.add_argument(
        "--ejc-input",
        default=None,
        help="Optional EJC JSONL input path. Defaults to the framework-specific EJC asset path.",
    )
    parser.add_argument(
        "--output-dir",
        default=None,
        help="Optional output directory. Defaults to the framework-specific index asset directory.",
    )
    parser.add_argument(
        "--vector-model",
        default=DEFAULT_VECTOR_MODEL,
        help="SentenceTransformer model name for record-level task_intent embeddings.",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Overwrite existing Stage-1 index outputs.",
    )
    return parser.parse_args()


def collection_prefix(source_type: str, framework: str) -> str:
    return get_framework_spec(framework).asset_prefix(source_type)


def default_ejc_path(source_type: str, framework: str) -> Path:
    return get_framework_spec(framework).default_ejc_path(pipeline_root=PIPELINE_ROOT, source_type=source_type)


def default_output_dir(source_type: str, framework: str) -> Path:
    return get_framework_spec(framework).default_index_dir(pipeline_root=PIPELINE_ROOT, source_type=source_type)


def load_ejc_rows(path: Path) -> list[dict]:
    rows: list[dict] = []
    for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON in {path} line {line_number}: {exc}") from exc
    if not rows:
        raise RuntimeError(f"No EJC rows found in {path}")
    return rows


def build_sparse_text(row: dict) -> str:
    parts: list[str] = []
    task_intent = normalize_space(row.get("task_intent", ""))
    metadata_text = build_metadata_text(row)
    docs_text = build_docs_text(row, limit=4)
    if task_intent:
        parts.append(task_intent)
    if metadata_text:
        parts.append(metadata_text)
    if docs_text:
        parts.append(docs_text)
    concepts = [str(item).strip() for item in row.get("concepts", []) if str(item).strip()]
    apis = [str(item).strip() for item in row.get("apis", []) if str(item).strip()]
    code_units = dict(row.get("code_units", {}))
    code_unit_names = [str(name).strip() for name in code_units if str(name).strip()]
    identifier_terms = extract_code_identifier_terms(code_units)
    api_terms = split_identifier_terms(" ".join(apis))
    metadata_terms = split_identifier_terms(metadata_text)
    if concepts:
        parts.append(" ".join(concepts))
    if apis:
        parts.append(" ".join(apis))
    if code_unit_names:
        parts.append(" ".join(code_unit_names))
    if metadata_terms:
        parts.append(" ".join(metadata_terms))
    if api_terms:
        parts.append(" ".join(api_terms))
    if identifier_terms:
        parts.append(" ".join(identifier_terms))
    return "\n".join(parts).strip()


def build_vector_text(row: dict) -> str:
    parts: list[str] = []
    task_intent = normalize_space(row.get("task_intent", ""))
    metadata_text = build_metadata_text(row)
    docs_text = build_docs_text(row, limit=2)
    if task_intent:
        parts.append(task_intent)
    if metadata_text:
        parts.append(metadata_text)
    if docs_text:
        parts.append(docs_text)
    concepts = [str(item).strip() for item in row.get("concepts", []) if str(item).strip()]
    apis = [str(item).strip() for item in row.get("apis", []) if str(item).strip()]
    if concepts:
        parts.append(" ".join(concepts[:16]))
    if apis:
        parts.append(" ".join(apis[:16]))
    return "\n".join(parts).strip()


def build_sparse_index(rows: list[dict], output_path: Path, overwrite: bool) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if output_path.exists():
        if not overwrite:
            raise FileExistsError(f"Sparse index already exists: {output_path}")
        output_path.unlink()

    connection = sqlite3.connect(str(output_path))
    try:
        connection.execute(
            """
            CREATE TABLE records (
                id TEXT PRIMARY KEY,
                framework TEXT NOT NULL,
                source_type TEXT NOT NULL,
                task_intent TEXT NOT NULL,
                sparse_text TEXT NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE VIRTUAL TABLE records_fts USING fts5(
                id UNINDEXED,
                sparse_text
            )
            """
        )

        for row in rows:
            sparse_text = build_sparse_text(row)
            connection.execute(
                """
                INSERT INTO records (id, framework, source_type, task_intent, sparse_text)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    row["id"],
                    row["framework"],
                    row["source_type"],
                    row["task_intent"],
                    sparse_text,
                ),
            )
            connection.execute(
                "INSERT INTO records_fts (id, sparse_text) VALUES (?, ?)",
                (row["id"], sparse_text),
            )

        connection.commit()
    finally:
        connection.close()


def build_vector_index(
    rows: list[dict],
    output_dir: Path,
    source_type: str,
    framework: str,
    vector_model_name: str,
    overwrite: bool,
) -> tuple[Path, Path]:
    try:
        from sentence_transformers import SentenceTransformer
    except ModuleNotFoundError as exc:
        raise RuntimeError(
            "sentence_transformers is not installed in the active Python environment. "
            "Activate the project environment or install sentence-transformers first."
        ) from exc

    output_dir.mkdir(parents=True, exist_ok=True)
    prefix = collection_prefix(source_type, framework)
    meta_path = output_dir / f"{prefix}_vector_meta.jsonl"
    matrix_path = output_dir / f"{prefix}_vectors.npy"

    for path in (meta_path, matrix_path):
        if path.exists():
            if not overwrite:
                raise FileExistsError(f"Vector index output already exists: {path}")
            path.unlink()

    try:
        model = SentenceTransformer(vector_model_name, local_files_only=True)
    except Exception:
        model = SentenceTransformer(vector_model_name)
    vector_texts = [build_vector_text(row) for row in rows]
    embeddings = model.encode(
        vector_texts,
        convert_to_numpy=True,
        normalize_embeddings=True,
        show_progress_bar=False,
    ).astype(np.float32)

    with meta_path.open("w", encoding="utf-8") as handle:
        for row, embedding_text in zip(rows, vector_texts):
            handle.write(
                json.dumps(
                    {
                        "id": row["id"],
                        "framework": row["framework"],
                        "source_type": row["source_type"],
                        "embedding_text": embedding_text,
                    },
                    ensure_ascii=True,
                )
                + "\n"
            )

    np.save(matrix_path, embeddings)
    return meta_path, matrix_path


def main() -> None:
    args = parse_args()
    ejc_input = Path(args.ejc_input) if args.ejc_input else default_ejc_path(args.source_type, args.framework)
    if not ejc_input.exists():
        raise FileNotFoundError(f"EJC input does not exist: {ejc_input}")

    output_dir = Path(args.output_dir) if args.output_dir else default_output_dir(args.source_type, args.framework)
    rows = load_ejc_rows(ejc_input)

    prefix = collection_prefix(args.source_type, args.framework)
    sparse_path = output_dir / f"{prefix}_sparse.db"
    build_sparse_index(rows, sparse_path, overwrite=args.overwrite)
    meta_path, matrix_path = build_vector_index(
        rows=rows,
        output_dir=output_dir,
        source_type=args.source_type,
        framework=args.framework,
        vector_model_name=args.vector_model,
        overwrite=args.overwrite,
    )

    print(f"Loaded {len(rows)} EJC record(s) from {ejc_input}")
    print(f"Sparse index saved to {sparse_path}")
    print(f"Vector metadata saved to {meta_path}")
    print(f"Vector matrix saved to {matrix_path}")


if __name__ == "__main__":
    main()
