from __future__ import annotations

import os
import re
import shutil
import sys
from pathlib import Path

from src import settings

from .base import FrameworkSpec
from .omnetpp import FILE_MARKER_RE
from .omnetpp import PIPELINE_ROOT, OmnetppFrameworkSpec

NETWORK_RE = re.compile(r"^\s*network\s+([A-Za-z_][A-Za-z0-9_]*)\b", re.MULTILINE)
INI_NETWORK_RE = re.compile(r"^\s*network\s*=\s*([A-Za-z_][A-Za-z0-9_.]*)\s*$", re.MULTILINE)

INET_BUNDLE_CONTRACT = """
INET bundle contract:
- Default to exactly two files: // FILE: omnetpp.ini and // FILE: Network.ned. Add optional files such as // FILE: config.xml only when the task needs a larger external configuration.
- Built-in INET scenarios should be NED/INI-only. Do not generate standalone C++ drivers, main(), cSimulation setup code, Makefiles, IDE metadata, or placeholder files.
- In Network.ned, define one concrete network matching omnetpp.ini's `network = ...`; use imports only for module types that actually appear in the NED body.
- For root-level Network.ned, do not write any package declaration.
- For wired point-to-point, chain, ring, and tree topologies, connect module gates directly using `ned.DatarateChannel { datarate = ...; delay = ...; }`; do not invent link submodules, dummy modules, or intermediate gates.
- For built-in INET dynamic gate vectors such as pppg and ethg in Network.ned, use `module.pppg++` or `module.ethg++` unless the generated module explicitly declares fixed gate sizes.
- For host arrays, refer to modules as host[0], host[1], etc.; for named hosts, use exactly the declared names.
- Put link datarate/delay in the NED channel expression, not as `*.ppp[*].datarate`, `*.pppg[*].delay`, or parameters on invented link modules.
- For IPv4 addressing, prefer a single `Ipv4NetworkConfigurator` submodule. Use either one compact inline `xml("<config>...</config>")` assignment in omnetpp.ini or an external // FILE: config.xml referenced as `xmldoc("config.xml")`.
- Inline XML in omnetpp.ini must be one key=value line. Do not use multiline string continuations. Use `xmldoc("config.xml")` only for an external XML file path, not for inline XML text.
- For any TCP/UDP application over StandardHost modules, include an Ipv4NetworkConfigurator unless the retrieved example uses a different complete addressing/routing setup.
- In omnetpp.ini, use one [General] section and only key=value lines. Multiline XML or free text is invalid.
- Do not set simulator/UI configuration options unless the task explicitly requires them and retrieved evidence shows the exact OMNeT++ option is supported by the target runtime.
- Do not use `${...}` iteration variables unless the raw prompt explicitly asks for a parameter sweep.
- Configure application counts before app parameters, e.g. `*.host[0].numApps = 1`.
- Use only INET module and application type names that are present in retrieved INET evidence or in the installed INET NED files. Do not translate names from other simulators into INET-style names unless the evidence shows that exact type.
- For UDP, prefer INET app names shown by retrieved evidence such as UdpBasicApp, UdpEchoApp, UdpSinkApp, and UdpSourceApp.
- For TCP, prefer app names shown by retrieved evidence; if no exact TCP app evidence is present, use conservative built-in client/server app configuration and avoid custom C++ sockets.
- If the prompt does not require custom modules, satisfy the task by composing existing INET modules and applications.
"""


class InetFrameworkSpec(OmnetppFrameworkSpec):
    def __init__(self) -> None:
        FrameworkSpec.__init__(
            self,
            name="inet",
            display_name="OMNeT++/INET",
            language="OMNeT++/INET project bundle",
            source_extension=".inet",
        )

    def materialize_source(self, *, framework_root: Path, source_path: Path, target_name: str) -> Path:
        target_dir = framework_root / "generated_cases" / target_name
        if target_dir.exists():
            shutil.rmtree(target_dir)
        target_dir.mkdir(parents=True, exist_ok=True)

        bundle_path = target_dir / f"{target_name}{self.source_extension}"
        shutil.copy2(source_path, bundle_path)
        self._split_bundle(source_path=source_path, target_dir=target_dir)
        return bundle_path

    def validate_root(self, framework_root: Path) -> None:
        if not framework_root.exists():
            raise FileNotFoundError(f"INET runtime root does not exist: {framework_root}")
        if not framework_root.is_dir():
            raise NotADirectoryError(f"INET runtime root is not a directory: {framework_root}")
        helper = PIPELINE_ROOT / "runtime" / "inet" / "inet_case_tool.py"
        if not helper.exists():
            raise FileNotFoundError(f"INET case helper not found: {helper}")

    def build_command(self, *, framework_root: Path, target_name: str) -> list[str]:
        return [
            os.getenv("INET_PYTHON_BIN", sys.executable),
            str(PIPELINE_ROOT / "runtime" / "inet" / "inet_case_tool.py"),
            "build",
            str(framework_root),
            target_name,
        ]

    def run_command(self, *, framework_root: Path, target_name: str) -> list[str]:
        return [
            os.getenv("INET_PYTHON_BIN", sys.executable),
            str(PIPELINE_ROOT / "runtime" / "inet" / "inet_case_tool.py"),
            "run",
            str(framework_root),
            target_name,
        ]

    def runtime_support_source_roots(self, *, output_dir: Path, framework_root: Path) -> list[Path]:
        roots = super().runtime_support_source_roots(output_dir=output_dir, framework_root=framework_root)
        inet_root = os.getenv("INET_ROOT", "").strip()
        if inet_root:
            roots.append(Path(inet_root).expanduser() / "examples")
            roots.append(Path(inet_root).expanduser() / "src")
        return roots

    def generation_contract(self) -> str:
        return INET_BUNDLE_CONTRACT if settings.FRAMEWORK_RULES else ""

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
                    # LLMs often emit an initial draft and then a corrected file
                    # with the same marker. For INET bundles, keeping the last
                    # block avoids duplicate [General] sections and duplicate NEDs.
                    files[current_path] = []
                except ValueError as exc:
                    parse_errors.append(str(exc))
                    current_path = None
                continue
            if current_path is not None:
                files[current_path].append(line)

        files = self._dedupe_configured_network_neds(files)
        for relative_path, lines in files.items():
            body = "\n".join(lines).strip()
            if not body:
                continue
            if relative_path.name == "omnetpp.ini":
                body = self._sanitize_ini_body(body)
                if not body:
                    continue
            if self._is_placeholder_auxiliary_file(relative_path, body):
                continue
            if relative_path.suffix == ".ned":
                body = self._sanitize_ned_body(body)
                if not self._is_useful_ned_body(body):
                    continue
            if self._is_unwanted_cpp(relative_path, body):
                continue
            output_path = target_dir / relative_path
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_text(body + "\n", encoding="utf-8")
        if parse_errors:
            (target_dir / "BUNDLE_PARSE_ERROR.txt").write_text("\n".join(parse_errors) + "\n", encoding="utf-8")

    def _sanitize_ned_body(self, body: str) -> str:
        return body.strip()

    def _sanitize_ini_body(self, body: str) -> str:
        return body.strip()

    def _is_useful_ned_body(self, body: str) -> bool:
        stripped_lines = [
            line.strip()
            for line in body.splitlines()
            if line.strip() and not line.strip().startswith("//")
        ]
        if not stripped_lines:
            return False
        return any(line.startswith(("network ", "simple ", "module ", "channel ")) for line in stripped_lines)

    def _is_unwanted_cpp(self, relative_path: Path, body: str) -> bool:
        if relative_path.suffix not in {".cc", ".cpp", ".cxx"}:
            return False
        stripped = "\n".join(
            line.strip()
            for line in body.splitlines()
            if line.strip() and not line.strip().startswith("//")
        )
        if not stripped:
            return True
        if "int main(" in stripped or "cSimulation" in stripped:
            return True
        return relative_path.name in {"Simulation.cc", "Network.cc"} and "Define_Module" not in stripped

    def _is_placeholder_auxiliary_file(self, relative_path: Path, body: str) -> bool:
        if relative_path.name in {"omnetpp.ini", "Network.ned"}:
            return False
        meaningful = [
            line.strip().lower()
            for line in body.splitlines()
            if line.strip() and not line.strip().startswith("//")
        ]
        if not meaningful:
            return True
        joined = " ".join(meaningful)
        placeholder_markers = (
            "intentionally left blank",
            "intentionally omitted",
            "placeholder",
            "kept empty",
            "no custom c++ needed",
        )
        return any(marker in joined for marker in placeholder_markers)

    def _dedupe_configured_network_neds(self, files: dict[Path, list[str]]) -> dict[Path, list[str]]:
        ini_body = "\n".join(files.get(Path("omnetpp.ini"), []))
        match = INI_NETWORK_RE.search(ini_body)
        if not match:
            return files
        configured_network = match.group(1).split(".")[-1]
        defining_paths: list[Path] = []
        for relative_path, lines in files.items():
            if relative_path.suffix != ".ned":
                continue
            body = self._sanitize_ned_body("\n".join(lines))
            defined_networks = set(NETWORK_RE.findall(body))
            if configured_network in defined_networks:
                defining_paths.append(relative_path)
        if len(defining_paths) <= 1:
            return files

        preferred = self._choose_configured_network_ned(configured_network, defining_paths)
        return {
            relative_path: lines
            for relative_path, lines in files.items()
            if relative_path.suffix != ".ned" or relative_path not in defining_paths or relative_path == preferred
        }

    def _choose_configured_network_ned(self, configured_network: str, paths: list[Path]) -> Path:
        exact_name = Path(f"{configured_network}.ned")
        for path in reversed(paths):
            if path.name == exact_name.name:
                return path
        for path in reversed(paths):
            if path.name == "Network.ned":
                return path
        return paths[-1]
