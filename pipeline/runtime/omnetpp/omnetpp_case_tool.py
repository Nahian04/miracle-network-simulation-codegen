from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build or run one generated OMNeT++ case project.")
    parser.add_argument("action", choices=("build", "run"))
    parser.add_argument("framework_root")
    parser.add_argument("target_name")
    return parser.parse_args()


def run(cmd: list[str], *, cwd: Path) -> int:
    completed = subprocess.run(
        cmd,
        cwd=cwd,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    if completed.stdout:
        print(completed.stdout, end="")
    return completed.returncode


def require_tool(name: str) -> str:
    path = shutil.which(name)
    if path is None:
        print(f"ERROR: required OMNeT++ tool not found on PATH: {name}", file=sys.stderr)
        return ""
    return path


def case_dir(framework_root: Path, target_name: str) -> Path:
    return framework_root / "generated_cases" / target_name


def has_custom_cpp(project_dir: Path) -> bool:
    for cpp_path in list(project_dir.glob("*.cc")) + list(project_dir.glob("**/*.cc")):
        text = cpp_path.read_text(encoding="utf-8", errors="replace")
        meaningful_lines = [
            line.strip()
            for line in text.splitlines()
            if line.strip() and not line.strip().startswith("//")
        ]
        if meaningful_lines:
            return True
    return False


def build_case(framework_root: Path, target_name: str) -> int:
    project_dir = case_dir(framework_root, target_name)
    if not project_dir.is_dir():
        print(f"ERROR: generated OMNeT++ case directory not found: {project_dir}", file=sys.stderr)
        return 1
    if not any(project_dir.glob("*.ned")):
        print("ERROR: generated OMNeT++ bundle did not contain a .ned file", file=sys.stderr)
        return 1
    if not (project_dir / "omnetpp.ini").exists():
        print("ERROR: generated OMNeT++ bundle did not contain omnetpp.ini", file=sys.stderr)
        return 1
    if not has_custom_cpp(project_dir):
        print("No custom C++ files found; treating NED/INI-only OMNeT++ case as build_ok.")
        return 0

    opp_makemake = require_tool("opp_makemake")
    make = require_tool(os.getenv("OMNETPP_MAKE", "make"))
    if not opp_makemake or not make:
        return 1

    rc = run([opp_makemake, "-f", "--deep", "-o", target_name], cwd=project_dir)
    if rc != 0:
        return rc
    return run([make, f"-j{os.cpu_count() or 1}"], cwd=project_dir)


def run_case(framework_root: Path, target_name: str) -> int:
    project_dir = case_dir(framework_root, target_name)
    executable = project_dir / target_name
    ini_path = project_dir / "omnetpp.ini"
    if not executable.exists():
        print(f"ERROR: OMNeT++ executable not found: {executable}", file=sys.stderr)
        return 1
    if not ini_path.exists():
        print(f"ERROR: omnetpp.ini not found: {ini_path}", file=sys.stderr)
        return 1
    return run([str(executable), "-u", "Cmdenv", "-n", ".", str(ini_path)], cwd=project_dir)


def main() -> None:
    args = parse_args()
    framework_root = Path(args.framework_root).expanduser().resolve()
    if args.action == "build":
        raise SystemExit(build_case(framework_root, args.target_name))
    raise SystemExit(run_case(framework_root, args.target_name))


if __name__ == "__main__":
    main()
