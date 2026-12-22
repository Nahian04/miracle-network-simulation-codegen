from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path


XMLDOC_REF_RE = re.compile(r"\bxmldoc\(\s*['\"]([^'\"]+)['\"]\s*\)")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build or run one generated OMNeT++/INET case project.")
    parser.add_argument("action", choices=("build", "run"))
    parser.add_argument("framework_root")
    parser.add_argument("target_name")
    return parser.parse_args()


def run(cmd: list[str], *, cwd: Path, timeout: int | None = None) -> int:
    try:
        completed = subprocess.run(
            cmd,
            cwd=cwd,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        if exc.stdout:
            output = exc.stdout.decode(errors="replace") if isinstance(exc.stdout, bytes) else exc.stdout
            print(output, end="")
        print(f"ERROR: command timed out after {timeout}s: {' '.join(cmd)}", file=sys.stderr)
        return 124
    if completed.stdout:
        print(completed.stdout, end="")
    return completed.returncode


def require_tool(name: str) -> str:
    path = shutil.which(name)
    if path is None:
        print(f"ERROR: required OMNeT++/INET tool not found on PATH: {name}", file=sys.stderr)
        return ""
    return path


def resolve_inet_root() -> Path | None:
    raw = os.getenv("INET_ROOT", "").strip()
    if not raw:
        print("ERROR: INET_ROOT must point to the installed INET source/build tree", file=sys.stderr)
        return None
    inet_root = Path(raw).expanduser().resolve()
    if not inet_root.is_dir():
        print(f"ERROR: INET_ROOT is not a directory: {inet_root}", file=sys.stderr)
        return None
    if not (inet_root / "src").is_dir():
        print(f"ERROR: INET_ROOT does not contain src/: {inet_root}", file=sys.stderr)
        return None
    return inet_root


def find_inet_library(inet_root: Path) -> Path | None:
    candidates = [
        inet_root / "src" / "libINET.so",
        inet_root / "src" / "INET",
        inet_root / "out" / "gcc-release" / "src" / "libINET.so",
        inet_root / "out" / "gcc-debug" / "src" / "libINET.so",
    ]
    for candidate in candidates:
        if candidate.exists():
            return candidate
    matches = sorted(inet_root.glob("out/**/libINET.so"))
    if matches:
        return matches[0]
    print("ERROR: could not locate INET runtime library; build INET first", file=sys.stderr)
    return None


def ned_path(project_dir: Path, inet_root: Path) -> str:
    return f"{project_dir}:{inet_root / 'src'}"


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


def missing_xmldoc_files(project_dir: Path) -> list[str]:
    missing: list[str] = []
    for source_path in sorted(project_dir.rglob("*")):
        if source_path.suffix not in {".ini", ".ned"} or not source_path.is_file():
            continue
        text = source_path.read_text(encoding="utf-8", errors="replace")
        for ref in XMLDOC_REF_RE.findall(text):
            cleaned_ref = ref.strip()
            if not cleaned_ref or cleaned_ref.startswith("<") or "://" in cleaned_ref:
                continue
            candidate = (source_path.parent / cleaned_ref).resolve()
            try:
                candidate.relative_to(project_dir.resolve())
            except ValueError:
                missing.append(f"{source_path.relative_to(project_dir)} references external path outside case: {cleaned_ref}")
                continue
            if not candidate.exists():
                missing.append(f"{source_path.relative_to(project_dir)} references missing xmldoc file: {cleaned_ref}")
    return missing


def validate_ned_ini_case(project_dir: Path, inet_root: Path, inet_lib: Path) -> int:
    ini_path = project_dir / "omnetpp.ini"
    opp_run = require_tool("opp_run")
    if not opp_run:
        return 1

    timeout = int(os.getenv("INET_VALIDATE_TIMEOUT", "45"))
    command = [
        opp_run,
        "-u",
        "Cmdenv",
        "-n",
        ned_path(project_dir, inet_root),
        "-l",
        str(inet_lib),
        "--sim-time-limit=0s",
        "--cmdenv-express-mode=true",
        str(ini_path),
    ]
    print("Validating INET NED/INI load with OMNeT++ before run...")
    return run(command, cwd=project_dir, timeout=timeout)


def build_case(framework_root: Path, target_name: str) -> int:
    project_dir = case_dir(framework_root, target_name)
    if not project_dir.is_dir():
        print(f"ERROR: generated INET case directory not found: {project_dir}", file=sys.stderr)
        return 1
    if not any(project_dir.glob("*.ned")):
        print("ERROR: generated INET bundle did not contain a .ned file", file=sys.stderr)
        return 1
    if not (project_dir / "omnetpp.ini").exists():
        print("ERROR: generated INET bundle did not contain omnetpp.ini", file=sys.stderr)
        return 1
    missing_xml = missing_xmldoc_files(project_dir)
    if missing_xml:
        print("ERROR: generated INET bundle has unresolved xmldoc() file references:", file=sys.stderr)
        for item in missing_xml:
            print(f"  - {item}", file=sys.stderr)
        return 1

    inet_root = resolve_inet_root()
    if inet_root is None:
        return 1
    inet_lib = find_inet_library(inet_root)
    if inet_lib is None:
        return 1

    if not has_custom_cpp(project_dir):
        return validate_ned_ini_case(project_dir, inet_root, inet_lib)

    opp_makemake = require_tool("opp_makemake")
    make = require_tool(os.getenv("INET_MAKE", "make"))
    if not opp_makemake or not make:
        return 1

    rc = run(
        [
            opp_makemake,
            "-f",
            "--deep",
            "-I",
            str(inet_root / "src"),
            "-L",
            str(inet_lib.parent),
            f"-l{os.getenv('INET_LIB_NAME', 'INET')}",
            "-o",
            target_name,
        ],
        cwd=project_dir,
    )
    if rc != 0:
        return rc
    rc = run([make, f"-j{os.cpu_count() or 1}"], cwd=project_dir)
    if rc != 0:
        return rc
    return validate_ned_ini_case(project_dir, inet_root, inet_lib)


def run_case(framework_root: Path, target_name: str) -> int:
    project_dir = case_dir(framework_root, target_name)
    ini_path = project_dir / "omnetpp.ini"
    if not ini_path.exists():
        print(f"ERROR: omnetpp.ini not found: {ini_path}", file=sys.stderr)
        return 1

    inet_root = resolve_inet_root()
    if inet_root is None:
        return 1
    inet_lib = find_inet_library(inet_root)
    if inet_lib is None:
        return 1

    command = [
        require_tool("opp_run"),
        "-u",
        "Cmdenv",
        "-n",
        ned_path(project_dir, inet_root),
        "-l",
        str(inet_lib),
        str(ini_path),
    ]
    if not command[0]:
        return 1
    return run(command, cwd=project_dir)


def main() -> None:
    args = parse_args()
    framework_root = Path(args.framework_root).expanduser().resolve()
    if args.action == "build":
        raise SystemExit(build_case(framework_root, args.target_name))
    raise SystemExit(run_case(framework_root, args.target_name))


if __name__ == "__main__":
    main()
