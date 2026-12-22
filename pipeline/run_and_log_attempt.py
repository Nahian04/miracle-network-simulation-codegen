from __future__ import annotations

import argparse
import csv
import os
import re
import signal
import subprocess
from pathlib import Path

from frameworks import FRAMEWORK_NAMES, FrameworkSpec, get_framework_spec
from log_attempt_result import append_result_row, build_result_row


ERROR_PATTERNS = (
    re.compile(r"\berror:", re.IGNORECASE),
    re.compile(r"\bfatal error:", re.IGNORECASE),
    re.compile(r"\bNS_FATAL\b"),
    re.compile(r'^msg="'),
    re.compile(r"\bException:"),
)
RUN_LOG_FAILURE_PATTERNS = (
    re.compile(r"Traceback \(most recent call last\):"),
    re.compile(r"\bModuleNotFoundError:"),
    re.compile(r"\bNotImplementedError:"),
    re.compile(r"\bInternal error:"),
    re.compile(r"\bFatal error:"),
    re.compile(r"\bAssertionError:"),
    re.compile(r"\bruntime timeout after\b", re.IGNORECASE),
)
FILE_LITERAL_RE = re.compile(r'"([^"\n]+?\.[A-Za-z0-9]{1,8})"')


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Copy a generated source file into the framework runtime target, build/run it, "
            "and append the result log automatically."
        )
    )
    parser.add_argument("--output-dir", required=True, help="Directory where attempt_log.csv/jsonl will be stored.")
    parser.add_argument(
        "--framework",
        default="ns3",
        choices=FRAMEWORK_NAMES,
        help="Framework adapter used for build/run execution.",
    )
    parser.add_argument("--framework-root", default="", help="Framework root directory for the selected adapter.")
    parser.add_argument("--case-id", required=True, help="Case identifier, for example cmp_267_new_only.")
    parser.add_argument("--variant", required=True, help="Variant name, for example 04_evidence.")
    parser.add_argument(
        "--sample-label",
        default="",
        help="Optional sample label. If omitted, the script auto-increments it from the existing log.",
    )
    parser.add_argument("--source-path", default="", help="Generated source file to materialize into the framework target.")
    parser.add_argument("--context-path", default="", help="Context JSON used for generation.")
    parser.add_argument("--ir-path", default="", help="Task IR JSON used for generation.")
    parser.add_argument("--notes", default="", help="Optional short notes.")
    parser.add_argument(
        "--skip-run",
        action="store_true",
        help="Only build the sample and log run_status=not_run.",
    )
    parser.add_argument(
        "--run-timeout-sec",
        type=float,
        default=None,
        help="Wall-clock timeout for runtime execution in seconds. Omit to disable; 0 also disables.",
    )
    return parser.parse_args()


def sanitize_name(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_]+", "_", value).strip("_")


def short_case_token(case_id: str) -> str:
    cleaned = sanitize_name(case_id)
    if not cleaned:
        return "case"
    tail = cleaned.rsplit("_", 1)[-1]
    return tail if tail else cleaned[:24]


def resolve_sample_label(output_dir: Path, case_id: str, variant: str, requested_label: str) -> str:
    cleaned = requested_label.strip()
    if cleaned:
        return cleaned

    log_path = output_dir / "attempt_log.csv"
    next_index = 1
    if log_path.exists():
        with log_path.open(newline="", encoding="utf-8") as handle:
            reader = csv.DictReader(handle)
            for row in reader:
                if row.get("case_id", "").strip() != case_id.strip():
                    continue
                if row.get("variant", "").strip() != variant.strip():
                    continue
                sample_label = row.get("sample_label", "").strip()
                match = re.fullmatch(r"sample_(\d+)", sample_label)
                if match:
                    next_index = max(next_index, int(match.group(1)) + 1)
    return f"sample_{next_index:03d}"


def pick_first_error(output: str) -> str:
    for line in output.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        for pattern in ERROR_PATTERNS:
            if pattern.search(stripped):
                return stripped
    for line in output.splitlines():
        stripped = line.strip()
        if stripped:
            return stripped
    return ""


def pick_first_run_log_failure(output: str) -> str:
    for line in output.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        for pattern in RUN_LOG_FAILURE_PATTERNS:
            if pattern.search(stripped):
                return stripped
    return ""


def format_timeout_seconds(timeout_sec: float) -> str:
    return str(int(timeout_sec)) if float(timeout_sec).is_integer() else f"{timeout_sec:.3f}".rstrip("0").rstrip(".")


def normalize_command_output(value: str | bytes | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def run_command(cmd: list[str], cwd: Path, *, timeout_sec: float | None = None) -> tuple[int, str, bool]:
    process = subprocess.Popen(
        cmd,
        cwd=str(cwd),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        start_new_session=True,
    )
    try:
        output, _ = process.communicate(timeout=timeout_sec if timeout_sec and timeout_sec > 0 else None)
        return process.returncode, output, False
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError:
            process.kill()
        output, _ = process.communicate()
        combined_output = normalize_command_output(output)
        timeout_label = format_timeout_seconds(float(timeout_sec or 0))
        combined_output += (
            f"\n[simulation_codegen-timeout] runtime timeout after {timeout_label}s; "
            f"terminated command: {' '.join(cmd)}\n"
        )
        return 124, combined_output, True


def is_relative_runtime_path(path_text: str) -> bool:
    candidate = Path(path_text)
    return not candidate.is_absolute()


def extract_runtime_file_literals(code_text: str) -> list[str]:
    seen: set[str] = set()
    literals: list[str] = []
    for match in FILE_LITERAL_RE.finditer(code_text):
        literal = match.group(1).strip()
        if not literal or not is_relative_runtime_path(literal):
            continue
        normalized = literal.replace("\\", "/")
        if normalized in seen:
            continue
        seen.add(normalized)
        literals.append(normalized)
    return literals


def resolve_support_file(source_roots: list[Path], relative_path: str) -> Path | None:
    relative_candidate = Path(relative_path)
    basename = relative_candidate.name
    for root in source_roots:
        exact_candidate = root / relative_candidate
        if exact_candidate.exists() and exact_candidate.is_file():
            return exact_candidate

    matches: list[Path] = []
    for root in source_roots:
        if not root.exists():
            continue
        matches.extend(path for path in root.rglob(basename) if path.is_file())
    if not matches:
        return None

    normalized_parts = tuple(part for part in relative_candidate.parts if part not in ("", "."))
    if len(normalized_parts) > 1:
        for match in matches:
            match_parts = match.parts
            if tuple(match_parts[-len(normalized_parts):]) == normalized_parts:
                return match
    if len(matches) == 1:
        return matches[0]
    return None


def stage_runtime_support_files(
    *,
    code_text: str,
    output_dir: Path,
    framework_root: Path,
    framework_spec: FrameworkSpec,
) -> list[Path]:
    literals = extract_runtime_file_literals(code_text)
    if not literals:
        return []

    source_roots = framework_spec.runtime_support_source_roots(
        output_dir=output_dir,
        framework_root=framework_root,
    )
    staged_paths: list[Path] = []
    for literal in literals:
        target_path = framework_root / Path(literal)
        if target_path.exists():
            continue
        source_path = resolve_support_file(source_roots, literal)
        if source_path is None:
            continue
        target_path.parent.mkdir(parents=True, exist_ok=True)
        target_path.write_bytes(source_path.read_bytes())
        staged_paths.append(target_path)
    return staged_paths


def cleanup_staged_paths(paths: list[Path], framework_root: Path) -> None:
    for path in paths:
        try:
            if path.exists():
                path.unlink()
            parent = path.parent
            while parent != framework_root and parent.exists():
                try:
                    parent.rmdir()
                except OSError:
                    break
                parent = parent.parent
        except OSError:
            continue


def resolve_framework_root(args: argparse.Namespace) -> Path:
    root_value = args.framework_root.strip()
    if not root_value:
        raise ValueError("--framework-root is required")
    return Path(root_value).expanduser().resolve()


def resolve_source_path(args: argparse.Namespace) -> Path:
    source_value = args.source_path.strip()
    if not source_value:
        raise ValueError("--source-path is required")
    return Path(source_value).expanduser().resolve()


def main() -> None:
    args = parse_args()
    if args.run_timeout_sec is not None and args.run_timeout_sec < 0:
        raise ValueError("--run-timeout-sec must be >= 0")
    output_dir = Path(args.output_dir)
    framework_spec = get_framework_spec(args.framework)
    framework_root = resolve_framework_root(args)
    source_path = resolve_source_path(args)
    sample_label = resolve_sample_label(output_dir, args.case_id, args.variant, args.sample_label)

    framework_spec.validate_root(framework_root)
    if not source_path.exists():
        raise FileNotFoundError(f"Generated source file not found: {source_path}")

    target_name = sanitize_name(f"case_{short_case_token(args.case_id)}_{args.variant}_{sample_label}")
    target_path = framework_spec.materialize_source(
        framework_root=framework_root,
        source_path=source_path,
        target_name=target_name,
    )
    logs_dir = output_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    build_log_path = logs_dir / f"{target_name}.build.log"
    run_log_path = logs_dir / f"{target_name}.run.log"

    code_text = source_path.read_text(encoding="utf-8", errors="replace")

    build_cmd = framework_spec.build_command(framework_root=framework_root, target_name=target_name)
    if build_cmd is None:
        build_rc, build_output = 0, ""
    else:
        build_rc, build_output, _ = run_command(build_cmd, framework_root)
    build_log_path.write_text(build_output, encoding="utf-8")

    build_status = "build_ok" if build_rc == 0 else "build_fail"
    run_status = "not_run"
    first_error = ""

    if build_rc != 0:
        first_error = pick_first_error(build_output)
    elif not args.skip_run:
        staged_paths = stage_runtime_support_files(
            code_text=code_text,
            output_dir=output_dir,
            framework_root=framework_root,
            framework_spec=framework_spec,
        )
        try:
            run_cmd = framework_spec.run_command(framework_root=framework_root, target_name=target_name)
            if run_cmd is None:
                run_rc, run_output, run_timed_out = 0, "", False
            else:
                run_rc, run_output, run_timed_out = run_command(
                    run_cmd,
                    framework_root,
                    timeout_sec=args.run_timeout_sec if args.run_timeout_sec and args.run_timeout_sec > 0 else None,
                )
        finally:
            cleanup_staged_paths(staged_paths, framework_root)
        run_log_path.write_text(run_output, encoding="utf-8")
        run_log_failure = pick_first_run_log_failure(run_output)
        run_status = "run_ok" if run_rc == 0 and not run_log_failure and not run_timed_out else "run_fail"
        if run_timed_out:
            first_error = f"runtime timeout after {format_timeout_seconds(float(args.run_timeout_sec or 0))}s"
        elif run_rc != 0:
            first_error = pick_first_error(run_output)
        elif run_log_failure:
            first_error = run_log_failure

    notes = args.notes.strip()
    log_note_parts = [notes] if notes else []
    log_note_parts.append(f"framework={framework_spec.name}")
    log_note_parts.append(f"build_log={build_log_path}")
    if build_status == "build_ok" and not args.skip_run:
        log_note_parts.append(f"run_log={run_log_path}")
        if args.run_timeout_sec is not None and args.run_timeout_sec > 0:
            log_note_parts.append(f"run_timeout_sec={format_timeout_seconds(args.run_timeout_sec)}")
    log_note_parts.append(f"target_path={target_path}")

    row = build_result_row(
        case_id=args.case_id,
        variant=args.variant,
        sample_label=sample_label,
        build_status=build_status,
        run_status=run_status,
        first_error=first_error,
        cc_path=str(source_path),
        context_path=args.context_path,
        ir_path=args.ir_path,
        notes=" | ".join(log_note_parts),
    )
    append_result_row(output_dir, row)


if __name__ == "__main__":
    main()
