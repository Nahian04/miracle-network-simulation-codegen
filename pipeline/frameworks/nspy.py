from __future__ import annotations

import os
import shutil
from pathlib import Path

from src import settings

from .base import FrameworkSpec


NSPY_GENERATION_CONTRACT = """Selected target framework contract:
- Target framework: ns.py, a Python packet/network simulation package.
- Use Python source that runs in the ns.py runtime environment selected by NSPY_PYTHON_BIN.
- Treat ns.py as a separate framework from ns-3 Python bindings; do not assume APIs from another simulator unless the retrieved ns.py evidence shows that exact API.
- When the raw prompt uses ns-3-style networking words, implement the requested behavior as an ns.py-compatible event/packet simulation or a small framework-consistent logical model.
- Preserve the prompt's topology, traffic, timing, packet counts, and output requirements; only translate unsupported framework-specific helpers into ns.py-compatible behavior.
"""


class NspyFrameworkSpec(FrameworkSpec):
    def __init__(self) -> None:
        super().__init__(
            name="nspy",
            display_name="ns.py",
            language="Python",
            source_extension=".py",
        )

    def generation_contract(self) -> str:
        return NSPY_GENERATION_CONTRACT if settings.FRAMEWORK_RULES else ""

    def validate_root(self, framework_root: Path) -> None:
        if not framework_root.exists():
            raise FileNotFoundError(f"ns.py framework root does not exist: {framework_root}")
        if not framework_root.is_dir():
            raise NotADirectoryError(f"ns.py framework root is not a directory: {framework_root}")

    def materialize_source(self, *, framework_root: Path, source_path: Path, target_name: str) -> Path:
        target_dir = framework_root / "generated_cases"
        target_dir.mkdir(parents=True, exist_ok=True)
        target_path = target_dir / f"{target_name}{self.source_extension}"
        shutil.copy2(source_path, target_path)
        return target_path

    def build_command(self, *, framework_root: Path, target_name: str) -> list[str] | None:
        return None

    def run_command(self, *, framework_root: Path, target_name: str) -> list[str]:
        python_bin = os.getenv("NSPY_PYTHON_BIN", "python3")
        target_path = framework_root / "generated_cases" / f"{target_name}{self.source_extension}"
        vendor_src = framework_root / "vendor" / "ns.py"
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
            framework_root / "examples",
            framework_root / "vendor" / "ns.py",
            framework_root / "vendor" / "nspy_repo",
        ]
