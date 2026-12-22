# MIRACLE

MIRACLE turns a natural-language network simulation scenario into an executable simulation program. Each scenario is
first translated into a framework-agnostic intermediate representation (IR). The IR guides hybrid keyword and dense
retrieval over a knowledge base of documentation and code examples for the target simulator. The coder model writes
the program from the prompt, the IR and the retrieved context, and the program is then built, run and repaired from
its own build and runtime errors. A simulator is added by writing one adapter and one knowledge base. This repository
covers ns-3, SimPy, ns.py and OMNeT++/INET.

This repository accompanies the paper *MIRACLE: A cross-framework retrieval-augmented pipeline for network simulation
code generation with large language models*. It contains the pipeline, the knowledge bases and indexes, the task sets,
the per-case results of every run reported in the paper, and the scripts that recompute every table and figure from
those results.

## Repository layout

| Path | Contents |
|---|---|
| `pipeline/` | The pipeline: IR construction, retrieval, code generation, build-and-run validation, repair, and the LLM judges |
| `pipeline/frameworks/` | One adapter per simulator (build and run commands, generation rules) |
| `pipeline/framework_datasets/` | Task sets: SIMCODE ns-3 (182 small + 218 large tasks) and Cross50 (Cross30 + Cross-new20) for every simulator |
| `pipeline/corpora/`, `pipeline/ejc/`, `pipeline/index/` | Source corpora, Enhanced JSON Context (EJC) knowledge bases, and the sparse (SQLite FTS5) and dense indexes built from them |
| `configs/llm_reproducibility.json` | Model endpoints and decoding settings (seed, temperature, provider pinning) |
| `results/runs.tar.xz` | Per-case records of every run in the paper, unpacked to `results/runs/` (see `results/README.md`) |
| `results/manual_check.csv` | Manual labels of the 40 programs used to validate the judge |
| `results/reference_similarity.csv` | Per-case BLEU, CodeBLEU and CodeBERTScore of every executed ns-3 program in Table 10 |
| `analysis/` | One script per table or result of the paper |
| `figures/make_figures.py` | Regenerates Figs. 3 to 6 |

## Reproducing the paper's numbers

The analysis scripts read only `results/` and need no LLM access or simulator. Python 3.10 is used throughout.

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
tar -xJf results/runs.tar.xz -C results      # per-case records, about 220 MB unpacked
cd analysis
python table4_ns3_results.py
```

| Paper item | Script |
|---|---|
| Table 2 (knowledge base composition) | `corpus_stats.py` |
| Table 4 (stage-wise ns-3 results, Wilson intervals) | `table4_ns3_results.py` |
| Table 5 (same repair budget for the raw prompt), McNemar tests, judge repeatability | `table5_matched_repair.py` |
| Calls and tokens on the 100-task cost subset (Section 5.1.1) | `cost_subset.py` |
| Section 5.2, Table 6 and Fig. 3 (judge validation) | `judge_validation.py` |
| Table 7 and Fig. 4 (components, retrieval mode, context size) | `table7_components.py` |
| Table 8 and Table 9 (Cross50) | `table8_cross50.py` |
| Framework rules on and off, ns.py import check (Sections 5.5, 5.6 and 6.1) | `framework_rules.py` |
| Fig. 5 and repair rate by failure family (Section 5.7) | `failure_families.py` |
| Table 10 (reference-code similarity) | `table10_reference_similarity.py` |
| Fig. 6 (tokens by context size) | `token_consumption.py` |
| Dense weight and pool sizes, tuning hold-out (Sections 3.2 and 6.4) | `retrieval_settings.py` |

`python figures/make_figures.py` writes Figs. 3 to 6 to `figures/output/`.

Conventions. ns-3 rates use all 400 tasks as the denominator, and a task without a complete record counts as a
failure. Percentages with one decimal are rounded half up. `table10_reference_similarity.py --compute` recomputes
`results/reference_similarity.csv` from the released programs with `pipeline/compute_reference_metrics.py`; it
downloads `microsoft/codebert-base` on first use.

## Running the pipeline

### Requirements

* Python 3.10 and `pip install -r requirements.txt`.
* ns-3.41, built (`--framework-root` points to the `ns-3.41` folder that contains `./ns3` and `scratch/`).
* OMNeT++ 6.0.3 with INET 4.5.4 for INET tasks: `opp_makemake` and `opp_run` on `PATH`, and `INET_ROOT` pointing to
  the INET source tree.
* SimPy and ns.py run in Python. ns.py is vendored in `pipeline/runtime/nspy/vendor/ns.py` (Apache-2.0).
* Model access. API models are called through OpenRouter (`OPENROUTER_API_KEY`). Local models are served through an
  OpenAI-compatible endpoint: Ollama for Qwen3-Coder-Next, Llama 3.3 70B and DeepSeek-R1-Distill-Qwen-32B (Q4_K_M), and
  vLLM for Qwen3-4B-Instruct-2507 (BF16). The endpoint of each stage is set with `MIRACLE_<STAGE>_BASE_URL` and
  `MIRACLE_<STAGE>_API_KEY`, where `<STAGE>` is `IR`, `CODER`, `REPAIR` or `JUDGE`; the error parser uses the repair
  endpoint. Unset stages use OpenRouter.

### Example: full MIRACLE on the large ns-3 partition

```bash
export OPENROUTER_API_KEY=...
M=openai/gpt-5.4-nano-20260317
python pipeline/run_dataset_full_flow.py \
  --framework ns3 --framework-root /path/to/ns-allinone-3.41/ns-3.41 \
  --prompt-dir pipeline/framework_datasets/ns3/ns3_large/prompts \
  --run-dir runs/large_ns3_ir1rt1rp2_retr_hybrid_ir_gpt54nano_coder_gpt54nano_repair_gpt54nano_parser_gpt54nano_full_top10_ctx3 \
  --source-type full --query-mode raw_plus_ir \
  --use-ir 1 --use-retrieval 1 --retrieval-mode hybrid --top-k 10 --context-top-k 3 \
  --ir-model $M --coder-model $M --repair-model $M --parsed-error-model $M --repair-budget 2
```

The other configurations of the paper change only these options:

| Configuration | Options |
|---|---|
| Raw prompt | `--query-mode raw_prompt --use-ir 0 --use-retrieval 0 --retrieval-mode none --context-top-k 0 --raw-prompt-baseline --ir-model none --repair-model none --parsed-error-model none --repair-budget 0` |
| Raw+Repair | `--query-mode raw_prompt --use-ir 0 --use-retrieval 0 --retrieval-mode none --ir-model none --repair-budget 2` |
| Retrieval+Repair | `--query-mode raw_prompt --use-ir 0 --use-retrieval 1 --retrieval-mode hybrid --ir-model none --repair-budget 2` |
| Retrieval mode / context size | `--retrieval-mode {hybrid,dense,sparse}`, `--context-top-k {1,3,5}` |
| Other simulators | `--framework {simpy,nspy,inet}`, `--framework-root pipeline/runtime/<framework>`, prompts from `pipeline/framework_datasets/<framework>/cross_framework_{30,new20}/prompts` |

Task-level accuracy is judged after a run:

```bash
python pipeline/judge_task_accuracy_ns3.py --run-dir runs/<run> --judge-model qwen3-coder-next:latest
```

Add `--source-variant attempt0_main` (or `attempt1_main_repair`) to judge an earlier attempt, as in Table 4. The judges
for the other simulators are `judge_task_accuracy_{simpy,nspy,inet}.py`. The second judge of Section 5.2 is
`devstral-small-2:24b` with `--judgment-filename task_accuracy_devstral_judgment.json`.

Two helper scripts are optional. `pipeline/seed_common_artifacts.py` computes the task IR and retrieval context of every
prompt once and stores them in `pipeline/common_artifacts/`. `run_dataset_full_flow.py` then reuses them, so runs that
differ only in the coder or repair model share the same IR and context.
`pipeline/summarize_full_flow_results.py --run-dir runs/<run>` writes case-level and overall CSV summaries of a run to
`runs/<run>/summaries/`.

### Retrieval settings

The defaults are the paper settings. The variants of Sections 3.2 and 6.4 are set with environment variables:

| Variable | Default | Meaning |
|---|---|---|
| `MIRACLE_DENSE_WEIGHT` | `0.6` | Weight of the dense score in the hybrid score (the sparse weight is 1 minus this) |
| `MIRACLE_SPARSE_POOL` | `20` | BM25 candidates scored before fusion |
| `MIRACLE_DENSE_POOL` | `10` | Dense candidates scored before fusion |
| `MIRACLE_FRAMEWORK_RULES` | `on` | Framework-specific generation rules for ns.py and INET (`off` removes them) |

### Rebuilding the knowledge base

The released corpora, EJC files and indexes are the ones used in the paper. To rebuild them:
`build_stackoverflow_corpus.py` (Stack Exchange API, run once), `bootstrap_simpy_assets.py` (SimPy corpus),
`materialize_full_retrieval.py` (source records to EJC records, LLM-assisted) and `build_stage1_indexes.py` (sparse and
dense indexes). Source paths in the corpora are written with a `<LOCAL_PATH>` placeholder for the local install folder.

## Notes on the released runs

* Run folder names encode the configuration: partition (`small`, `large`, `cross30`, `crossnew20`), framework, IR
  (`ir0/ir1`), retrieval (`rt0/rt1`), repair budget (`rp0/rp2`), retrieval mode, the IR, coder, repair and parser
  models, and the context size (`ctx`). Variant runs replace the coder tag: `lam04nano` and `lam08nano` are dense
  weights 0.4 and 0.8, `poolsmallnano` and `poollargenano` are pools of 10/5 and 40/20, and the `nc30_*` and `ncnew20_*`
  runs are Cross50 runs without the framework rules.
* Decoding. Local models use temperature 0.0. API models use seed 42 and no provider fallback. The main API runs
  (raw prompt and MIRACLE) used the provider's default temperature, while the API runs added later (Raw+Repair,
  Retrieval+Repair, Cross-new20) used temperature 0.0, which is the setting in
  `configs/llm_reproducibility.json`.
* The local Ollama models are called under the tags `llama33:latest` and `deepseek-r1-32b:latest`.
* API results depend on provider-side model versions and may not be reproduced exactly.

## Citation

See `CITATION.cff`. The ns-3 tasks come from the SIMCODE benchmark
(<https://github.com/tasnim7ahmed/simcode-bench>, CC BY-NC 4.0).

## License

Released under the Creative Commons Attribution-NonCommercial 4.0 International License (`LICENSE.md`). Third-party
material in the retrieval corpora, the vendored ns.py, and the CodeBLEU code keeps its original license, as listed
in `LICENSE.md`.
