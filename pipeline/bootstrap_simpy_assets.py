from __future__ import annotations

import argparse
import ast
import json
import shutil
import subprocess
from pathlib import Path

from dataset_layout import (
    FRAMEWORK_DATASETS_ROOT,
    SIMPY_FRAMEWORK,
    SIMPY_SMOKE_DATASET_NAME,
    framework_dataset_root,
    upsert_framework_manifest_entry,
)

PIPELINE_ROOT = Path(__file__).resolve().parent
DEFAULT_FRAMEWORK_ROOT = PIPELINE_ROOT.parent / "framework_data" / "simpy"
DEFAULT_REPO_ROOT = DEFAULT_FRAMEWORK_ROOT / "vendor" / "simpy_repo"
DEFAULT_CORPUS_OUTPUT = PIPELINE_ROOT / "corpora" / "simpy_framework_corpus.jsonl"
DEFAULT_SMOKE_ROOT = framework_dataset_root(SIMPY_FRAMEWORK, SIMPY_SMOKE_DATASET_NAME)
DEFAULT_REPO_URL = "https://gitlab.com/team-simpy/simpy.git"
PREFERRED_SMOKE_EXAMPLES = (
    "bank_renege.py",
    "carwash.py",
    "machine_shop.py",
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Build the SimPy runtime folder and source corpus "
            "from the official SimPy repository."
        )
    )
    parser.add_argument(
        "--framework-root",
        default=str(DEFAULT_FRAMEWORK_ROOT),
        help="Framework runtime root. generated_cases/ and examples/ will be created here.",
    )
    parser.add_argument(
        "--repo-root",
        default=str(DEFAULT_REPO_ROOT),
        help="Local clone location for the official SimPy repository.",
    )
    parser.add_argument(
        "--repo-url",
        default=DEFAULT_REPO_URL,
        help="Official SimPy repository URL used when --download is set.",
    )
    parser.add_argument(
        "--corpus-output",
        default=str(DEFAULT_CORPUS_OUTPUT),
        help="Output raw framework corpus JSONL for SimPy.",
    )
    parser.add_argument(
        "--smoke-root",
        default=str(DEFAULT_SMOKE_ROOT),
        help="Output root for the generated 3-case SimPy smoke dataset.",
    )
    parser.add_argument(
        "--download",
        action="store_true",
        help="Clone the official SimPy repository if it is not already present.",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Replace existing corpus and smoke dataset outputs.",
    )
    return parser.parse_args()


def run_cmd(cmd: list[str], cwd: Path | None = None) -> None:
    subprocess.run(cmd, check=True, cwd=str(cwd) if cwd else None)


def ensure_repo(repo_root: Path, repo_url: str, download: bool) -> None:
    if (repo_root / "src" / "simpy").exists():
        return
    if not download:
        raise FileNotFoundError(
            f"SimPy repository not found at {repo_root}. Re-run with --download or provide --repo-root."
        )
    repo_root.parent.mkdir(parents=True, exist_ok=True)
    run_cmd(["git", "clone", "--depth", "1", repo_url, str(repo_root)])


def slugify(value: str) -> str:
    out = []
    for char in value:
        if char.isalnum() or char in {"_", "-", "."}:
            out.append(char)
        else:
            out.append("_")
    slug = "".join(out).strip("_")
    return slug or "item"


def read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def python_module_name(root: Path, path: Path) -> str:
    rel = path.relative_to(root)
    parts = list(rel.with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def path_tags(root: Path, path: Path) -> list[str]:
    rel = path.relative_to(root)
    return [part for part in rel.parts[:-1] if part]


def build_source_row(path: Path, src_root: Path, source_type: str) -> dict[str, object]:
    rel = path.relative_to(src_root)
    module = python_module_name(src_root, path)
    metadata_key = {
        "simpy_example": "example_path",
        "simpy_source": "source_path",
        "simpy_api": "api_path",
    }[source_type]
    return {
        "id": slugify(f"{source_type}_{rel}"),
        "source_type": source_type,
        "title": rel.stem,
        "module": module,
        "text": read_text(path),
        "tags": path_tags(src_root, path),
        "metadata": {
            metadata_key: str(path),
            "raw_path": str(path),
        },
    }


def build_doc_row(path: Path, docs_root: Path, source_type: str) -> dict[str, object]:
    rel = path.relative_to(docs_root)
    return {
        "id": slugify(f"{source_type}_{rel}"),
        "source_type": source_type,
        "title": rel.stem,
        "module": ".".join(rel.with_suffix("").parts[:-1]),
        "text": read_text(path),
        "tags": path_tags(docs_root, path),
        "metadata": {
            "doc_path": str(path),
            "raw_path": str(path),
        },
    }


def iter_text_files(root: Path, suffixes: tuple[str, ...]) -> list[Path]:
    return sorted(path for path in root.rglob("*") if path.is_file() and path.suffix in suffixes)


def collect_simpy_rows(repo_root: Path) -> list[dict[str, object]]:
    src_root = repo_root / "src" / "simpy"
    docs_root = repo_root / "docs"
    examples_root = docs_root / "examples"
    if not src_root.exists():
        raise FileNotFoundError(f"Missing SimPy package source directory: {src_root}")
    if not docs_root.exists():
        raise FileNotFoundError(f"Missing SimPy docs directory: {docs_root}")
    if not examples_root.exists():
        raise FileNotFoundError(f"Missing SimPy examples directory: {examples_root}")

    rows: list[dict[str, object]] = []

    for path in iter_text_files(examples_root, (".py",)):
        rows.append(build_source_row(path, examples_root, "simpy_example"))

    source_files = iter_text_files(src_root, (".py",))
    for path in source_files:
        rows.append(build_source_row(path, src_root, "simpy_source"))

    public_module_files = [
        path
        for path in source_files
        if path.parent == src_root and path.name != "__init__.py"
    ]
    for path in public_module_files:
        rows.append(build_source_row(path, src_root, "simpy_api"))

    doc_files = iter_text_files(docs_root, (".rst", ".md", ".txt"))
    for path in doc_files:
        if path.is_relative_to(examples_root):
            continue
        rows.append(build_doc_row(path, docs_root, "simpy_official"))

    return rows


def copy_examples_tree(repo_root: Path, framework_root: Path, overwrite: bool) -> None:
    src_examples = repo_root / "docs" / "examples"
    dst_examples = framework_root / "examples"
    if overwrite and dst_examples.exists():
        shutil.rmtree(dst_examples)
    dst_examples.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(src_examples, dst_examples, dirs_exist_ok=True)


def extract_prompt_hint(example_path: Path) -> str:
    source = read_text(example_path)
    try:
        module = ast.parse(source)
    except SyntaxError:
        return f"Recreate the behavior of the SimPy example named {example_path.stem}."
    doc = ast.get_docstring(module) or ""
    cleaned = " ".join(doc.split())
    if cleaned:
        return cleaned
    return f"Recreate the behavior of the SimPy example named {example_path.stem}."


def select_smoke_examples(examples_root: Path) -> list[Path]:
    available = {path.name: path for path in iter_text_files(examples_root, (".py",))}
    selected: list[Path] = []
    for name in PREFERRED_SMOKE_EXAMPLES:
        path = available.get(name)
        if path is not None:
            selected.append(path)
    if len(selected) < 3:
        for path in sorted(available.values()):
            if path in selected:
                continue
            selected.append(path)
            if len(selected) == 3:
                break
    if len(selected) < 3:
        raise RuntimeError("Need at least 3 SimPy example files to build the smoke dataset.")
    return selected[:3]


def build_smoke_dataset(repo_root: Path, smoke_root: Path, overwrite: bool) -> None:
    prompts_dir = smoke_root / "prompts"
    refs_dir = smoke_root / "references"
    manifest_path = smoke_root / "manifest.json"

    if overwrite and smoke_root.exists():
        shutil.rmtree(smoke_root)

    prompts_dir.mkdir(parents=True, exist_ok=True)
    refs_dir.mkdir(parents=True, exist_ok=True)

    examples_root = repo_root / "docs" / "examples"
    examples = select_smoke_examples(examples_root)
    manifest: list[dict[str, str]] = []
    for index, example_path in enumerate(examples, start=1):
        prompt_hint = extract_prompt_hint(example_path)
        prompt_text = (
            "Write a single runnable Python SimPy simulation program.\n\n"
            f"Target example family: {example_path.stem}\n"
            "Use the SimPy framework directly.\n"
            "Return only Python code.\n\n"
            "Scenario description:\n"
            f"{prompt_hint}\n"
        )
        prompt_path = prompts_dir / f"{index}.txt"
        ref_path = refs_dir / f"{index}.py"
        prompt_path.write_text(prompt_text, encoding="utf-8")
        shutil.copyfile(example_path, ref_path)
        manifest.append(
            {
                "prompt_id": str(index),
                "prompt_path": str(prompt_path),
                "reference_path": str(ref_path),
                "source_example": str(example_path),
            }
        )

    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def save_jsonl(rows: list[dict[str, object]], output_path: Path) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def main() -> None:
    args = parse_args()
    framework_root = Path(args.framework_root).expanduser().resolve()
    repo_root = Path(args.repo_root).expanduser().resolve()
    corpus_output = Path(args.corpus_output).expanduser().resolve()
    smoke_root = Path(args.smoke_root).expanduser().resolve()

    ensure_repo(repo_root, args.repo_url, args.download)
    framework_root.mkdir(parents=True, exist_ok=True)
    (framework_root / "generated_cases").mkdir(parents=True, exist_ok=True)
    copy_examples_tree(repo_root, framework_root, overwrite=args.overwrite)

    rows = collect_simpy_rows(repo_root)
    save_jsonl(rows, corpus_output)
    build_smoke_dataset(repo_root, smoke_root, overwrite=args.overwrite)
    manifest_path = upsert_framework_manifest_entry(
        SIMPY_FRAMEWORK,
        SIMPY_SMOKE_DATASET_NAME,
        smoke_root,
    )

    print(f"Prepared framework root: {framework_root}")
    print(f"Prepared SimPy corpus: {corpus_output}")
    print(f"Prepared SimPy smoke dataset: {smoke_root}")
    print(f"Updated SimPy dataset manifest: {manifest_path}")
    print(f"SimPy repo source: {repo_root}")


if __name__ == "__main__":
    main()
