from __future__ import annotations

import os
import re
import shutil
import sys
from pathlib import Path

from .base import FrameworkSpec


FILE_MARKER_RE = re.compile(
    r"^\s*(?://|#|--|;)?\s*FILE\s*:\s*([A-Za-z0-9_.\-/]+)\s*$",
    re.IGNORECASE,
)
ALLOWED_SUFFIXES = {".ned", ".ini", ".cc", ".h", ".msg", ".xml", ".txt"}
PIPELINE_ROOT = Path(__file__).resolve().parents[1]


class OmnetppFrameworkSpec(FrameworkSpec):
    def __init__(self) -> None:
        super().__init__(
            name="omnetpp",
            display_name="OMNeT++",
            language="OMNeT++ project bundle",
            source_extension=".omnetpp",
        )

    def validate_root(self, framework_root: Path) -> None:
        if not framework_root.exists():
            raise FileNotFoundError(f"OMNeT++ runtime root does not exist: {framework_root}")
        if not framework_root.is_dir():
            raise NotADirectoryError(f"OMNeT++ runtime root is not a directory: {framework_root}")

    def materialize_source(self, *, framework_root: Path, source_path: Path, target_name: str) -> Path:
        target_dir = framework_root / "generated_cases" / target_name
        if target_dir.exists():
            shutil.rmtree(target_dir)
        target_dir.mkdir(parents=True, exist_ok=True)

        bundle_path = target_dir / f"{target_name}{self.source_extension}"
        shutil.copy2(source_path, bundle_path)
        self._split_bundle(source_path=source_path, target_dir=target_dir)
        return bundle_path

    def build_command(self, *, framework_root: Path, target_name: str) -> list[str]:
        return [
            os.getenv("OMNETPP_PYTHON_BIN", sys.executable),
            str(PIPELINE_ROOT / "runtime" / "omnetpp" / "omnetpp_case_tool.py"),
            "build",
            str(framework_root),
            target_name,
        ]

    def run_command(self, *, framework_root: Path, target_name: str) -> list[str]:
        return [
            os.getenv("OMNETPP_PYTHON_BIN", sys.executable),
            str(PIPELINE_ROOT / "runtime" / "omnetpp" / "omnetpp_case_tool.py"),
            "run",
            str(framework_root),
            target_name,
        ]

    def runtime_support_source_roots(self, *, output_dir: Path, framework_root: Path) -> list[Path]:
        return super().runtime_support_source_roots(output_dir=output_dir, framework_root=framework_root) + [
            framework_root / "examples"
        ]

    def _split_bundle(self, *, source_path: Path, target_dir: Path) -> None:
        text = source_path.read_text(encoding="utf-8", errors="replace")
        files: dict[Path, list[str]] = {}
        current_path: Path | None = None
        parse_errors: list[str] = []

        for line in text.splitlines():
            match = FILE_MARKER_RE.match(line)
            if match:
                try:
                    current_path = self._safe_relative_path(match.group(1))
                    files.setdefault(current_path, [])
                except ValueError as exc:
                    parse_errors.append(str(exc))
                    current_path = None
                continue
            if current_path is not None:
                files[current_path].append(line)

        for relative_path, lines in files.items():
            output_path = target_dir / relative_path
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_text("\n".join(lines).strip() + "\n", encoding="utf-8")
        if parse_errors:
            (target_dir / "BUNDLE_PARSE_ERROR.txt").write_text("\n".join(parse_errors) + "\n", encoding="utf-8")

    def _safe_relative_path(self, raw_path: str) -> Path:
        normalized = raw_path.strip().replace("\\", "/")
        relative_path = Path(normalized)
        if relative_path.is_absolute() or ".." in relative_path.parts:
            raise ValueError(f"Unsafe OMNeT++ bundle file path: {raw_path!r}")
        if relative_path.suffix not in ALLOWED_SUFFIXES:
            raise ValueError(f"Unsupported OMNeT++ bundle file suffix: {raw_path!r}")
        return relative_path
