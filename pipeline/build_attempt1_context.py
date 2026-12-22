from __future__ import annotations

import argparse
import json
import math
import re
from pathlib import Path
from typing import Any

import numpy as np

from run_attempt0_coder import load_context_package, load_ir, save_code
from run_stage1_retrieval import DEFAULT_VECTOR_MODEL, encode_normalized_texts, load_embedding_model


VECTOR_WEIGHT = 0.35
SPARSE_WEIGHT = 0.55
IR_BONUS_WEIGHT = 0.10


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build a Stage-2 repair context package for Attempt-1 from parsed errors and the Attempt-0 shortlisted records."
    )
    parser.add_argument("--context-input", required=True, help="Attempt-0 common_context.json path.")
    parser.add_argument("--parsed-errors-input", required=True, help="Parsed error JSON path.")
    parser.add_argument("--ir-input", default="", help="Optional common_ir.json path.")
    parser.add_argument("--vector-model", default=DEFAULT_VECTOR_MODEL, help="SentenceTransformer model for Stage-2 repair reranking.")
    parser.add_argument("--max-units", type=int, default=4, help="Maximum number of code units to keep in the repair package.")
    parser.add_argument("--max-apis", type=int, default=6, help="Maximum number of APIs to keep in the repair package.")
    parser.add_argument("--max-docs", type=int, default=2, help="Maximum number of docs to keep in the repair package.")
    parser.add_argument("--per-error-top-k", type=int, default=3, help="How many top unit candidates to record per parsed error.")
    parser.add_argument("--output", required=True, help="Repair context JSON output path.")
    return parser.parse_args()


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
            if len(lowered) <= 1:
                continue
            if lowered in seen:
                continue
            seen.add(lowered)
            keywords.append(lowered)
    return keywords


def normalize_scores(values: list[float]) -> list[float]:
    if not values:
        return []
    low = min(values)
    high = max(values)
    if math.isclose(low, high):
        return [0.0 for _ in values]
    return [(value - low) / (high - low) for value in values]


def load_parsed_errors(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    effective_view = payload.get("effective_error_view", {})
    effective_items = effective_view.get("error_items", []) if isinstance(effective_view, dict) else []
    if not (
        isinstance(effective_items, list)
        and effective_items
    ) and not any(
        isinstance(payload.get(key), list)
        for key in ("raw_errors", "errors")
    ):
        raise ValueError(f"Parsed errors JSON is missing effective/raw errors lists: {path}")
    return payload


def synthesize_fallback_error(parsed_errors: dict[str, Any]) -> dict[str, Any]:
    first_error = str(parsed_errors.get("first_error", "")).strip()
    raw_errors = list(parsed_errors.get("raw_errors", []))
    symbol = str(raw_errors[0].get("symbol", "")).strip() if raw_errors else ""
    if not symbol:
        symbol = first_error or "runtime failure"
    error_text = first_error or "Build or run failure without a structured parser match."
    evidence_keywords = dedupe_preserve(
        tokenize_keywords(symbol)
        + tokenize_keywords(error_text)
    )[:24]
    repair_hint = "Use the first failing build/run message to localize the subsystem and rewrite the code with a supported framework pattern."
    return {
        "error_id": "error_1",
        "error_key": "error_1",
        "error_text": error_text,
        "error_type": "generic_failure",
        "symbol": symbol,
        "likely_cause": "The build or run failed for a reason reflected in the first failing message.",
        "repair_hint": repair_hint,
        "repair_focus": [
            "generic failure",
            "Use the first failing build/run message to localize the subsystem",
        ],
        "evidence_keywords": evidence_keywords,
        "query_terms": evidence_keywords[:10],
        "framework_hints": [repair_hint],
    }


def extract_effective_errors(parsed_errors: dict[str, Any]) -> list[dict[str, Any]]:
    effective_view = parsed_errors.get("effective_error_view", {})
    items = effective_view.get("error_items", []) if isinstance(effective_view, dict) else []
    if isinstance(items, list) and items:
        return list(items)
    for key in ("raw_errors", "errors"):
        value = parsed_errors.get(key)
        if isinstance(value, list) and value:
            return list(value)
    return []


def extract_global_query_terms(parsed_errors: dict[str, Any]) -> list[str]:
    effective_view = parsed_errors.get("effective_error_view", {})
    terms = effective_view.get("global_query_terms", []) if isinstance(effective_view, dict) else []
    if isinstance(terms, list) and terms:
        return [str(item).strip() for item in terms if str(item).strip()]
    return []


def select_parsed_error_payload(parsed_errors: dict[str, Any]) -> dict[str, Any]:
    return {
        "source_variant": parsed_errors.get("source_variant", ""),
        "source_sample_label": parsed_errors.get("source_sample_label", ""),
        "build_status": parsed_errors.get("build_status", ""),
        "run_status": parsed_errors.get("run_status", ""),
        "first_error": parsed_errors.get("first_error", ""),
        "raw_errors": parsed_errors.get("raw_errors", parsed_errors.get("errors", [])),
        "effective_error_view": parsed_errors.get("effective_error_view", {}),
    }


def iter_text_leaves(value: Any) -> list[str]:
    out: list[str] = []
    if isinstance(value, str):
        cleaned = value.strip()
        if cleaned:
            out.append(cleaned)
        return out
    if isinstance(value, dict):
        for item in value.values():
            out.extend(iter_text_leaves(item))
        return out
    if isinstance(value, (list, tuple, set)):
        for item in value:
            out.extend(iter_text_leaves(item))
    return out


def build_ir_texts(ir_payload: dict[str, Any] | None, *, limit: int) -> list[str]:
    if not ir_payload:
        return []
    return dedupe_preserve(iter_text_leaves(ir_payload))[:limit]


def build_ir_tokens(ir_payload: dict[str, Any] | None) -> set[str]:
    return set(tokenize_keywords("\n".join(build_ir_texts(ir_payload, limit=12))))


def build_ir_anchor_terms(ir_payload: dict[str, Any] | None) -> list[str]:
    if not ir_payload:
        return []
    return dedupe_preserve(tokenize_keywords("\n".join(build_ir_texts(ir_payload, limit=4))))[:8]


def extract_unit_candidates(context_package: dict[str, Any]) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    for record in context_package.get("attempt0_context", {}).get("records", []):
        record_id = record.get("id", "")
        record_rank = int(record.get("rank", 9999))
        task_intent = str(record.get("task_intent", ""))
        apis = [str(item).strip() for item in record.get("apis", []) if str(item).strip()]
        docs = [str(item).strip() for item in record.get("docs", []) if str(item).strip()]
        covered_facets = [str(item).strip() for item in record.get("covered_facets", []) if str(item).strip()]
        for unit_name, code in dict(record.get("code_units", {})).items():
            unit_name = str(unit_name).strip()
            code = str(code).strip()
            if not unit_name or not code:
                continue
            unit_id = f"{record_id}::{unit_name}"
            summary_code = build_code_excerpt(code, [unit_name] + apis, max_lines=40)
            searchable_parts = [
                record_id,
                task_intent,
                unit_name,
                " ".join(covered_facets),
                " ".join(apis),
                " ".join(docs),
                code,
            ]
            searchable_text = "\n".join(part for part in searchable_parts if part).lower()
            summary_parts = [
                f"record_id: {record_id}",
                f"record_rank: {record_rank}",
                f"task_intent: {task_intent}",
                f"covered_facets: {', '.join(covered_facets)}" if covered_facets else "",
                f"apis: {', '.join(apis)}" if apis else "",
                f"unit_name: {unit_name}",
                f"code:\n{summary_code}",
            ]
            candidates.append(
                {
                    "unit_id": unit_id,
                    "record_id": record_id,
                    "record_rank": record_rank,
                    "unit_name": unit_name,
                    "code": code,
                    "apis": apis,
                    "docs": docs,
                    "covered_facets": covered_facets,
                    "task_intent": task_intent,
                    "searchable_text": searchable_text,
                    "summary_text": "\n".join(part for part in summary_parts if part),
                }
            )
    return candidates


def build_query_text(ir_payload: dict[str, Any] | None, error_item: dict[str, Any]) -> str:
    primary_focus = next((str(item).strip() for item in error_item.get("repair_focus", []) if str(item).strip()), "")
    ir_terms = ", ".join(build_ir_anchor_terms(ir_payload)[:4])
    anchor_terms = [str(item).strip() for item in error_item.get("query_terms", []) if str(item).strip()][:4]
    query_terms = ", ".join(anchor_terms)
    pieces = [
        f"Task anchors: {ir_terms}" if ir_terms else "",
        f"Observed error: {str(error_item.get('error_text', '')).strip()}",
        f"Failing symbol or API: {str(error_item.get('symbol', '')).strip()}",
        f"Repair focus: {primary_focus}" if primary_focus else "",
        f"Exact retrieval terms: {query_terms}" if query_terms else "",
    ]
    return "\n".join(part for part in pieces if part)


def build_sparse_terms(ir_payload: dict[str, Any] | None, error_item: dict[str, Any]) -> list[str]:
    sparse_terms: list[str] = []
    symbol = str(error_item.get("symbol", "")).strip()
    if symbol:
        sparse_terms.append(symbol)
    sparse_terms.extend(str(item).strip() for item in error_item.get("query_terms", []) if str(item).strip())
    sparse_terms.extend(build_ir_anchor_terms(ir_payload))
    return dedupe_preserve(sparse_terms)[:10]


def compute_line_term_hits(lines: list[str], anchor_terms: list[str]) -> list[int]:
    lowered_terms = [term.lower() for term in anchor_terms if term.strip()]
    if not lowered_terms:
        return [0 for _ in lines]
    hits: list[int] = []
    for line in lines:
        lowered = line.lower()
        hits.append(sum(1 for term in lowered_terms if term in lowered))
    return hits


def find_best_window(hit_counts: list[int], *, max_lines: int) -> tuple[int, int]:
    if not hit_counts:
        return (0, 0)
    window_size = min(max_lines, len(hit_counts))
    best_start = 0
    best_sum = -1
    running = sum(hit_counts[:window_size])
    best_sum = running
    for start in range(1, len(hit_counts) - window_size + 1):
        running += hit_counts[start + window_size - 1] - hit_counts[start - 1]
        if running > best_sum:
            best_sum = running
            best_start = start
    return best_start, best_start + window_size


def build_code_excerpt(code: str, anchor_terms: list[str], *, max_lines: int = 32) -> str:
    lines = code.splitlines()
    if len(lines) <= max_lines:
        return code
    hit_counts = compute_line_term_hits(lines, anchor_terms)
    if not any(hit_counts):
        return "\n".join(lines[:max_lines]).strip()
    start, end = find_best_window(hit_counts, max_lines=max_lines)
    return "\n".join(lines[start:end]).strip()


def extract_exact_match_lines(code: str, anchor_terms: list[str], *, max_lines: int = 8) -> list[str]:
    lines = [line.rstrip() for line in code.splitlines()]
    if not lines:
        return []
    lowered_terms = [term.lower() for term in anchor_terms if term.strip()]
    if not lowered_terms:
        return []
    matched: list[str] = []
    for line in lines:
        lowered = line.lower()
        if any(term in lowered for term in lowered_terms):
            matched.append(line.strip())
    return dedupe_preserve(matched)[:max_lines]


def select_api_evidence(apis: list[str], anchor_terms: list[str], *, max_items: int = 4) -> list[str]:
    lowered_terms = [term.lower() for term in anchor_terms if term.strip()]
    if not lowered_terms:
        return []
    scored: list[tuple[int, str]] = []
    for api in apis:
        lowered = api.lower()
        hits = sum(1 for term in lowered_terms if term in lowered)
        if hits > 0:
            scored.append((hits, api))
    scored.sort(key=lambda item: (item[0], len(item[1])), reverse=True)
    return dedupe_preserve([api for _, api in scored])[:max_items]


def compute_sparse_score(candidate: dict[str, Any], error_item: dict[str, Any], sparse_terms: list[str]) -> float:
    searchable = candidate["searchable_text"]
    apis_text = " ".join(candidate["apis"]).lower()
    unit_name = str(candidate["unit_name"]).lower()
    code = str(candidate["code"])
    symbol = str(error_item.get("symbol", "")).strip().lower()
    score = 0.0
    if symbol and symbol in searchable:
        score += 3.0
    line_hits = compute_line_term_hits(code.splitlines(), sparse_terms)
    if line_hits:
        score += float(max(line_hits)) * 2.0
    for term in sparse_terms:
        if term and term in searchable:
            score += 0.5
        if term and term in apis_text:
            score += 1.0
        if term and term in unit_name:
            score += 1.25
    return score


def compute_ir_bonus(candidate: dict[str, Any], ir_tokens: set[str]) -> float:
    if not ir_tokens:
        return 0.0
    searchable_tokens = set(tokenize_keywords(candidate["searchable_text"]))
    if not searchable_tokens:
        return 0.0
    overlap = len(ir_tokens & searchable_tokens)
    return min(1.0, overlap / max(4, len(ir_tokens)))


def rank_units_for_error(
    *,
    candidates: list[dict[str, Any]],
    ir_payload: dict[str, Any] | None,
    error_item: dict[str, Any],
    model: Any,
    ir_tokens: set[str],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    query_text = build_query_text(ir_payload, error_item)
    sparse_terms = build_sparse_terms(ir_payload, error_item)
    candidate_summaries = [item["summary_text"] for item in candidates]
    query_embedding = encode_normalized_texts(model, [query_text])[0]
    unit_embeddings = encode_normalized_texts(model, candidate_summaries)
    vector_scores = [float(score) for score in (unit_embeddings @ query_embedding)]
    sparse_scores = [compute_sparse_score(candidate, error_item, sparse_terms) for candidate in candidates]
    ir_scores = [compute_ir_bonus(candidate, ir_tokens) for candidate in candidates]
    norm_vector = normalize_scores(vector_scores)
    norm_sparse = normalize_scores(sparse_scores)

    ranked: list[dict[str, Any]] = []
    for index, candidate in enumerate(candidates):
        final_score = (
            VECTOR_WEIGHT * norm_vector[index]
            + SPARSE_WEIGHT * norm_sparse[index]
            + IR_BONUS_WEIGHT * ir_scores[index]
        )
        ranked.append(
            {
                "unit_id": candidate["unit_id"],
                "record_id": candidate["record_id"],
                "record_rank": candidate["record_rank"],
                "unit_name": candidate["unit_name"],
                "vector_score": vector_scores[index],
                "sparse_score": sparse_scores[index],
                "normalized_vector": norm_vector[index],
                "normalized_sparse": norm_sparse[index],
                "ir_bonus": ir_scores[index],
                "final_score": final_score,
            }
        )
    ranked.sort(
        key=lambda item: (
            item["final_score"],
            item["normalized_sparse"],
            item["normalized_vector"],
            -item["record_rank"],
        ),
        reverse=True,
    )
    query_record = {
        "error_key": error_item.get("error_key", ""),
        "error_text": error_item.get("error_text", ""),
        "error_type": error_item.get("error_type", ""),
        "symbol": error_item.get("symbol", ""),
        "repair_focus": list(error_item.get("repair_focus", [])),
        "repair_query_text": query_text,
        "sparse_terms": sparse_terms,
    }
    return query_record, ranked


def score_doc(text: str, global_terms: set[str], ir_tokens: set[str]) -> float:
    tokens = set(tokenize_keywords(text))
    if not tokens:
        return 0.0
    score = float(len(tokens & global_terms))
    if ir_tokens:
        score += 0.5 * len(tokens & ir_tokens)
    return score


def build_global_repair_terms(errors: list[dict[str, Any]], ir_payload: dict[str, Any] | None, parsed_errors: dict[str, Any]) -> set[str]:
    terms: list[str] = []
    terms.extend(build_ir_anchor_terms(ir_payload))
    terms.extend(str(item).strip() for item in extract_global_query_terms(parsed_errors) if str(item).strip())
    for error_item in errors:
        symbol = str(error_item.get("symbol", "")).strip()
        if symbol:
            terms.append(symbol)
        terms.extend(str(item).strip() for item in error_item.get("query_terms", []) if str(item).strip())
        terms.extend(str(item).strip() for item in error_item.get("repair_focus", []) if str(item).strip())
        terms.extend(str(item).strip() for item in error_item.get("evidence_keywords", []) if str(item).strip())
    return set(tokenize_keywords("\n".join(terms)))


def select_fallback_text_items(items: list[str], global_terms: set[str], ir_tokens: set[str], *, limit: int) -> list[str]:
    unique_items = dedupe_preserve(items)
    if limit <= 0 or not unique_items:
        return []
    ranked = sorted(
        unique_items,
        key=lambda text: (score_doc(text, global_terms, ir_tokens), len(text)),
        reverse=True,
    )
    chosen = [text for text in ranked if score_doc(text, global_terms, ir_tokens) > 0][:limit]
    if len(chosen) < min(limit, len(unique_items)):
        for text in ranked:
            if text in chosen:
                continue
            chosen.append(text)
            if len(chosen) >= min(limit, len(unique_items)):
                break
    return chosen[:limit]


def build_doc_api_fallback_package(
    *,
    context_package: dict[str, Any],
    errors: list[dict[str, Any]],
    parsed_errors: dict[str, Any],
    ir_payload: dict[str, Any] | None,
    max_apis: int,
    max_docs: int,
) -> dict[str, Any]:
    ir_tokens = build_ir_tokens(ir_payload)
    global_terms = build_global_repair_terms(errors, ir_payload, parsed_errors)
    records = list(context_package.get("attempt0_context", {}).get("records", []))

    all_apis: list[str] = []
    all_docs: list[str] = []
    record_summaries: list[tuple[float, dict[str, Any]]] = []
    for record in records:
        record_apis = [str(item).strip() for item in record.get("apis", []) if str(item).strip()]
        record_docs = [str(item).strip() for item in record.get("docs", []) if str(item).strip()]
        all_apis.extend(record_apis)
        all_docs.extend(record_docs)
        record_text = "\n".join(
            part for part in [
                str(record.get("task_intent", "")).strip(),
                " ".join(record_apis),
                " ".join(record_docs),
                " ".join(str(item).strip() for item in record.get("covered_facets", []) if str(item).strip()),
            ] if part
        )
        record_summaries.append(
            (
                score_doc(record_text, global_terms, ir_tokens),
                {
                    "id": str(record.get("id", "")).strip(),
                    "rank": int(record.get("rank", 9999) or 9999),
                    "source_type": str(record.get("source_type", "")).strip(),
                    "retrieval_tier": str(record.get("retrieval_tier", "")).strip(),
                    "task_intent": str(record.get("task_intent", "")).strip(),
                    "covered_facets": [str(item).strip() for item in record.get("covered_facets", []) if str(item).strip()],
                },
            )
        )

    selected_apis = select_fallback_text_items(all_apis, global_terms, ir_tokens, limit=max_apis)
    selected_docs = select_fallback_text_items(all_docs, global_terms, ir_tokens, limit=max_docs)
    ranked_records = [item for _, item in sorted(record_summaries, key=lambda pair: (pair[0], -pair[1]["rank"]), reverse=True)]
    fallback_records = ranked_records[: min(3, len(ranked_records))]

    return {
        "evidence_mode": "doc_api_fallback",
        "selected_units": [],
        "api_evidence": {},
        "exact_match_lines": {},
        "code_units": {},
        "fallback_apis": selected_apis,
        "fallback_docs": selected_docs,
        "fallback_records": fallback_records,
        "fallback_reason": "No code-bearing records were available in the Attempt-0 context, so repair is using docs, APIs, compiler diagnostics, and the previous failed code.",
        "prior_knowledge_allowed": not bool(selected_apis or selected_docs or fallback_records),
    }


def build_repair_package(
    *,
    context_package: dict[str, Any],
    parsed_errors: dict[str, Any],
    ir_payload: dict[str, Any] | None,
    model: Any,
    max_units: int,
    max_apis: int,
    max_docs: int,
    per_error_top_k: int,
) -> dict[str, Any]:
    candidates = extract_unit_candidates(context_package)
    ir_tokens = build_ir_tokens(ir_payload)
    errors = extract_effective_errors(parsed_errors)
    if not errors:
        errors = [synthesize_fallback_error(parsed_errors)]
    errors.sort(key=lambda item: int(item.get("priority", 9999)) if str(item.get("priority", "")).strip().isdigit() else 9999)
    if not candidates:
        query_records = [
            {
                "error_key": error_item.get("error_key", ""),
                "error_text": error_item.get("error_text", ""),
                "error_type": error_item.get("error_type", ""),
                "symbol": error_item.get("symbol", ""),
                "repair_focus": list(error_item.get("repair_focus", [])),
                "repair_query_text": build_query_text(ir_payload, error_item),
                "sparse_terms": build_sparse_terms(ir_payload, error_item),
            }
            for error_item in errors
        ]
        return {
            "repair_queries": query_records,
            "stage2_repair_package": build_doc_api_fallback_package(
                context_package=context_package,
                errors=errors,
                parsed_errors=parsed_errors,
                ir_payload=ir_payload,
                max_apis=max_apis,
                max_docs=max_docs,
            ),
        }

    merged_units: dict[str, dict[str, Any]] = {}
    query_records: list[dict[str, Any]] = []
    error_query_map: dict[str, dict[str, Any]] = {}

    for error_item in errors:
        query_record, ranked_units = rank_units_for_error(
            candidates=candidates,
            ir_payload=ir_payload,
            error_item=error_item,
            model=model,
            ir_tokens=ir_tokens,
        )
        query_records.append(query_record)
        error_query_map[str(query_record["error_key"])] = query_record
        top_units = ranked_units[:per_error_top_k]

        for ranked in top_units:
            unit_entry = merged_units.setdefault(
                ranked["unit_id"],
                {
                    "unit_id": ranked["unit_id"],
                    "record_id": ranked["record_id"],
                    "record_rank": ranked["record_rank"],
                    "unit_name": ranked["unit_name"],
                    "matched_error_keys": [],
                    "best_final_score": 0.0,
                    "sum_final_score": 0.0,
                },
            )
            unit_entry["matched_error_keys"].append(query_record["error_key"])
            unit_entry["sum_final_score"] += ranked["final_score"]
            unit_entry["best_final_score"] = max(unit_entry["best_final_score"], ranked["final_score"])

    candidate_map = {item["unit_id"]: item for item in candidates}
    merged_list = list(merged_units.values())
    merged_list.sort(
        key=lambda item: (
            len(set(item["matched_error_keys"])),
            item["sum_final_score"],
            item["best_final_score"],
            -item["record_rank"],
        ),
        reverse=True,
    )
    selected_units = merged_list[:max_units]

    selected_unit_ids = [item["unit_id"] for item in selected_units]
    selected_code_units: dict[str, str] = {}
    selected_exact_match_lines: dict[str, list[str]] = {}
    selected_api_evidence: dict[str, list[str]] = {}
    for unit_meta in selected_units:
        unit_id = unit_meta["unit_id"]
        candidate = candidate_map[unit_id]
        anchor_terms: list[str] = []
        for error_key in unit_meta["matched_error_keys"]:
            query_record = error_query_map.get(str(error_key), {})
            anchor_terms.extend(query_record.get("sparse_terms", []))
            symbol = str(query_record.get("symbol", "")).strip()
            if symbol:
                anchor_terms.append(symbol)
        deduped_anchor_terms = dedupe_preserve(anchor_terms)
        selected_code_units[unit_id] = build_code_excerpt(candidate["code"], deduped_anchor_terms)
        exact_lines = extract_exact_match_lines(candidate["code"], deduped_anchor_terms)
        if exact_lines:
            selected_exact_match_lines[unit_id] = exact_lines
        api_evidence = select_api_evidence(candidate["apis"], deduped_anchor_terms)
        if api_evidence:
            selected_api_evidence[unit_id] = api_evidence

    global_terms = set(
        build_ir_anchor_terms(ir_payload)
        + [str(item).strip().lower() for item in extract_global_query_terms(parsed_errors) if str(item).strip()]
    )

    _ = (global_terms, ir_tokens, max_apis, max_docs)

    return {
        "repair_queries": query_records,
        "stage2_repair_package": {
            "selected_units": selected_unit_ids,
            "api_evidence": selected_api_evidence,
            "exact_match_lines": selected_exact_match_lines,
            "code_units": selected_code_units,
        },
    }


def main() -> None:
    args = parse_args()
    context_path = Path(args.context_input).expanduser().resolve()
    parsed_errors_path = Path(args.parsed_errors_input).expanduser().resolve()
    context_package = load_context_package(context_path)
    parsed_errors = load_parsed_errors(parsed_errors_path)
    ir_payload = None
    ir_input_value = args.ir_input.strip()
    if ir_input_value:
        ir_payload = load_ir(Path(ir_input_value).expanduser().resolve())
    if ir_payload is not None:
        context_package["ir"] = ir_payload

    model = load_embedding_model(args.vector_model)
    attempt1_context = build_repair_package(
        context_package=context_package,
        parsed_errors=parsed_errors,
        ir_payload=ir_payload,
        model=model,
        max_units=args.max_units,
        max_apis=args.max_apis,
        max_docs=args.max_docs,
        per_error_top_k=args.per_error_top_k,
    )

    output_payload = {
        "prompt": context_package["prompt"],
        "parsed_error_json": select_parsed_error_payload(parsed_errors),
        "attempt1_context": attempt1_context,
    }
    if ir_payload is not None:
        output_payload["ir"] = ir_payload

    save_code(json.dumps(output_payload, indent=2, ensure_ascii=False) + "\n", args.output)
    print(f"Saved Attempt-1 repair context to {Path(args.output).expanduser().resolve()}")


if __name__ == "__main__":
    main()
