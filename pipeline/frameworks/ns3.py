from __future__ import annotations

import shutil
from pathlib import Path

from .base import FrameworkSpec


class Ns3FrameworkSpec(FrameworkSpec):
    def __init__(self) -> None:
        super().__init__(
            name="ns3",
            display_name="ns-3",
            language="C++",
            source_extension=".cc",
        )

    def validate_root(self, framework_root: Path) -> None:
        if not framework_root.joinpath("ns3").exists():
            raise FileNotFoundError(f"ns-3 executable not found: {framework_root / 'ns3'}")
        if not framework_root.joinpath("scratch").exists():
            raise FileNotFoundError(f"ns-3 scratch directory not found: {framework_root / 'scratch'}")

    def cleanup_pipeline_scratch_sources(self, framework_root: Path) -> None:
        scratch_dir = framework_root / "scratch"
        for path in scratch_dir.glob("case_*.cc"):
            if path.is_file():
                path.unlink()

    def materialize_source(self, *, framework_root: Path, source_path: Path, target_name: str) -> Path:
        self.cleanup_pipeline_scratch_sources(framework_root)
        target_path = framework_root / "scratch" / f"{target_name}{self.source_extension}"
        shutil.copy2(source_path, target_path)
        return target_path

    def build_command(self, *, framework_root: Path, target_name: str) -> list[str]:
        return ["./ns3", "build", f"scratch/{target_name}"]

    def run_command(self, *, framework_root: Path, target_name: str) -> list[str]:
        return ["./ns3", "run", "--no-build", f"scratch/{target_name}"]

    def runtime_support_source_roots(self, *, output_dir: Path, framework_root: Path) -> list[Path]:
        return super().runtime_support_source_roots(output_dir=output_dir, framework_root=framework_root) + [
            framework_root / "examples"
        ]
