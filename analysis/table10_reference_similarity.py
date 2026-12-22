"""Table 10: reference-code similarity (BLEU, CodeBLEU, CodeBERTScore) of the executed ns-3 programs.

Per-case scores are stored in results/reference_similarity.csv. They are computed by the pipeline's own metric script
(pipeline/compute_reference_metrics.py) on the final program of every case that builds and runs, against the SIMCODE
reference solution of the same task. Use --compute to recompute that file from the released programs (needs the
pipeline environment and downloads microsoft/codebert-base on first use); without it the stored scores are summarized.
Each table cell is the mean over the executed cases of both partitions.
"""
from __future__ import annotations

import argparse
import csv
import os
import shutil
import subprocess
import sys
import tempfile

from common import DATASETS, MAIN, PARTS, RESULTS, ROOT, attempt_rows, case_dirs, case_id, ok

OUT = os.path.join(RESULTS, "reference_similarity.csv")
METRICS = ("BLEU", "CodeBLEU", "CodeBERTScore")

RAW = "ir0rt0rp0_retr_none_ir_none_coder_{c}_repair_none_parser_none_full_top10_ctx0"
RAW_REPAIR = "ir0rt0rp2_retr_none_ir_none_coder_{c}_repair_{c}_parser_{c}_full_top10_ctx0"
FULL = "ir1rt1rp2_retr_hybrid_ir_{i}_coder_{c}_repair_{c}_parser_{c}_full_top10_ctx3"
ROWS = [
    ("Raw-prompt baseline (no IR, no retrieval, no repair)", [
        ("---", "GPT-5.4-nano", RAW.format(c="gpt54nano")),
        ("---", "Gemini-3.1-Flash-Lite", RAW.format(c="gemini31flashlite")),
        ("---", "GPT-4.1", RAW.format(c="gpt41")),
    ]),
    ("Raw prompt with repair (no IR, no retrieval, two repair rounds)", [
        ("---", "Qwen3-Coder-Next", RAW_REPAIR.format(c="qwen3-coder-next-latest")),
        ("---", "Llama 3.3", RAW_REPAIR.format(c="llama33-latest")),
        ("---", "DeepSeek-R1-32B", RAW_REPAIR.format(c="deepseek-r1-32b-latest")),
    ]),
    ("Full MIRACLE (IR + hybrid retrieval + repair, c=3)", [
        ("GPT-5.4-nano", "GPT-5.4-nano", FULL.format(i="gpt54nano", c="gpt54nano")),
        ("Qwen3-4B", "GPT-5.4-nano", FULL.format(i="qwen3-4b", c="gpt54nano")),
        ("Qwen3-4B", "Gemini-3.1-Flash-Lite", FULL.format(i="qwen3-4b", c="gemini31flashlite")),
        ("GPT-5.4-nano", "GPT-4.1", FULL.format(i="gpt54nano", c="gpt41")),
        ("Qwen3-4B", "GPT-4.1", FULL.format(i="qwen3-4b", c="gpt41")),
        ("Qwen3-Coder-Next", "Qwen3-Coder-Next", FULL.format(i="qwen3-coder-next-latest", c="qwen3-coder-next-latest")),
        ("Llama 3.3", "Llama 3.3", FULL.format(i="llama33-latest", c="llama33-latest")),
        ("DeepSeek-R1-32B", "DeepSeek-R1-32B", FULL.format(i="deepseek-r1-32b-latest", c="deepseek-r1-32b-latest")),
    ]),
]


def executed_programs(run: str):
    """(task id, path) of the final program of every case in the run that builds and runs."""
    for _, case in case_dirs(MAIN, run):
        rows = attempt_rows(case)
        passed = [r["variant"] for r in rows if ok(r)]
        if passed:
            yield case_id(case), os.path.join(case, passed[0] + ".cc")


def compute() -> None:
    script = os.path.join(ROOT, "pipeline", "compute_reference_metrics.py")
    records = []
    for _, configs in ROWS:
        for _, _, config in configs:
            for part in PARTS:
                run = f"{part}_ns3_{config}"
                with tempfile.TemporaryDirectory() as tmp:
                    selected, out = os.path.join(tmp, "selected"), os.path.join(tmp, "out")
                    os.makedirs(selected)
                    for task, path in executed_programs(run):
                        shutil.copyfile(path, os.path.join(selected, f"{task}.cc"))
                    if not os.listdir(selected):
                        continue
                    references = os.path.join(DATASETS, "ns3", f"ns3_{part}", "references")
                    subprocess.run([sys.executable, script, "--selected-dir", selected, "--reference-dir", references,
                                    "--output-dir", out], check=True, cwd=os.path.join(ROOT, "pipeline"),
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    with open(os.path.join(out, "selected_output_metrics.csv"), newline="") as handle:
                        for row in csv.DictReader(handle):
                            records.append({"run": run, "task": row["file"].rsplit(".", 1)[0],
                                            **{m: row[m] for m in METRICS}})
                print(f"  {run}: done", flush=True)
    with open(OUT, "w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=["run", "task", *METRICS])
        writer.writeheader()
        writer.writerows(records)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--compute", action="store_true", help="recompute results/reference_similarity.csv")
    if parser.parse_args().compute:
        compute()

    scores: dict[str, list[dict]] = {}
    with open(OUT, newline="") as handle:
        for row in csv.DictReader(handle):
            scores.setdefault(row["run"].split("_ns3_", 1)[1], []).append(row)

    print("Table 10. Reference-code similarity, ns-3 (mean over executed cases)")
    print(f"  {'IR model':18s} {'Coder model':22s} {'n':>4s} " + " ".join(f"{m:>13s}" for m in METRICS))
    for title, configs in ROWS:
        print(f"  {title}")
        for ir, coder, config in configs:
            rows = scores.get(config, [])
            means = [sum(float(r[m]) for r in rows) / len(rows) for m in METRICS]
            print(f"  {ir:18s} {coder:22s} {len(rows):4d} " + " ".join(f"{v:13.2f}" for v in means))


if __name__ == "__main__":
    main()
