from __future__ import annotations

import argparse
import html
import json
import logging
import time
import urllib.parse
import urllib.request
from collections import defaultdict
from html.parser import HTMLParser
from pathlib import Path
from typing import Any


PIPELINE_ROOT = Path(__file__).resolve().parent
API_ROOT = "https://api.stackexchange.com/2.3"

logging.basicConfig(level="INFO", format="%(message)s")


class HtmlTextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"p", "br", "li", "pre", "code", "blockquote", "h1", "h2", "h3"}:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        text = data.strip()
        if text:
            self.parts.append(text)

    def get_text(self) -> str:
        lines = [" ".join(line.split()) for line in "".join(self.parts).splitlines()]
        return "\n".join(line for line in lines if line)


def html_to_text(raw_html: str) -> str:
    parser = HtmlTextExtractor()
    parser.feed(html.unescape(raw_html or ""))
    return parser.get_text()


def slugify(value: str) -> str:
    return "".join(ch if ch.isalnum() else "_" for ch in value).strip("_") or "item"


def chunk_text(text: str, max_chars: int = 4000, overlap: int = 400) -> list[str]:
    text = text.strip()
    if len(text) <= max_chars:
        return [text] if text else []

    chunks: list[str] = []
    start = 0
    while start < len(text):
        end = min(len(text), start + max_chars)
        if end < len(text):
            split_at = text.rfind("\n\n", start, end)
            if split_at <= start:
                split_at = text.rfind("\n", start, end)
            if split_at > start:
                end = split_at
        chunk = text[start:end].strip()
        if chunk:
            chunks.append(chunk)
        if end >= len(text):
            break
        next_start = max(0, end - overlap)
        if next_start <= start:
            next_start = end
        start = next_start
    return chunks


def fetch_json(url: str) -> dict[str, Any]:
    request = urllib.request.Request(url, headers={"User-Agent": "miracle-rag/1.0"})
    with urllib.request.urlopen(request, timeout=60) as response:
        payload = json.loads(response.read().decode("utf-8"))
    if payload.get("backoff"):
        time.sleep(int(payload["backoff"]))
    return payload


def search_questions(query: str, tag: str, pagesize: int) -> list[dict[str, Any]]:
    params = {
        "order": "desc",
        "sort": "relevance",
        "q": query,
        "tagged": tag,
        "site": "stackoverflow",
        "pagesize": str(pagesize),
        "filter": "withbody",
    }
    url = f"{API_ROOT}/search/advanced?{urllib.parse.urlencode(params)}"
    return fetch_json(url).get("items", [])


def fetch_answers(question_ids: list[int]) -> list[dict[str, Any]]:
    if not question_ids:
        return []
    answers: list[dict[str, Any]] = []
    for start in range(0, len(question_ids), 100):
        ids = ";".join(str(qid) for qid in question_ids[start : start + 100])
        params = {
            "order": "desc",
            "sort": "votes",
            "site": "stackoverflow",
            "filter": "withbody",
            "pagesize": "100",
        }
        url = f"{API_ROOT}/questions/{ids}/answers?{urllib.parse.urlencode(params)}"
        answers.extend(fetch_json(url).get("items", []))
    return answers


def load_config(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def write_jsonl(path: Path, rows: list[dict[str, Any]]) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    return len(rows)


def build_corpus(config_path: Path, output_path: Path) -> int:
    config = load_config(config_path)
    framework = str(config["framework"]).strip()
    tag = str(config["tagged"]).strip()
    pagesize = int(config.get("pagesize", 12))
    max_chunks = int(config.get("max_chunks", 50))
    queries = [str(query).strip() for query in config.get("queries", []) if str(query).strip()]
    if not framework or not tag or not queries:
        raise ValueError("Config must define framework, tagged, and non-empty queries")

    questions: dict[int, dict[str, Any]] = {}
    for query in queries:
        items = search_questions(query, tag, pagesize)
        for item in items:
            questions[int(item["question_id"])] = item
        logging.info("Fetched %d question(s) for query: %s", len(items), query)

    answers = fetch_answers(sorted(questions))
    answers_by_question: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for answer in answers:
        answers_by_question[int(answer["question_id"])].append(answer)

    raw_path = PIPELINE_ROOT / "corpora" / "raw_stackoverflow" / f"{framework}_questions_answers.json"
    raw_path.parent.mkdir(parents=True, exist_ok=True)
    raw_path.write_text(
        json.dumps({"questions": list(questions.values()), "answers": answers}, indent=2),
        encoding="utf-8",
    )

    rows: list[dict[str, Any]] = []
    for qid, question in questions.items():
        title = html_to_text(question.get("title", ""))
        question_url = question.get("link", "")
        question_tags = [str(tag_value) for tag_value in question.get("tags", [])]
        question_body = html_to_text(question.get("body", ""))
        accepted_answer_id = question.get("accepted_answer_id")
        for answer in answers_by_question.get(qid, []):
            accepted = int(answer.get("answer_id") == accepted_answer_id)
            answer_text = html_to_text(answer.get("body", ""))
            merged = "\n\n".join(
                [
                    f"Question: {title}",
                    f"Question Context: {question_body}",
                    f"Answer:\n{answer_text}",
                ]
            )
            for chunk_index, chunk in enumerate(chunk_text(merged), start=1):
                rows.append(
                    {
                        "source_type": "stackoverflow",
                        "source_name": f"stackoverflow:{qid}",
                        "title": title,
                        "url": answer.get("share_link") or question_url,
                        "version": "",
                        "module": "",
                        "tags": question_tags,
                        "accepted": accepted,
                        "answer_score": int(answer.get("score", 0)),
                        "question_score": int(question.get("score", 0)),
                        "text": chunk,
                        "metadata": {
                            "framework": framework,
                            "question_id": qid,
                            "answer_id": answer.get("answer_id"),
                            "chunk_index": chunk_index,
                            "query_hits": [
                                query
                                for query in queries
                                if query.lower() in f"{title} {question_body}".lower()
                            ],
                            "source_license": "Stack Overflow content; see source URL for license terms",
                        },
                    }
                )

    rows.sort(
        key=lambda row: (
            -int(row.get("accepted", 0)),
            -int(row.get("answer_score", 0)),
            -int(row.get("question_score", 0)),
            str(row.get("source_name", "")),
            int(row.get("metadata", {}).get("chunk_index", 0)),
        )
    )
    if max_chunks > 0:
        rows = rows[:max_chunks]

    count = write_jsonl(output_path, rows)
    logging.info("Wrote %d StackOverflow chunk(s) to %s", count, output_path)
    logging.info("Raw API payload saved to %s", raw_path)
    return count


def main() -> None:
    parser = argparse.ArgumentParser(description="Build a framework-specific StackOverflow JSONL corpus.")
    parser.add_argument("--config", required=True, help="JSON config with framework, tag, queries, pagesize.")
    parser.add_argument("--output", required=True, help="Output JSONL path.")
    args = parser.parse_args()

    build_corpus(Path(args.config).expanduser().resolve(), Path(args.output).expanduser().resolve())


if __name__ == "__main__":
    main()
