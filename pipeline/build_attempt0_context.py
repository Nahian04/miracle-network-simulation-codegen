from __future__ import annotations

import argparse
from collections import Counter
import json
import re
from pathlib import Path
from typing import Any

from run_stage1_retrieval import (
    DEFAULT_VECTOR_MODEL,
    QUERY_MODES,
    default_ejc_path,
    default_index_dir,
    encode_normalized_texts,
    fuse_results,
    get_index_paths,
    load_ejc_row_map,
    load_embedding_model,
    load_vector_matrix_and_metadata,
    normalize_query_mode,
    run_sparse_retrieval,
    run_vector_retrieval_cached,
)
from frameworks import FRAMEWORK_NAMES
from src.ejc_core import validate_ir
from src import settings

MAX_EVIDENCE_DEPENDENCIES = 10
MAX_EVIDENCE_SYMBOLS = 16
MAX_EVIDENCE_SNIPPETS = 6
MAX_SNIPPET_CHARS = 1200
SYMBOL_PATTERN = re.compile(r"\b(?:[A-Za-z_][A-Za-z0-9_]*::)?[A-Z][A-Za-z0-9_]*\b")
MAX_SUPPORTING_OFFICIAL_DOCS = 4
MAX_SUPPORTING_COMMUNITY_DOCS = 1
FALLBACK_RETRIEVAL_TIERS = {"community"}


INET_QUERY_HINTS = {
    ("udp",): [
        "UdpBasicApp",
        "UdpEchoApp",
        "UdpSinkApp",
        "UdpSourceApp",
        "udpapp",
        "udpclientserver",
    ],
    ("tcp",): [
        "TcpBasicClientApp",
        "TcpGenericServerApp",
        "TcpSessionApp",
        "TcpSinkApp",
        "tcp_ppp",
    ],
    ("echo",): ["UdpEchoApp", "udpapp"],
    ("point-to-point",): ["ppp", "pppg", "DatarateChannel", "StandardHost"],
    ("point", "point"): ["ppp", "pppg", "DatarateChannel", "StandardHost"],
    ("p2p",): ["ppp", "pppg", "DatarateChannel", "StandardHost"],
    ("chain",): ["ppp", "pppg", "DatarateChannel", "StandardHost", "Ipv4NetworkConfigurator"],
    ("ring",): ["ppp", "pppg", "DatarateChannel", "StandardHost", "Ipv4NetworkConfigurator"],
    ("tree",): ["ppp", "pppg", "DatarateChannel", "StandardHost", "Ipv4NetworkConfigurator"],
    ("csma",): ["EthernetSwitch", "ethernet", "ethg", "EthernetHost"],
    ("lan",): ["EthernetSwitch", "ethernet", "ethg", "EthernetHost"],
    ("ethernet",): ["EthernetSwitch", "ethernet", "ethg", "EthernetHost"],
    ("rip",): ["Rip", "rip_infinitycount", "RoutingTable", "Ipv4NetworkConfigurator"],
    ("distance", "vector"): ["Rip", "rip_infinitycount", "RoutingTable", "Ipv4NetworkConfigurator"],
    ("router",): ["Router", "RoutingTable", "Ipv4NetworkConfigurator"],
    ("routing",): ["RoutingTable", "Ipv4NetworkConfigurator"],
    ("ipv4",): ["Ipv4NetworkConfigurator", "ipv4", "interfaceTable"],
    ("ip", "address"): ["Ipv4NetworkConfigurator", "ipv4", "interfaceTable"],
}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build the Attempt-0 retrieval context package from the raw prompt, task IR, and Stage-1 EJC retrieval."
    )
    parser.add_argument("--prompt", required=True, help="Raw user prompt.")
    parser.add_argument(
        "--ir-input",
        default="",
        help="Optional common_ir.json path. When present, the task IR drives structured retrieval signals.",
    )
    parser.add_argument(
        "--source-type",
        required=True,
        choices=["example", "doc", "full"],
        help="EJC collection type to retrieve from.",
    )
    parser.add_argument(
        "--framework",
        default="ns3",
        choices=FRAMEWORK_NAMES,
        help="Framework namespace used to resolve default retrieval assets.",
    )
    parser.add_argument(
        "--index-dir",
        default=None,
        help="Optional Stage-1 index directory. Defaults to the framework-specific index asset directory.",
    )
    parser.add_argument(
        "--ejc-input",
        default=None,
        help="Optional EJC JSONL input path. Defaults to the framework-specific EJC asset path.",
    )
    parser.add_argument(
        "--query-mode",
        required=True,
        help="What text to use for Stage-1 retrieval inside the packager. Canonical values: raw_prompt, ir_only, raw_plus_ir.",
    )
    parser.add_argument(
        "--retrieval-mode",
        required=True,
        choices=("hybrid", "sparse", "dense"),
        help="Retrieval algorithm used to build the context package.",
    )
    parser.add_argument("--top-k", type=int, default=10, help="How many fused Stage-1 records to package.")
    parser.add_argument(
        "--context-top-k",
        type=int,
        default=3,
        help="How many top-ranked records to include in the compact Attempt-0 context.",
    )
    parser.add_argument(
        "--sparse-k",
        type=int,
        default=settings.SPARSE_POOL,
        help="How many sparse candidates to retrieve before fusion.",
    )
    parser.add_argument(
        "--vector-k",
        type=int,
        default=settings.DENSE_POOL,
        help="How many vector candidates to retrieve before fusion.",
    )
    parser.add_argument(
        "--vector-model",
        default=DEFAULT_VECTOR_MODEL,
        help="SentenceTransformer model name used for Stage-1 vector retrieval.",
    )
    parser.add_argument(
        "--max-apis-per-record",
        type=int,
        default=8,
        help="Maximum number of APIs to keep from each packaged record.",
    )
    parser.add_argument(
        "--max-docs-per-record",
        type=int,
        default=4,
        help="Maximum number of docs to keep from each packaged record.",
    )
    parser.add_argument(
        "--max-code-units-per-record",
        type=int,
        default=4,
        help="Maximum number of code units to keep from each packaged record.",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Optional JSON output path. If omitted, the package is printed.",
    )
    args = parser.parse_args()
    args.query_mode = normalize_query_mode(args.query_mode)
    return args


def dedupe_preserve_order(values: list[str]) -> list[str]:
    deduped: list[str] = []
    seen: set[str] = set()
    for value in values:
        cleaned = str(value).strip()
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        deduped.append(cleaned)
    return deduped


def tokenize_selection_text(text: str) -> list[str]:
    rough_parts = re.split(r"[^A-Za-z0-9]+", text)
    tokens: list[str] = []
    for part in rough_parts:
        if not part:
            continue
        camel_split = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", part)
        for token in camel_split.split():
            lowered = token.strip().lower()
            if len(lowered) <= 1:
                continue
            tokens.append(lowered)
            if lowered.endswith("s") and len(lowered) > 4:
                tokens.append(lowered[:-1])
    return tokens


def score_text_item(text: str, query_tokens: set[str]) -> tuple[int, float]:
    tokens = set(tokenize_selection_text(text))
    if not tokens:
        return (0, 0.0)
    overlap = len(tokens & query_tokens)
    density = overlap / len(tokens)
    return (overlap, density)


def select_ranked_text_items(items: list[str], query_tokens: set[str], limit: int) -> list[str]:
    if limit <= 0:
        return []
    ranked = sorted(
        enumerate(items),
        key=lambda pair: (score_text_item(pair[1], query_tokens)[0], score_text_item(pair[1], query_tokens)[1]),
        reverse=True,
    )
    chosen: list[str] = []
    for index, _ in ranked[:limit]:
        value = str(items[index]).strip()
        if value:
            chosen.append(value)
    return chosen


def select_ranked_dependency_evidence(items: list[str], query_tokens: set[str], limit: int) -> list[str]:
    unique_items = dedupe_preserve_order(items)
    ranked = sorted(
        unique_items,
        key=lambda value: (
            score_text_item(value, query_tokens)[0],
            score_text_item(value, query_tokens)[1],
            -len(value),
        ),
        reverse=True,
    )
    chosen = [value for value in ranked if score_text_item(value, query_tokens)[0] > 0][:limit]
    target_min = min(3, limit)
    if len(chosen) < target_min:
        for value in ranked:
            if value in chosen:
                continue
            chosen.append(value)
            if len(chosen) >= target_min:
                break
    return chosen[:limit]


def select_ranked_symbol_candidates(items: list[str], query_tokens: set[str], limit: int) -> list[str]:
    counts = Counter(str(item).strip() for item in items if str(item).strip())
    unique_items = dedupe_preserve_order(list(counts))
    ranked: list[tuple[tuple[int, int, float, int, int], str]] = []
    for value in unique_items:
        overlap, density = score_text_item(value, query_tokens)
        token_count = len(set(tokenize_selection_text(value)))
        if overlap <= 0:
            continue
        ranked.append(((overlap, min(counts[value], 3), density, token_count, len(value)), value))
    ranked.sort(key=lambda item: item[0], reverse=True)
    return [value for _, value in ranked[:limit]]


def select_ranked_code_units(
    code_units: dict[str, str],
    query_tokens: set[str],
    limit: int,
) -> dict[str, str]:
    if limit <= 0:
        return {}
    ranked = sorted(
        code_units.items(),
        key=lambda pair: (
            score_text_item(f"{pair[0]} {pair[1]}", query_tokens)[0],
            score_text_item(f"{pair[0]} {pair[1]}", query_tokens)[1],
            0 if pair[0] == "file_preamble" else 1,
        ),
        reverse=True,
    )
    chosen: dict[str, str] = {}
    for unit_name, code_text in ranked:
        if unit_name == "file_preamble" and len(code_units) > 1:
            continue
        chosen[unit_name] = code_text
        if len(chosen) >= limit:
            break
    return chosen


def build_namespaced_code_units(record_id: str, code_units: dict[str, Any]) -> dict[str, str]:
    namespaced: dict[str, str] = {}
    for unit_name, code_text in code_units.items():
        cleaned_name = str(unit_name).strip()
        cleaned_code = str(code_text).strip()
        if not cleaned_name or not cleaned_code:
            continue
        namespaced[f"{record_id}::{cleaned_name}"] = cleaned_code
    return namespaced


def load_ir_payload(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    return validate_ir(payload)


def build_ir_structured_text(ir_payload: dict[str, Any] | None) -> str:
    if not ir_payload:
        return ""
    parts: list[str] = []
    task_goal = str(ir_payload.get("task_goal", "")).strip()
    if task_goal:
        parts.append(task_goal)

    scenario_profile = dict(ir_payload.get("scenario_profile", {}))
    entity_count = int(scenario_profile.get("entity_count", 0) or 0)
    for field_name in ("framework", "topology", "routing_protocol", "application", "duration", "output"):
        value = str(scenario_profile.get(field_name, "")).strip()
        if value:
            parts.append(value)
    if entity_count > 0:
        parts.append(f"{entity_count} entities")

    for step in ir_payload.get("ordered_steps", []):
        if not isinstance(step, dict):
            continue
        step_text = " ".join(
            value
            for value in (
                str(step.get("subsystem", "")).strip(),
                str(step.get("action", "")).strip(),
            )
            if value
        ).strip()
        if step_text:
            parts.append(step_text)

    parts.extend(
        str(item).strip()
        for item in ir_payload.get("must_include", [])
        if str(item).strip()
    )
    return "\n".join(dedupe_preserve_order(parts))


def build_stage1_query_text(
    prompt: str,
    query_mode: str,
    ir_payload: dict[str, Any] | None,
) -> str:
    if query_mode == "raw_prompt":
        return prompt
    structured_text = build_ir_structured_text(ir_payload)
    if not structured_text:
        return prompt
    if query_mode == "ir_only":
        return structured_text
    if query_mode == "raw_plus_ir":
        return f"{prompt}\n{structured_text}"
    raise ValueError(f"Unsupported query_mode: {query_mode}")


def build_sparse_stage1_query_text(
    prompt: str,
    query_mode: str,
    ir_payload: dict[str, Any] | None,
) -> str:
    if query_mode == "raw_prompt" or not ir_payload:
        return prompt

    compact_parts: list[str] = []
    task_goal = str(ir_payload.get("task_goal", "")).strip()
    if task_goal:
        compact_parts.append(task_goal)

    scenario_profile = dict(ir_payload.get("scenario_profile", {}))
    for field_name in ("framework", "topology", "routing_protocol", "application", "output"):
        value = str(scenario_profile.get(field_name, "")).strip()
        if value:
            compact_parts.append(value)

    compact_parts.extend(
        str(item).strip()
        for item in ir_payload.get("must_include", [])
        if str(item).strip()
    )

    compact_text = "\n".join(dedupe_preserve_order(compact_parts)).strip()
    if not compact_text:
        return prompt
    if query_mode in {"ir_only", "raw_plus_ir"}:
        return compact_text
    raise ValueError(f"Unsupported query_mode: {query_mode}")


def build_framework_query_hints(framework: str, source_text: str) -> str:
    if framework.strip().lower() != "inet":
        return ""

    lowered = source_text.lower()
    hints: list[str] = []
    for triggers, expansions in INET_QUERY_HINTS.items():
        if all(trigger in lowered for trigger in triggers):
            hints.extend(expansions)
    if not hints:
        return ""
    return "INET retrieval hints:\n" + "\n".join(dedupe_preserve_order(hints))


def append_framework_query_hints(framework: str, query_text: str, source_text: str) -> str:
    hints = build_framework_query_hints(framework, source_text)
    if not hints:
        return query_text
    return f"{query_text}\n{hints}"


def framework_rerank_text(ejc_row: dict[str, Any]) -> str:
    parts: list[str] = [
        str(ejc_row.get("id", "")),
        str(ejc_row.get("task_intent", "")),
        str(ejc_row.get("source_name", "")),
    ]
    for key in ("concepts", "apis", "docs"):
        parts.extend(str(item) for item in ejc_row.get(key, []) if str(item).strip())
    parts.extend(str(name) for name in dict(ejc_row.get("code_units", {})).keys())
    metadata = ejc_row.get("metadata", {})
    if isinstance(metadata, dict):
        parts.extend(str(value) for value in metadata.values() if isinstance(value, str))
    return "\n".join(parts)


def rerank_framework_results(
    framework: str,
    fused_results: list[dict[str, Any]],
    ejc_row_map: dict[str, dict[str, Any]],
    selection_text: str,
) -> list[dict[str, Any]]:
    if framework.strip().lower() != "inet":
        return fused_results

    hints = build_framework_query_hints(framework, selection_text)
    hint_terms = [
        line.strip()
        for line in hints.splitlines()
        if line.strip() and not line.startswith("INET retrieval hints")
    ]
    hint_tokens = set(tokenize_selection_text("\n".join(hint_terms)))
    if not hint_tokens:
        return fused_results

    reranked: list[dict[str, Any]] = []
    for row in fused_results:
        ejc_row = ejc_row_map.get(row["id"])
        if not ejc_row:
            reranked.append(row)
            continue
        record_text = framework_rerank_text(ejc_row)
        record_text_lower = record_text.lower()
        record_tokens = set(tokenize_selection_text(record_text))
        token_overlap = len(record_tokens & hint_tokens)
        phrase_hits = sum(1 for term in hint_terms if term.lower() in record_text_lower)
        source_bonus = 0.03 if str(ejc_row.get("source_type", "")).startswith("inet_example") else 0.0
        boost = min(0.30, phrase_hits * 0.04 + token_overlap * 0.01 + source_bonus)
        row_copy = dict(row)
        row_copy["final_score"] = float(row_copy["final_score"]) + boost
        if boost > 0:
            row_copy["framework_boost"] = boost
        reranked.append(row_copy)
    return sorted(reranked, key=lambda row: row["final_score"], reverse=True)


def build_selection_text(prompt: str, ir_payload: dict[str, Any] | None) -> str:
    structured_text = build_ir_structured_text(ir_payload)
    if structured_text:
        return f"{prompt}\n{structured_text}"
    return prompt


def sanitize_facet_name(value: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "_", value.strip().lower())
    return cleaned.strip("_") or "step"


def build_required_facets(prompt: str, ir_payload: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not ir_payload:
        return [{"name": "task_core", "signals": [prompt]}]

    facets: list[dict[str, Any]] = []
    task_goal = str(ir_payload.get("task_goal", "")).strip()
    if task_goal:
        facets.append({"name": "task_goal", "signals": [task_goal]})

    scenario_profile = dict(ir_payload.get("scenario_profile", {}))
    profile_signals: list[str] = []
    for field_name in ("framework", "topology", "routing_protocol", "application", "duration", "output"):
        value = str(scenario_profile.get(field_name, "")).strip()
        if value:
            profile_signals.append(value)
    entity_count = int(scenario_profile.get("entity_count", 0) or 0)
    if entity_count > 0:
        profile_signals.append(f"{entity_count} entities")
    profile_signals = dedupe_preserve_order(profile_signals)
    if profile_signals:
        facets.append({"name": "scenario_profile", "signals": profile_signals})

    for step in ir_payload.get("ordered_steps", []):
        if not isinstance(step, dict):
            continue
        subsystem = str(step.get("subsystem", "")).strip()
        action = str(step.get("action", "")).strip()
        signals = dedupe_preserve_order([subsystem, action])
        if not signals:
            continue
        step_id = int(step.get("step_id", 0) or 0)
        facet_name = f"step_{step_id}_{sanitize_facet_name(subsystem or action)}" if step_id > 0 else f"step_{sanitize_facet_name(subsystem or action)}"
        facets.append({"name": facet_name, "signals": signals})

    must_include = dedupe_preserve_order(
        [str(item).strip() for item in ir_payload.get("must_include", []) if str(item).strip()]
    )
    if must_include:
        facets.append({"name": "must_include", "signals": must_include})

    if not facets:
        facets.append({"name": "task_core", "signals": [prompt]})
    return facets


def extract_dependency_lines(code_text: str) -> list[str]:
    dependency_lines: list[str] = []
    for line in str(code_text).splitlines():
        stripped = line.strip()
        if (
            stripped.startswith("#include ")
            or stripped.startswith("import ")
            or stripped.startswith("from ")
            or " require(" in stripped
            or stripped.startswith("require(")
        ):
            dependency_lines.append(stripped)
    return dependency_lines


def extract_dependency_evidence(code_units: dict[str, str]) -> list[str]:
    dependency_lines: list[str] = []
    file_preamble = str(code_units.get("file_preamble", "")).strip()
    if file_preamble:
        dependency_lines.extend(extract_dependency_lines(file_preamble))
    if not dependency_lines:
        for unit_name, code_text in code_units.items():
            if unit_name == "file_preamble":
                continue
            dependency_lines.extend(extract_dependency_lines(code_text))
    return dedupe_preserve_order(dependency_lines)


def extract_symbol_candidates(
    code_units: dict[str, str],
    apis: list[str],
) -> list[str]:
    candidates: list[str] = []
    candidates.extend(str(item).strip() for item in apis if str(item).strip())
    for code_text in code_units.values():
        candidates.extend(SYMBOL_PATTERN.findall(str(code_text)))
    return [candidate for candidate in candidates if candidate]


def build_record_profile(ejc_row: dict[str, Any]) -> dict[str, Any]:
    raw_code_units = dict(ejc_row.get("code_units", {}))
    dependency_evidence = extract_dependency_evidence(raw_code_units)
    symbol_candidates = extract_symbol_candidates(
        raw_code_units,
        [str(item).strip() for item in ejc_row.get("apis", []) if str(item).strip()],
    )
    code_unit_names = " ".join(str(name).strip() for name in raw_code_units if str(name).strip())
    docs_preview = " ".join(str(item).strip() for item in list(ejc_row.get("docs", []))[:6] if str(item).strip())
    task_text = "\n".join([str(ejc_row.get("task_intent", "")), docs_preview]).strip()
    evidence_text = "\n".join(
        [
            " ".join(str(item).strip() for item in ejc_row.get("concepts", []) if str(item).strip()),
            " ".join(str(item).strip() for item in ejc_row.get("apis", []) if str(item).strip()),
            code_unit_names,
            " ".join(dependency_evidence),
            " ".join(symbol_candidates[:32]),
        ]
    ).strip()
    full_text = "\n".join([task_text, evidence_text]).strip()
    evidence_tokens = set(tokenize_selection_text(evidence_text))
    return {
        "dependency_evidence": dependency_evidence,
        "symbol_candidates": symbol_candidates,
        "evidence_text": evidence_text,
        "evidence_tokens": evidence_tokens,
        "full_text": full_text,
    }


def infer_record_tier(ejc_row: dict[str, Any]) -> str:
    explicit = str(ejc_row.get("retrieval_tier", "")).strip().lower()
    if explicit in {"local", "official", "community"}:
        return explicit
    source_type = str(ejc_row.get("source_type", "")).strip()
    if source_type in {"ns3_example", "ns3_source", "ns3_api", "example"}:
        return "local"
    if source_type in {"ns3_official", "doc"}:
        return "official"
    if source_type == "stackoverflow":
        return "community"
    return "other"


def is_fallback_tier(retrieval_tier: str) -> bool:
    return retrieval_tier in FALLBACK_RETRIEVAL_TIERS


def retrieval_tier_priority(retrieval_tier: str) -> int:
    if retrieval_tier == "local":
        return 3
    if retrieval_tier == "official":
        return 2
    if retrieval_tier == "other":
        return 1
    if retrieval_tier == "community":
        return 0
    return 1


def select_shortlisted_rows(
    fused_results: list[dict[str, Any]],
    ejc_row_map: dict[str, dict[str, Any]],
    top_k: int,
) -> list[dict[str, Any]]:
    preferred: list[dict[str, Any]] = []
    fallback: list[dict[str, Any]] = []
    for row in fused_results:
        if row["id"] not in ejc_row_map:
            continue
        row_copy = dict(row)
        retrieval_tier = infer_record_tier(ejc_row_map[row["id"]])
        row_copy["retrieval_tier"] = retrieval_tier
        if is_fallback_tier(retrieval_tier):
            fallback.append(row_copy)
        else:
            preferred.append(row_copy)
    selected = preferred[:top_k]
    if len(selected) < top_k:
        selected.extend(fallback[: top_k - len(selected)])
    return selected


def score_record_for_facet(record_profile: dict[str, Any], facet_signals: list[str]) -> dict[str, Any]:
    signal_text = "\n".join(facet_signals)
    signal_tokens = set(tokenize_selection_text(signal_text))
    if not signal_tokens:
        return {"score": 0.0, "strong": False}

    signal_item_token_sets = [set(tokenize_selection_text(item)) for item in facet_signals if str(item).strip()]
    evidence_tokens = set(record_profile.get("evidence_tokens", set()))
    full_text = str(record_profile.get("full_text", "")).lower()

    token_overlap = len(evidence_tokens & signal_tokens)
    phrase_hits = sum(1 for item in facet_signals if item.lower() in full_text)
    full_signal_hits = sum(1 for tokens in signal_item_token_sets if tokens and tokens <= evidence_tokens)
    score = float(token_overlap + phrase_hits * 2 + full_signal_hits * 2)
    strong = phrase_hits > 0 or full_signal_hits > 0 or token_overlap >= max(2, len(signal_tokens) // 2)
    return {"score": score, "strong": strong}


def choose_packaged_records(
    shortlisted_rows: list[dict[str, Any]],
    ejc_row_map: dict[str, dict[str, Any]],
    required_facets: list[dict[str, Any]],
    context_top_k: int,
) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    for retrieval_row in shortlisted_rows:
        record_id = retrieval_row["id"]
        ejc_row = ejc_row_map[record_id]
        record_profile = build_record_profile(ejc_row)
        retrieval_tier = infer_record_tier(ejc_row)
        has_code_units = bool(dict(ejc_row.get("code_units", {})))
        facet_stats = {
            facet["name"]: score_record_for_facet(record_profile, facet["signals"])
            for facet in required_facets
        }
        candidates.append(
            {
                "id": record_id,
                "retrieval_row": retrieval_row,
                "record_profile": record_profile,
                "facet_stats": facet_stats,
                "covered_facets": [name for name, stats in facet_stats.items() if stats["strong"]],
                "base_score": float(retrieval_row["final_score"]),
                "retrieval_tier": retrieval_tier,
                "has_code_units": has_code_units,
            }
        )

    preferred_candidates = [
        candidate for candidate in candidates if not is_fallback_tier(candidate["retrieval_tier"])
    ]
    fallback_candidates = [
        candidate for candidate in candidates if is_fallback_tier(candidate["retrieval_tier"])
    ]

    def candidate_sort_key(candidate: dict[str, Any], covered_facets: set[str]) -> tuple[int, float, int, int, float]:
        uncovered_stats = {
            name: stats
            for name, stats in candidate["facet_stats"].items()
            if name not in covered_facets
        }
        new_strong = sum(1 for stats in uncovered_stats.values() if stats["strong"])
        uncovered_score = sum(float(stats["score"]) for stats in uncovered_stats.values())
        total_strong = sum(1 for stats in candidate["facet_stats"].values() if stats["strong"])
        has_code_units = 1 if candidate["has_code_units"] else 0
        return (
            new_strong,
            uncovered_score,
            total_strong,
            has_code_units + retrieval_tier_priority(candidate["retrieval_tier"]),
            candidate["base_score"],
        )

    selected: list[dict[str, Any]] = []
    selected_ids: set[str] = set()
    covered_facets: set[str] = set()

    def consume(pool: list[dict[str, Any]]) -> None:
        nonlocal covered_facets
        if not selected:
            remaining = [candidate for candidate in pool if candidate["id"] not in selected_ids]
            if remaining:
                first = max(
                    remaining,
                    key=lambda candidate: (
                        candidate["base_score"],
                        retrieval_tier_priority(candidate["retrieval_tier"]),
                        sum(1 for stats in candidate["facet_stats"].values() if stats["strong"]),
                    ),
                )
                selected.append(first)
                selected_ids.add(first["id"])
                covered_facets.update(first["covered_facets"])
        while len(selected) < context_top_k:
            remaining = [candidate for candidate in pool if candidate["id"] not in selected_ids]
            if not remaining:
                return
            best = max(remaining, key=lambda candidate: candidate_sort_key(candidate, covered_facets))
            selected.append(best)
            selected_ids.add(best["id"])
            covered_facets.update(best["covered_facets"])

    consume(preferred_candidates)
    if len(selected) < context_top_k:
        consume(fallback_candidates)
    return selected


def collect_supporting_docs(
    shortlisted_rows: list[dict[str, Any]],
    ejc_row_map: dict[str, dict[str, Any]],
    selection_tokens: set[str],
) -> list[str]:
    official_docs: list[str] = []
    community_docs: list[str] = []
    for retrieval_row in shortlisted_rows:
        record_id = retrieval_row["id"]
        ejc_row = ejc_row_map[record_id]
        retrieval_tier = infer_record_tier(ejc_row)
        raw_docs = [str(item).strip() for item in ejc_row.get("docs", []) if str(item).strip()]
        if not raw_docs:
            continue
        chosen = select_ranked_text_items(raw_docs, selection_tokens, 1)
        if not chosen:
            continue
        if retrieval_tier == "official":
            official_docs.extend(chosen)
        elif retrieval_tier == "community":
            community_docs.extend(chosen)
    unique_official_docs = dedupe_preserve_order(official_docs)[:MAX_SUPPORTING_OFFICIAL_DOCS]
    if unique_official_docs:
        return unique_official_docs
    return dedupe_preserve_order(community_docs)[:MAX_SUPPORTING_COMMUNITY_DOCS]


def truncate_snippet(code_text: str, max_chars: int = MAX_SNIPPET_CHARS) -> str:
    cleaned = str(code_text).strip()
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max_chars - 14].rstrip() + "\n/* truncated */"


def build_focused_snippet(
    code_text: str,
    focus_terms: list[str],
    max_chars: int = MAX_SNIPPET_CHARS,
) -> str:
    cleaned = str(code_text).strip()
    if len(cleaned) <= max_chars:
        return cleaned

    lines = cleaned.splitlines()
    normalized_focus_terms = [term.lower() for term in focus_terms if term.strip()]
    best_index = 0
    best_score = -1
    for index, line in enumerate(lines):
        lowered = line.lower()
        score = sum(1 for term in normalized_focus_terms if term in lowered)
        if score > best_score:
            best_score = score
            best_index = index
    if best_score <= 0:
        return truncate_snippet(cleaned, max_chars=max_chars)

    start = max(0, best_index - 8)
    end = min(len(lines), best_index + 20)
    snippet = "\n".join(lines[start:end]).strip()
    if len(snippet) > max_chars:
        return truncate_snippet(snippet, max_chars=max_chars)
    return snippet


def pick_snippets_for_record(
    record: dict[str, Any],
    required_facets: list[dict[str, Any]],
    query_tokens: set[str],
    per_record_limit: int = 2,
) -> list[dict[str, Any]]:
    ranked_units: list[tuple[tuple[int, int, float, int, int], str, str, list[str], list[str]]] = []
    for unit_name, code_text in dict(record.get("code_units", {})).items():
        if unit_name == "file_preamble":
            continue
        unit_text = f"{unit_name}\n{code_text[:1000]}"
        base_score = score_text_item(unit_text, query_tokens)
        matched_facets: list[str] = []
        matched_signals: list[str] = []
        for facet in required_facets:
            facet_tokens = set(tokenize_selection_text(" ".join(facet["signals"])))
            if not facet_tokens:
                continue
            coverage = score_text_item(unit_text, facet_tokens)[0] / len(facet_tokens)
            if coverage >= 0.5 or any(signal.lower() in unit_text.lower() for signal in facet["signals"]):
                matched_facets.append(facet["name"])
                matched_signals.extend(facet["signals"])
        ranked_units.append(
            (
                (
                    len(matched_facets),
                    base_score[0],
                    int(base_score[1] * 1000),
                    1 if unit_name != "main" else 0,
                    -len(str(code_text)),
                ),
                str(unit_name).strip(),
                str(code_text).strip(),
                matched_facets,
                dedupe_preserve_order(matched_signals),
            )
        )

    ranked_units.sort(key=lambda item: item[0], reverse=True)
    chosen: list[dict[str, Any]] = []
    for score_tuple, unit_name, code_text, matched_facets, matched_signals in ranked_units[:per_record_limit]:
        chosen.append(
            {
                "record_id": record["id"],
                "record_rank": record["rank"],
                "unit_name": unit_name,
                "matched_facets": matched_facets,
                "code": build_focused_snippet(code_text, matched_signals or list(query_tokens)),
                "score": score_tuple,
            }
        )
    return chosen


def build_targeted_evidence_pack(
    context_records: list[dict[str, Any]],
    required_facets: list[dict[str, Any]],
    query_tokens: set[str],
) -> dict[str, Any]:
    facet_query_tokens: set[str] = set()
    for facet in required_facets:
        facet_query_tokens.update(tokenize_selection_text(" ".join(facet.get("signals", []))))
    evidence_query_tokens = facet_query_tokens or query_tokens

    dependency_evidence: list[str] = []
    symbol_candidates: list[str] = []
    snippet_candidates: list[dict[str, Any]] = []
    selected_records: list[dict[str, Any]] = []
    record_count = max(1, len(context_records))
    per_record_dependency_limit = max(2, min(4, MAX_EVIDENCE_DEPENDENCIES // record_count + 1))
    per_record_symbol_limit = max(4, min(8, MAX_EVIDENCE_SYMBOLS // record_count + 2))

    for record in context_records:
        selected_records.append(
            {
                "id": record["id"],
                "rank": record["rank"],
                "covered_facets": list(record.get("covered_facets", [])),
            }
        )
        dependency_evidence.extend(
            select_ranked_dependency_evidence(
                list(record.get("dependency_evidence", [])),
                evidence_query_tokens,
                per_record_dependency_limit,
            )
        )
        symbol_candidates.extend(
            select_ranked_symbol_candidates(
                list(record.get("symbol_candidates", [])),
                evidence_query_tokens,
                per_record_symbol_limit,
            )
        )
        snippet_candidates.extend(pick_snippets_for_record(record, required_facets, evidence_query_tokens))

    ranked_dependencies = dedupe_preserve_order(dependency_evidence)[:MAX_EVIDENCE_DEPENDENCIES]
    ranked_symbols = select_ranked_symbol_candidates(
        symbol_candidates,
        evidence_query_tokens,
        MAX_EVIDENCE_SYMBOLS,
    )
    ranked_snippets = sorted(
        snippet_candidates,
        key=lambda item: (
            item["score"][0],
            item["score"][1],
            item["score"][2],
            item["score"][3],
            -item["record_rank"],
        ),
        reverse=True,
    )
    chosen_snippets: list[dict[str, Any]] = []
    uncovered_facets = {facet["name"] for facet in required_facets}
    remaining_snippets = list(ranked_snippets)
    while remaining_snippets and len(chosen_snippets) < MAX_EVIDENCE_SNIPPETS:
        best_index: int | None = None
        best_tuple: tuple[int, tuple[int, int, float, int, int]] | None = None
        for index, item in enumerate(remaining_snippets):
            new_facet_gain = sum(1 for facet_name in item["matched_facets"] if facet_name in uncovered_facets)
            candidate_tuple = (new_facet_gain, item["score"])
            if best_tuple is None or candidate_tuple > best_tuple:
                best_tuple = candidate_tuple
                best_index = index
        if best_index is None:
            break
        chosen = remaining_snippets.pop(best_index)
        chosen_snippets.append(chosen)
        uncovered_facets -= set(chosen["matched_facets"])

    if len(chosen_snippets) < MAX_EVIDENCE_SNIPPETS:
        chosen_ids = {
            (item["record_id"], item["unit_name"])
            for item in chosen_snippets
        }
        for item in ranked_snippets:
            key = (item["record_id"], item["unit_name"])
            if key in chosen_ids:
                continue
            chosen_snippets.append(item)
            if len(chosen_snippets) >= MAX_EVIDENCE_SNIPPETS:
                break

    return {
        "required_facets": required_facets,
        "selected_records": selected_records,
        "dependency_evidence": ranked_dependencies,
        "symbols": ranked_symbols,
        "snippets": [
            {
                "record_id": item["record_id"],
                "record_rank": item["record_rank"],
                "unit_name": item["unit_name"],
                "matched_facets": item["matched_facets"],
                "code": item["code"],
            }
            for item in chosen_snippets
        ],
    }


def summarize_stage1_record(
    retrieval_row: dict[str, Any],
    ejc_row: dict[str, Any],
    rank: int,
) -> dict[str, Any]:
    return {
        "rank": rank,
        "id": ejc_row["id"],
        "framework": ejc_row["framework"],
        "source_type": ejc_row["source_type"],
        "retrieval_tier": infer_record_tier(ejc_row),
        "task_intent": ejc_row["task_intent"],
        "concepts": list(ejc_row.get("concepts", [])),
        "apis": list(ejc_row.get("apis", [])),
        "docs": list(ejc_row.get("docs", [])),
        "code_unit_names": list(ejc_row.get("code_units", {}).keys()),
        "scores": {
            "final": float(retrieval_row["final_score"]),
            "vector": None if retrieval_row["vector_score"] is None else float(retrieval_row["vector_score"]),
            "sparse": None if retrieval_row["sparse_score"] is None else float(retrieval_row["sparse_score"]),
        },
    }


def build_attempt0_package(args: argparse.Namespace) -> dict[str, Any]:
    resolved = resolve_attempt0_inputs(
        framework=args.framework,
        source_type=args.source_type,
        index_dir=args.index_dir,
        ejc_input=args.ejc_input,
    )
    resources = load_attempt0_resources(
        framework=args.framework,
        source_type=args.source_type,
        retrieval_mode=args.retrieval_mode,
        vector_model=args.vector_model,
        index_dir=resolved["index_dir"],
        ejc_input=resolved["ejc_input"],
    )
    ir_payload = load_optional_ir_payload(args.ir_input.strip())
    return build_attempt0_package_from_resources(
        prompt=args.prompt,
        ir_payload=ir_payload,
        query_mode=args.query_mode,
        retrieval_mode=args.retrieval_mode,
        top_k=args.top_k,
        context_top_k=args.context_top_k,
        sparse_k=args.sparse_k,
        vector_k=args.vector_k,
        max_apis_per_record=args.max_apis_per_record,
        max_docs_per_record=args.max_docs_per_record,
        max_code_units_per_record=args.max_code_units_per_record,
        resources=resources,
    )


def resolve_attempt0_inputs(
    *,
    framework: str,
    source_type: str,
    index_dir: str | Path | None = None,
    ejc_input: str | Path | None = None,
) -> dict[str, Path]:
    resolved_index_dir = (
        Path(index_dir).expanduser().resolve()
        if index_dir
        else default_index_dir(source_type, framework)
    )
    resolved_ejc_input = (
        Path(ejc_input).expanduser().resolve()
        if ejc_input
        else default_ejc_path(source_type, framework)
    )
    sparse_path, meta_path, matrix_path = get_index_paths(resolved_index_dir, source_type, framework)
    return {
        "index_dir": resolved_index_dir,
        "ejc_input": resolved_ejc_input,
        "sparse_path": sparse_path,
        "meta_path": meta_path,
        "matrix_path": matrix_path,
    }


def load_optional_ir_payload(ir_input_value: str) -> dict[str, Any] | None:
    if not ir_input_value:
        return None
    ir_path = Path(ir_input_value).expanduser().resolve()
    if not ir_path.exists():
        raise FileNotFoundError(f"Task IR JSON does not exist: {ir_path}")
    return load_ir_payload(ir_path)


def load_attempt0_resources(
    *,
    framework: str,
    source_type: str,
    retrieval_mode: str,
    vector_model: str,
    index_dir: str | Path | None = None,
    ejc_input: str | Path | None = None,
) -> dict[str, Any]:
    if retrieval_mode not in {"hybrid", "sparse", "dense"}:
        raise ValueError("retrieval_mode must be one of: hybrid, sparse, dense.")
    resolved = resolve_attempt0_inputs(
        framework=framework,
        source_type=source_type,
        index_dir=index_dir,
        ejc_input=ejc_input,
    )
    required_paths = [resolved["ejc_input"]]
    if retrieval_mode in {"hybrid", "sparse"}:
        required_paths.append(resolved["sparse_path"])
    if retrieval_mode in {"hybrid", "dense"}:
        required_paths.extend([resolved["meta_path"], resolved["matrix_path"]])
    for path in required_paths:
        if not path.exists():
            raise FileNotFoundError(f"Required Attempt-0 input does not exist: {path}")

    model = None
    metadata: list[dict[str, Any]] = []
    matrix = None
    if retrieval_mode in {"hybrid", "dense"}:
        model = load_embedding_model(vector_model)
        metadata, matrix = load_vector_matrix_and_metadata(resolved["matrix_path"], resolved["meta_path"])
    return {
        "framework": framework,
        "source_type": source_type,
        "retrieval_mode": retrieval_mode,
        "vector_model": vector_model,
        "index_dir": resolved["index_dir"],
        "ejc_input": resolved["ejc_input"],
        "sparse_path": resolved["sparse_path"],
        "meta_path": resolved["meta_path"],
        "matrix_path": resolved["matrix_path"],
        "ejc_row_map": load_ejc_row_map(resolved["ejc_input"]),
        "embedding_model": model,
        "vector_metadata": metadata,
        "vector_matrix": matrix,
    }


def build_attempt0_package_from_resources(
    *,
    prompt: str,
    ir_payload: dict[str, Any] | None,
    query_mode: str,
    retrieval_mode: str,
    top_k: int,
    context_top_k: int,
    sparse_k: int,
    vector_k: int,
    max_apis_per_record: int,
    max_docs_per_record: int,
    max_code_units_per_record: int,
    resources: dict[str, Any],
) -> dict[str, Any]:
    if retrieval_mode not in {"hybrid", "sparse", "dense"}:
        raise ValueError("--retrieval-mode must be one of: hybrid, sparse, dense.")
    ejc_row_map = dict(resources["ejc_row_map"])
    sparse_path = Path(resources["sparse_path"])
    metadata = resources["vector_metadata"]
    matrix = resources["vector_matrix"]
    model = resources["embedding_model"]
    framework_name = str(resources.get("framework", ""))
    hint_source_text = build_selection_text(prompt, ir_payload)

    query_text = append_framework_query_hints(
        framework_name,
        build_stage1_query_text(
            prompt=prompt,
            query_mode=query_mode,
            ir_payload=ir_payload,
        ),
        hint_source_text,
    )
    sparse_query_text = append_framework_query_hints(
        framework_name,
        build_sparse_stage1_query_text(
            prompt=prompt,
            query_mode=query_mode,
            ir_payload=ir_payload,
        ),
        hint_source_text,
    )
    selection_text = append_framework_query_hints(
        framework_name,
        hint_source_text,
        hint_source_text,
    )
    selection_tokens = set(tokenize_selection_text(selection_text))
    required_facets = build_required_facets(prompt, ir_payload)

    sparse_results = (
        run_sparse_retrieval(sparse_path, sparse_query_text, sparse_k)
        if retrieval_mode in {"hybrid", "sparse"}
        else []
    )
    if retrieval_mode in {"hybrid", "dense"}:
        query_embedding = encode_normalized_texts(model, [query_text])[0]
        vector_results = run_vector_retrieval_cached(
            metadata=metadata,
            matrix=matrix,
            query_embedding=query_embedding,
            top_k=vector_k,
        )
    else:
        vector_results = []
    fused_results = fuse_results(sparse_results, vector_results)
    fused_results = rerank_framework_results(framework_name, fused_results, ejc_row_map, selection_text)
    shortlisted_rows = select_shortlisted_rows(fused_results, ejc_row_map, top_k)
    packaged_candidates = choose_packaged_records(shortlisted_rows, ejc_row_map, required_facets, context_top_k)
    packaged_row_map = {item["id"]: item for item in packaged_candidates}
    packaged_ids = set(packaged_row_map)
    ordered_packaged_ids = [row["id"] for row in shortlisted_rows if row["id"] in packaged_ids]
    ordered_packaged_ids.extend(
        candidate["id"] for candidate in packaged_candidates if candidate["id"] not in set(ordered_packaged_ids)
    )

    aggregated_apis: list[str] = []
    aggregated_docs: list[str] = []
    aggregated_code_units: dict[str, str] = {}
    stage1_records: list[dict[str, Any]] = []
    context_records: list[dict[str, Any]] = []
    evidence_records: list[dict[str, Any]] = []

    for rank, retrieval_row in enumerate(shortlisted_rows, start=1):
        record_id = retrieval_row["id"]
        if record_id not in ejc_row_map:
            raise KeyError(f"Retrieved record {record_id} not found in EJC input {resources['ejc_input']}")
        ejc_row = ejc_row_map[record_id]
        stage1_records.append(summarize_stage1_record(retrieval_row, ejc_row, rank))

    for rank, record_id in enumerate(ordered_packaged_ids, start=1):
        ejc_row = ejc_row_map[record_id]
        raw_apis = [str(item).strip() for item in ejc_row.get("apis", []) if str(item).strip()]
        raw_docs = [str(item).strip() for item in ejc_row.get("docs", []) if str(item).strip()]
        raw_code_units = {
            str(name).strip(): str(code).strip()
            for name, code in dict(ejc_row.get("code_units", {})).items()
            if str(name).strip() and str(code).strip()
        }
        apis = select_ranked_text_items(raw_apis, selection_tokens, max_apis_per_record)
        docs = select_ranked_text_items(raw_docs, selection_tokens, max_docs_per_record)
        code_units = select_ranked_code_units(raw_code_units, selection_tokens, max_code_units_per_record)
        record_profile = dict(packaged_row_map[record_id].get("record_profile", {}))

        aggregated_apis.extend(apis)
        aggregated_docs.extend(docs)
        aggregated_code_units.update(build_namespaced_code_units(record_id, code_units))

        context_records.append(
            {
                "rank": rank,
                "id": ejc_row["id"],
                "source_type": ejc_row["source_type"],
                "retrieval_tier": infer_record_tier(ejc_row),
                "task_intent": ejc_row["task_intent"],
                "apis": apis,
                "docs": docs,
                "code_units": code_units,
                "covered_facets": list(packaged_row_map[record_id].get("covered_facets", [])),
            }
        )
        evidence_records.append(
            {
                "rank": rank,
                "id": ejc_row["id"],
                "task_intent": ejc_row["task_intent"],
                "apis": raw_apis,
                "docs": raw_docs,
                "code_units": raw_code_units,
                "covered_facets": list(packaged_row_map[record_id].get("covered_facets", [])),
                "dependency_evidence": list(record_profile.get("dependency_evidence", [])),
                "symbol_candidates": list(record_profile.get("symbol_candidates", [])),
            }
        )

    evidence_pack = build_targeted_evidence_pack(evidence_records, required_facets, selection_tokens)
    supporting_docs = collect_supporting_docs(shortlisted_rows, ejc_row_map, selection_tokens)

    return {
        "prompt": prompt,
        "stage1": {
            "query_mode": query_mode,
            "retrieval_mode": retrieval_mode,
            "query_text": query_text,
            "sparse_query_text": sparse_query_text,
            "top_k": top_k,
            "context_top_k": context_top_k,
            "records": stage1_records,
        },
        "attempt0_context": {
            "apis": dedupe_preserve_order(aggregated_apis),
            "docs": dedupe_preserve_order(aggregated_docs + supporting_docs),
            "code_units": aggregated_code_units,
            "records": context_records,
            "evidence_pack": evidence_pack,
        },
    }


def main() -> None:
    args = parse_args()
    package = build_attempt0_package(args)

    if args.output:
        output_path = Path(args.output)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(package, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"Saved Attempt-0 context package to {output_path}")
        return

    print(json.dumps(package, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
