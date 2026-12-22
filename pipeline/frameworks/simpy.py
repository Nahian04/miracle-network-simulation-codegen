from __future__ import annotations

import os
import shutil
from pathlib import Path

from .base import FrameworkSpec


class SimpyFrameworkSpec(FrameworkSpec):
    def __init__(self) -> None:
        super().__init__(
            name="simpy",
            display_name="SimPy",
            language="Python",
            source_extension=".py",
        )

    def validate_root(self, framework_root: Path) -> None:
        if not framework_root.exists():
            raise FileNotFoundError(f"SimPy framework root does not exist: {framework_root}")
        if not framework_root.is_dir():
            raise NotADirectoryError(f"SimPy framework root is not a directory: {framework_root}")

    def materialize_source(self, *, framework_root: Path, source_path: Path, target_name: str) -> Path:
        target_dir = framework_root / "generated_cases"
        target_dir.mkdir(parents=True, exist_ok=True)
        target_path = target_dir / f"{target_name}{self.source_extension}"
        shutil.copy2(source_path, target_path)
        return target_path

    def build_command(self, *, framework_root: Path, target_name: str) -> list[str] | None:
        return None

    def run_command(self, *, framework_root: Path, target_name: str) -> list[str]:
        python_bin = os.getenv("SIMPY_PYTHON_BIN", "python3")
        target_path = framework_root / "generated_cases" / f"{target_name}{self.source_extension}"
        vendor_src = framework_root / "vendor" / "simpy_repo" / "src"
        if vendor_src.exists():
            bootstrap = (
                "import runpy, sys; "
                f"sys.path.insert(0, {vendor_src.as_posix()!r}); "
                f"runpy.run_path({target_path.as_posix()!r}, run_name='__main__')"
            )
            return [python_bin, "-c", bootstrap]
        return [python_bin, str(target_path)]

    def runtime_support_source_roots(self, *, output_dir: Path, framework_root: Path) -> list[Path]:
        return super().runtime_support_source_roots(output_dir=output_dir, framework_root=framework_root) + [
            framework_root / "examples"
        ]
