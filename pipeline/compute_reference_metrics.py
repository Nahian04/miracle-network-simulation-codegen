from __future__ import annotations

import os

os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
os.environ.setdefault("MPLCONFIGDIR", "/tmp/matplotlib")

import argparse
import contextlib
import io
import logging
import re
import time
from pathlib import Path

import Levenshtein
import pandas as pd
import sacrebleu
from bert_score import score as bertscore
from huggingface_hub import snapshot_download
from rouge_score import rouge_scorer
from sentence_transformers import SentenceTransformer, models, util

from metrics_evaluation.metrics import codebleu

try:
    from tqdm.auto import tqdm
except Exception:  # pragma: no cover - fallback when tqdm is unavailable
    tqdm = None


logging.basicConfig(level="INFO", format="%(message)s")
for logger_name in ("httpx", "httpcore", "huggingface_hub", "transformers", "sentence_transformers"):
    logging.getLogger(logger_name).setLevel(logging.WARNING)

CODEBERT_MODEL_ID = "microsoft/codebert-base"


def resolve_codebert_model() -> str:
    try:
        return snapshot_download(repo_id=CODEBERT_MODEL_ID, local_files_only=True)
    except Exception:
        logging.warning("Local CodeBERT cache not found; falling back to remote model resolution.")
        return CODEBERT_MODEL_ID


COMMON_PATTERNS = {
    "for(": None,
    "while(": None,
    "if(": None,
    "std::": None,
    "ns3::": None,
    "return": None,
    "{": None,
    "}": None,
    ";": None,
}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Compute paper-style similarity metrics for selected final outputs against dataset reference codes."
    )
    parser.add_argument("--selected-dir", required=True, help="Directory containing selected final source outputs, named by prompt id.")
    parser.add_argument("--reference-dir", required=True, help="Reference code directory containing matching source files.")
    parser.add_argument("--output-dir", required=True, help="Directory where metrics CSV files will be written.")
    return parser.parse_args()


def resolve_reference_path(reference_dir: Path, hyp_path: Path) -> Path | None:
    exact_path = reference_dir / hyp_path.name
    if exact_path.exists():
        return exact_path
    same_stem = sorted(reference_dir.glob(f"{hyp_path.stem}.*"))
    if len(same_stem) == 1:
        return same_stem[0]
    return None


def filter_common_ngrams(code: str) -> str:
    tokens = code.split()
    return " ".join(token for token in tokens if token not in COMMON_PATTERNS)


def token_jaccard(ref: str, hyp: str) -> float:
    tok_ref = set(re.findall(r"[A-Za-z_]\w+", ref))
    tok_hyp = set(re.findall(r"[A-Za-z_]\w+", hyp))
    return len(tok_ref & tok_hyp) / (len(tok_ref | tok_hyp) or 1)


def bertscore_code(refs: list[str], hyps: list[str], model_path: str) -> list[float]:
    with contextlib.redirect_stdout(io.StringIO()):
        _, _, f1 = bertscore(
            hyps,
            refs,
            lang="en",
            model_type=model_path,
            num_layers=12,
            verbose=False,
            idf=False,
        )
    return [float(value.item()) for value in f1]


def embedding_cosines(embed_model: SentenceTransformer, refs: list[str], hyps: list[str]) -> list[float]:
    ref_embeddings = embed_model.encode(refs, convert_to_tensor=True, show_progress_bar=False)
    hyp_embeddings = embed_model.encode(hyps, convert_to_tensor=True, show_progress_bar=False)
    cosine_matrix = util.cos_sim(ref_embeddings, hyp_embeddings)
    return [float(cosine_matrix[i, i].item()) for i in range(len(refs))]


def safe(metric_name: str, metric_fn, default: float = float("nan")) -> float:
    try:
        return float(metric_fn())
    except Exception as exc:
        logging.warning("Metric failed (%s): %s", metric_name, exc)
        return default


def safe_sequence(metric_name: str, metric_fn, default: list[float] | None = None) -> list[float]:
    try:
        return list(metric_fn())
    except Exception as exc:
        logging.warning("Metric failed (%s): %s", metric_name, exc)
        return [] if default is None else default


def main() -> None:
    args = parse_args()
    selected_dir = Path(args.selected_dir).expanduser().resolve()
    reference_dir = Path(args.reference_dir).expanduser().resolve()
    output_dir = Path(args.output_dir).expanduser().resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    selected_files = sorted(
        [path for path in selected_dir.iterdir() if path.is_file() and not path.name.startswith(".")],
        key=lambda path: (path.stem, path.suffix),
    )
    if not selected_files:
        raise FileNotFoundError(f"No selected source files found in {selected_dir}")

    rouge = rouge_scorer.RougeScorer(["rougeL"], use_stemmer=False)
    model_path = resolve_codebert_model()
    with contextlib.redirect_stdout(io.StringIO()):
        word_embedding_model = models.Transformer(model_path)
        pooling_model = models.Pooling(
            word_embedding_model.get_word_embedding_dimension(),
            pooling_mode="cls",
        )
        embed_model = SentenceTransformer(modules=[word_embedding_model, pooling_model])

    run_started_at = time.perf_counter()
    payload_rows: list[dict[str, str]] = []
    rows: list[dict[str, float | str]] = []
    progress_bar = tqdm(selected_files, total=len(selected_files), desc="metrics", unit="file", dynamic_ncols=True) if tqdm else None
    iterator = progress_bar if progress_bar is not None else selected_files
    for hyp_path in iterator:
        ref_path = resolve_reference_path(reference_dir, hyp_path)
        if ref_path is None or not ref_path.exists():
            logging.warning("Missing reference for %s", hyp_path.name)
            continue
        hyp_code = hyp_path.read_text(encoding="utf-8", errors="ignore")
        ref_code = ref_path.read_text(encoding="utf-8", errors="ignore")
        payload_rows.append({"file": hyp_path.name, "ref_code": ref_code, "hyp_code": hyp_code})

        rows.append(
            {
                "file": hyp_path.name,
                "BLEU": safe("BLEU", lambda: sacrebleu.corpus_bleu([hyp_code], [[ref_code]]).score),
                "ROUGE_L": safe("ROUGE_L", lambda: rouge.score(ref_code, hyp_code)["rougeL"].fmeasure * 100),
                "ChrF": safe("ChrF", lambda: sacrebleu.corpus_chrf([hyp_code], [[ref_code]]).score),
                "CodeBLEU": safe("CodeBLEU", lambda: codebleu(ref_code, hyp_code) * 100),
                "Levenshtein": safe("Levenshtein", lambda: Levenshtein.distance(ref_code, hyp_code)),
                "CodeBERTScore": float("nan"),
                "EmbeddingCosine": float("nan"),
                "CloneJaccard": safe("CloneJaccard", lambda: token_jaccard(ref_code, hyp_code) * 100),
                "CrystalBLEU": safe(
                    "CrystalBLEU",
                    lambda: sacrebleu.corpus_bleu([filter_common_ngrams(hyp_code)], [[filter_common_ngrams(ref_code)]]).score,
                ),
            }
        )
        if progress_bar is not None:
            progress_bar.set_postfix_str(hyp_path.name)

    if not rows:
        raise RuntimeError("No metrics rows were produced")

    refs = [payload["ref_code"] for payload in payload_rows]
    hyps = [payload["hyp_code"] for payload in payload_rows]

    bert_scores = safe_sequence("CodeBERTScore", lambda: bertscore_code(refs, hyps, model_path))
    if len(bert_scores) == len(rows):
        for row, score in zip(rows, bert_scores):
            row["CodeBERTScore"] = score * 100

    cosine_scores = safe_sequence("EmbeddingCosine", lambda: embedding_cosines(embed_model, refs, hyps))
    if len(cosine_scores) == len(rows):
        for row, score in zip(rows, cosine_scores):
            row["EmbeddingCosine"] = score

    if progress_bar is not None:
        progress_bar.close()

    per_file = pd.DataFrame(rows)
    summary = pd.DataFrame(
        [
            {
                "cases": len(per_file),
                **{column: per_file[column].mean() for column in per_file.columns if column != "file"},
            }
        ]
    )
    per_file.to_csv(output_dir / "selected_output_metrics.csv", index=False)
    summary.to_csv(output_dir / "selected_output_metrics_summary.csv", index=False)
    print(f"Metrics completed in {time.perf_counter() - run_started_at:.1f}s")
    print(output_dir / "selected_output_metrics.csv")
    print(output_dir / "selected_output_metrics_summary.csv")


if __name__ == "__main__":
    main()
