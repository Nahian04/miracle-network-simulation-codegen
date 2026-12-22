from __future__ import annotations

import argparse
import csv
import json
import re
from pathlib import Path
from typing import Any


ERROR_PATTERNS = (
    re.compile(r"fatal error:\s*(.+)"),
    re.compile(r"(?<!fatal )error:\s*(.+)"),
    re.compile(r'aborted\..*msg="([^"]+)"'),
    re.compile(r'NS_ASSERT failed, .*msg="([^"]+)"'),
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Parse a logged Attempt-0 build/run failure into generic structured error JSON."
    )
    parser.add_argument("--output-dir", required=True, help="Case directory containing attempt_log.csv and logs/.")
    parser.add_argument("--case-id", required=True, help="Case identifier, for example cmp_267.")
    parser.add_argument("--variant", required=True, help="Source Attempt-0 variant name.")
    parser.add_argument(
        "--sample-label",
        default="latest",
        help="Specific sample label to parse, or 'latest' to use the newest logged sample for the variant.",
    )
    parser.add_argument("--output", default="", help="Optional parsed-error JSON output path.")
    parser.add_argument("--max-errors", type=int, default=8, help="Maximum number of structured errors to keep.")
    return parser.parse_args()


def strip_ansi(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", text or "")


def camel_split_token(token: str) -> list[str]:
    pieces: list[str] = []
    for part in re.split(r"[^A-Za-z0-9:]+", token):
        if not part:
            continue
        if "::" in part:
            pieces.extend([chunk for chunk in part.split("::") if chunk])
        else:
            pieces.append(part)
    split_tokens: list[str] = []
    for piece in pieces:
        expanded = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", piece)
        split_tokens.extend(expanded.split())
    return split_tokens


def tokenize_keywords(text: str) -> list[str]:
    keywords: list[str] = []
    seen: set[str] = set()
    for raw in re.findall(r"[A-Za-z0-9_:+.-]+", text or ""):
        for token in camel_split_token(raw):
            lowered = token.lower().strip()
            if len(lowered) <= 1 or lowered in seen:
                continue
            seen.add(lowered)
            keywords.append(lowered)
    return keywords


def dedupe_preserve(values: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for value in values:
        cleaned = str(value).strip()
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        out.append(cleaned)
    return out


def load_rows(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        raise FileNotFoundError(f"Attempt log does not exist: {path}")
    with path.open(newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def select_row(rows: list[dict[str, str]], case_id: str, variant: str, sample_label: str) -> dict[str, str]:
    matches = [
        row
        for row in rows
        if row.get("case_id", "").strip() == case_id.strip()
        and row.get("variant", "").strip() == variant.strip()
    ]
    if not matches:
        raise ValueError(f"No logged rows found for case_id={case_id!r}, variant={variant!r}")
    if sample_label.strip().lower() == "latest":
        return matches[-1]
    for row in reversed(matches):
        if row.get("sample_label", "").strip() == sample_label.strip():
            return row
    raise ValueError(
        f"No logged row found for case_id={case_id!r}, variant={variant!r}, sample_label={sample_label!r}"
    )


def parse_notes_map(notes: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for part in str(notes).split("|"):
        cleaned = part.strip()
        if "=" not in cleaned:
            continue
        key, value = cleaned.split("=", 1)
        values[key.strip()] = value.strip()
    return values


def read_optional_text(path_str: str) -> str:
    cleaned = str(path_str).strip()
    if not cleaned:
        return ""
    path = Path(cleaned).expanduser()
    if not path.exists() or not path.is_file():
        return ""
    return path.read_text(encoding="utf-8", errors="replace")


def tail_feedback(build_text: str, run_text: str, *, max_lines: int = 220, max_chars: int = 14000) -> str:
    combined = "\n\n".join(part.strip() for part in [build_text, run_text] if part.strip())
    combined = strip_ansi(combined)
    lines = combined.splitlines()
    if len(lines) > max_lines:
        lines = lines[-max_lines:]
    clipped = "\n".join(lines)
    if len(clipped) > max_chars:
        clipped = clipped[-max_chars:]
    return clipped.strip()


def add_error(
    errors: list[dict[str, Any]],
    seen: set[tuple[str, str, str]],
    *,
    error_text: str,
    error_type: str,
    symbol: str,
    line_index: int,
    line_excerpt: str,
    max_errors: int,
) -> None:
    key = (error_text.strip(), error_type.strip(), symbol.strip())
    if not error_text.strip() or key in seen or len(errors) >= max_errors:
        return
    seen.add(key)
    error_id = f"error_{len(errors) + 1}"
    evidence_keywords = dedupe_preserve(tokenize_keywords(symbol) + tokenize_keywords(error_text))[:12]
    errors.append(
        {
            "error_id": error_id,
            "error_key": error_id,
            "error_text": error_text.strip(),
            "error_type": error_type.strip(),
            "symbol": symbol.strip(),
            "repair_focus": [error_type.replace("_", " ")],
            "evidence_keywords": evidence_keywords,
            "line_index": line_index,
            "line_excerpt": line_excerpt.strip(),
        }
    )


def classify_line(line: str) -> tuple[str, str, str] | None:
    match = re.search(r"fatal error:\s*(.+)", line)
    if match:
        target = match.group(1).strip()
        return "missing_header", target.split(":", 1)[0].strip(), target

    match = re.search(r"error:\s*‘([^’]+)’ was not declared in this scope", line)
    if match:
        symbol = match.group(1).strip()
        return "undeclared_symbol", symbol, line.split("error:", 1)[1].strip()

    match = re.search(r"error:\s*‘class [^’]+’ has no member named ‘([^’]+)’", line)
    if match:
        symbol = match.group(1).strip()
        return "missing_member", symbol, line.split("error:", 1)[1].strip()

    match = re.search(r"error:\s*‘([^’]+)’ is not a member of ‘([^’]+)’", line)
    if match:
        symbol = f"{match.group(2).strip()}::{match.group(1).strip()}"
        return "missing_member", symbol, line.split("error:", 1)[1].strip()

    match = re.search(r"error:\s*no matching function for call to ‘([^’]+)’", line)
    if match:
        return "wrong_signature", match.group(1).strip(), line.split("error:", 1)[1].strip()

    match = re.search(r"error:\s*cannot convert ‘([^’]+)’ to ‘([^’]+)’", line)
    if match:
        return "type_conversion", f"{match.group(1).strip()} -> {match.group(2).strip()}", line.split("error:", 1)[1].strip()

    match = re.search(r"error:\s*‘([^’]+)’ marked ‘override’, but does not override", line)
    if match:
        return "virtual_override_mismatch", match.group(1).strip(), line.split("error:", 1)[1].strip()

    match = re.search(r"error:\s*passing ‘const ([^’]+)’ as ‘this’ argument discards qualifiers", line)
    if match:
        return "const_qualification", match.group(1).strip(), line.split("error:", 1)[1].strip()

    match = re.search(r"error:\s*invalid cast to abstract class type ‘([^’]+)’", line)
    if match:
        return "invalid_cast", match.group(1).strip(), line.split("error:", 1)[1].strip()

    match = re.search(r'NS_ASSERT failed, .*msg="([^"]+)"', line)
    if match:
        return "runtime_assert", match.group(1).strip(), match.group(1).strip()

    match = re.search(r'aborted\..*msg="([^"]+)"', line)
    if match:
        return "runtime_fatal", match.group(1).strip(), match.group(1).strip()

    if "Attempted to dereference zero pointer" in line:
        return "null_dereference", "null pointer access", "Attempted to dereference zero pointer"

    return None


def generic_error_target(line: str) -> str | None:
    for pattern in ERROR_PATTERNS:
        match = pattern.search(line)
        if match:
            return match.group(1).strip()
    return None


def diagnose_feedback(feedback: str, *, max_errors: int) -> list[dict[str, Any]]:
    text = strip_ansi(feedback)
    lines = text.splitlines()
    errors: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    consumed_lines: set[int] = set()

    for line_index, raw_line in enumerate(lines):
        line = raw_line.strip()
        if not line:
            continue
        classified = classify_line(line)
        if classified is None:
            continue
        error_type, symbol, error_text = classified
        add_error(
            errors,
            seen,
            error_text=error_text,
            error_type=error_type,
            symbol=symbol,
            line_index=line_index,
            line_excerpt=line,
            max_errors=max_errors,
        )
        consumed_lines.add(line_index)
        if len(errors) >= max_errors:
            return errors

    for line_index, raw_line in enumerate(lines):
        line = raw_line.strip()
        if not line or line_index in consumed_lines:
            continue
        target = generic_error_target(line)
        if not target:
            continue
        add_error(
            errors,
            seen,
            error_text=target,
            error_type="generic_failure",
            symbol=target,
            line_index=line_index,
            line_excerpt=line,
            max_errors=max_errors,
        )
        if len(errors) >= max_errors:
            break

    return errors


def build_feedback_excerpt(feedback: str, errors: list[dict[str, Any]], *, radius: int = 1, max_chars: int = 5000) -> str:
    lines = strip_ansi(feedback).splitlines()
    if not lines:
        return ""
    keep_indexes: list[int] = []
    for item in errors:
        idx = int(item.get("line_index", -1))
        if idx < 0:
            continue
        start = max(0, idx - radius)
        end = min(len(lines), idx + radius + 1)
        keep_indexes.extend(range(start, end))
    if not keep_indexes:
        excerpt = "\n".join(line for line in lines[-20:] if line.strip())
        return excerpt[-max_chars:].strip()
    ordered = sorted(set(keep_indexes))
    excerpt_lines: list[str] = []
    last = -99
    for idx in ordered:
        if excerpt_lines and idx > last + 1:
            excerpt_lines.append("...")
        excerpt_lines.append(lines[idx])
        last = idx
    excerpt = "\n".join(excerpt_lines).strip()
    return excerpt[-max_chars:].strip()


def build_output_payload(row: dict[str, str], feedback: str, errors: list[dict[str, Any]]) -> dict[str, Any]:
    feedback_excerpt = build_feedback_excerpt(feedback, errors)
    return {
        "source_variant": row.get("variant", "").strip(),
        "source_sample_label": row.get("sample_label", "").strip(),
        "build_status": row.get("build_status", "").strip(),
        "run_status": row.get("run_status", "").strip(),
        "first_error": row.get("first_error", "").strip(),
        "raw_errors": errors,
        "feedback_excerpt": feedback_excerpt,
        "parser_debug": {
            "parser_version": "deterministic_v3_generic",
            "raw_error_count": len(errors),
            "feedback_line_count": len(strip_ansi(feedback).splitlines()),
        },
    }


def main() -> None:
    args = parse_args()
    output_dir = Path(args.output_dir).expanduser().resolve()
    rows = load_rows(output_dir / "attempt_log.csv")
    row = select_row(rows, args.case_id, args.variant, args.sample_label)
    notes_map = parse_notes_map(row.get("notes", ""))
    build_feedback = read_optional_text(notes_map.get("build_log", ""))
    run_feedback = read_optional_text(notes_map.get("run_log", ""))
    feedback = tail_feedback(build_feedback, run_feedback)
    errors = diagnose_feedback(feedback, max_errors=args.max_errors)
    payload = build_output_payload(row, feedback, errors)

    output_path = Path(args.output).expanduser().resolve() if args.output.strip() else output_dir / f"{args.variant}_parsed_errors.json"
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Saved parsed errors to {output_path}")


if __name__ == "__main__":
    main()
