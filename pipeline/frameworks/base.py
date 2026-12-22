from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class FrameworkSpec:
    name: str
    display_name: str
    language: str
    source_extension: str

    def validate_root(self, framework_root: Path) -> None:
        raise NotImplementedError

    def materialize_source(self, *, framework_root: Path, source_path: Path, target_name: str) -> Path:
        raise NotImplementedError

    def build_command(self, *, framework_root: Path, target_name: str) -> list[str] | None:
        raise NotImplementedError

    def run_command(self, *, framework_root: Path, target_name: str) -> list[str] | None:
        raise NotImplementedError

    def runtime_support_source_roots(self, *, output_dir: Path, framework_root: Path) -> list[Path]:
        return [output_dir, output_dir / "assets"]

    def generation_contract(self) -> str:
        return ""

    def asset_prefix(self, source_type: str) -> str:
        if source_type == "full":
            return f"{self.name}_retrieval_full"
        if source_type == "example":
            return f"{self.name}_examples"
        if source_type == "doc":
            return f"{self.name}_docs"
        raise ValueError(f"Unsupported source_type {source_type!r}")

    def default_ejc_path(self, *, pipeline_root: Path, source_type: str) -> Path:
        return pipeline_root / "ejc" / f"{self.asset_prefix(source_type)}.jsonl"

    def default_index_dir(self, *, pipeline_root: Path, source_type: str) -> Path:
        return pipeline_root / "index" / self.asset_prefix(source_type)

    def local_source_types(self) -> set[str]:
        return {f"{self.name}_example", f"{self.name}_source", f"{self.name}_api"}

    def official_source_type(self) -> str:
        return f"{self.name}_official"
