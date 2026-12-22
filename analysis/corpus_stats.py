"""Table 2: composition of the retrieval knowledge base per framework and source type.

Two counts are printed for every framework: the records of the source corpus (pipeline/corpora, before EJC
conversion) and the EJC records that retrieval searches (pipeline/ejc). For ns-3, the EJC conversion merges the
chunks of one source file into a single record, so the two counts differ. For INET, .ned and .msg files under src/
are reported as API references, and the 33 tutorial files are reported separately.
"""
from __future__ import annotations

import json
import os
from collections import Counter

from common import ROOT

PIPELINE = os.path.join(ROOT, "pipeline")
FRAMEWORKS = ("ns3", "simpy", "nspy", "inet")
ROWS = ("Source files", "API references", "Official documentation", "Example programs", "Tutorials", "Stack Overflow posts")


def category(source_type: str, source_name: str) -> str:
    kind = source_type.rsplit("_", 1)[-1]
    if source_type == "stackoverflow":
        return "Stack Overflow posts"
    if source_type == "inet_example" and "/tutorials/" in source_name:
        return "Tutorials"
    if source_type == "inet_source" and source_name.endswith((".ned", ".msg")):
        return "API references"
    return {"source": "Source files", "api": "API references", "official": "Official documentation",
            "example": "Example programs"}[kind]


def read(path: str, name_of) -> Counter:
    counts = Counter()
    if os.path.exists(path):
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                row = json.loads(line)
                counts[category(row["source_type"], name_of(row) or "")] += 1
    return counts


def main() -> None:
    corpus, ejc = {}, {}
    for fw in FRAMEWORKS:
        corpus[fw] = read(os.path.join(PIPELINE, "corpora", f"{fw}_framework_corpus.jsonl"), lambda r: r.get("source_name"))
        corpus[fw] += read(os.path.join(PIPELINE, "corpora", f"{fw}_stackoverflow_corpus.jsonl"), lambda r: r.get("source_name"))
        ejc[fw] = read(os.path.join(PIPELINE, "ejc", f"{fw}_retrieval_full.jsonl"),
                       lambda r: r.get("metadata", {}).get("source_name"))
    for title, data in (("Source corpus records (before EJC conversion)", corpus), ("EJC records searched by retrieval", ejc)):
        print(title)
        print(f"  {'Source type':24s}" + "".join(f"{fw:>9s}" for fw in FRAMEWORKS))
        for row in ROWS:
            print(f"  {row:24s}" + "".join(f"{data[fw][row]:9,d}" for fw in FRAMEWORKS))
        print(f"  {'Total':24s}" + "".join(f"{sum(data[fw].values()):9,d}" for fw in FRAMEWORKS) + "\n")


if __name__ == "__main__":
    main()
