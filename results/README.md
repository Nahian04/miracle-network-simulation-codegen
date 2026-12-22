# Results

`runs.tar.xz` unpacks to `runs/` (`tar -xJf runs.tar.xz`), which holds one folder per run and one folder per task inside `cases/`. Runs that were executed in several shards
are merged into one folder, and when a task was run more than once only its complete record is kept.

| Folder | Runs | Cases | Contents |
|---|---:|---:|---|
| `runs/main_runs` | 61 | 8,782 | Raw-prompt and MIRACLE runs on the 400 ns-3 tasks, the Qwen3-Coder-Next ablations, and the Cross30 runs |
| `runs/additional_runs` | 67 | 4,800 | Raw+Repair and Retrieval+Repair, Cross-new20, the dense-weight and pool-size variants, the runs without framework rules, and the 100-task cost subset |
| `runs/rejudged_runs` | 12 | 2,400 | The main API-based ns-3 runs judged again by both judges for Section 5.2 and Table 5 |

## Files in a case folder

| File | Contents |
|---|---|
| `attempt_log.csv` | One row per attempt: variant (`attempt0_main`, `attempt1_main_repair`, `attempt2_main_repair`), build and run status, and the first error line |
| `case_complete.json` | Written when the case finished all of its attempts |
| `attempt*_main*.cc`, `.py`, `.inet` | The final generated program (for INET, the generated files concatenated with `// FILE:` markers) |
| `task_accuracy_judgment.json` | Main judge (Qwen3-Coder-Next) verdict on the final program |
| `task_accuracy_attempt{0,1,2}_*_judgment.json` | Main judge verdict on the program of that attempt (Table 4, A0 and A1) |
| `task_accuracy_devstral_judgment.json` | Second judge (Devstral Small 2) verdict |
| `llm_calls.jsonl` | One line per LLM call: stage, model, token counts, latency |

Generated programs and call logs were not kept for every run. The programs are missing for the dense-weight and
pool-size variants, the runs without framework rules, the cost subset, the INET runs in `additional_runs`, the
Retrieval+Repair runs on SimPy and ns.py, and the Cross-new20 MIRACLE runs with Qwen3-4B as IR model. Their attempt
logs and verdicts are complete, and none of the paper's numbers needs the missing files.

Home folders in the records are shortened to `~/`, and paths inside a run start at `runs/`.

## Other files

| File | Contents |
|---|---|
| `manual_check.csv` | The 40 programs of the manual check: configuration, task, judge verdict, manual label, and the requirements that failed |
| `cost_subset_ids.json` | The 100 ns-3 tasks of the cost comparison in Section 5.1.1 |
| `reference_similarity.csv` | Per-case BLEU, CodeBLEU and CodeBERTScore of the executed ns-3 programs in Table 10 |
