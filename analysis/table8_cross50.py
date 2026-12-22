"""Table 8, Table 9, and Section 5.5: Cross50 results on ns-3, SimPy, ns.py, and INET (50 tasks per framework).

Cross50 = the first 30 tasks (prompts drafted with GPT-5.5 and checked manually) plus 20 tasks converted manually.
The first 30 tasks were run in main_runs, the other 20 in additional_runs; the Raw+Repair baseline of all 50 tasks
is in additional_runs. Counts are tasks whose program builds and runs; A0 is Attempt-0 and A2 is the final result.
"""
from __future__ import annotations

import glob
import json
import os

from common import ADDITIONAL, DATASETS, MAIN, PARTS, attempt_rows, case_dirs, case_id, ok, pct

FRAMEWORKS = ("ns3", "simpy", "nspy", "inet")
TIERS = ("introductory", "intermediate", "advanced")
SUBSETS = {"cross30": "cross_framework_30", "crossnew20": "cross_framework_new20"}
CONFIGS = [  # (label, kind, coder tag, IR tag)
    ("Gemini-3.1-Flash-Lite, raw prompt", "raw", "gemini31flashlite", None),
    ("GPT-5.4-nano, raw prompt", "raw", "gpt54nano", None),
    ("Gemini-3.1-Flash-Lite, Raw+Repair", "raw_repair", "gemini31flashlite", None),
    ("GPT-5.4-nano, Raw+Repair", "raw_repair", "gpt54nano", None),
    ("Qwen3-4B IR + Gemini-3.1-Flash-Lite, MIRACLE", "full", "gemini31flashlite", "qwen3-4b"),
    ("GPT-5.4-nano IR + GPT-5.4-nano, MIRACLE", "full", "gpt54nano", "gpt54nano"),
    ("Qwen3-4B IR + GPT-5.4-nano, MIRACLE", "full", "gpt54nano", "qwen3-4b"),
]
ARM = {
    "raw": "ir0rt0rp0_retr_none_ir_none_coder_{c}_*",
    "raw_repair": "ir0rt0rp2_retr_none_ir_none_coder_{c}_*",
    "full": "ir1rt1rp2_retr_hybrid_ir_{ir}_coder_{c}_*",
}


def task_ids_and_tiers() -> tuple[dict, dict]:
    ids, tier = {}, {}
    for subset, folder in SUBSETS.items():
        with open(os.path.join(DATASETS, "ns3", folder, "metadata.json"), encoding="utf-8") as handle:
            for case in json.load(handle)["cases"]:
                tier[case["case_id"]] = case["difficulty"]
        for fw in FRAMEWORKS:
            ids[(fw, subset)] = {os.path.basename(p)[:-4] for p in glob.glob(os.path.join(DATASETS, fw, folder, "prompts", "*.txt"))}
    return ids, tier


IDS, TIER = task_ids_and_tiers()


def results(fw: str, kind: str, coder: str, ir: str | None) -> dict[str, tuple[bool, bool]]:
    """(A0 success, final success) per Cross50 task id."""
    pattern = ARM[kind].format(c=coder, ir=ir)
    out = {}
    for subset in SUBSETS:
        root = ADDITIONAL if (kind == "raw_repair" or subset == "crossnew20") else MAIN
        if fw == "ns3":
            # ns-3 Cross50 tasks are part of the 400 SIMCODE tasks and are read from the full ns-3 runs.
            root = ADDITIONAL if kind == "raw_repair" else MAIN
            runs = [f"{part}_ns3_{pattern}" for part in PARTS]
        else:
            runs = [f"{subset}_{fw}_{pattern}"]
        for run_pattern in runs:
            for _, case in case_dirs(root, run_pattern):
                cid = case_id(case)
                rows = attempt_rows(case)
                if cid in IDS[(fw, subset)] and rows:
                    a0 = any(ok(r) for r in rows if r["variant"] == "attempt0_main")
                    out[cid] = (a0, any(ok(r) for r in rows))
    return out


def main() -> None:
    data = {(label, fw): results(fw, kind, coder, ir) for label, kind, coder, ir in CONFIGS for fw in FRAMEWORKS}
    print("Table 8. Cross50 execution success (task counts out of 50 per framework)")
    print(f"{'Configuration':44s} {'Framework':9s} {'A0':>3s} {'A2':>3s} {'Gain':>5s}  " + "  ".join(f"{t[:5]:>6s}" for t in TIERS))
    for label, kind, _, _ in CONFIGS:
        for fw in FRAMEWORKS:
            d = data[(label, fw)]
            a0 = sum(v[0] for v in d.values())
            a2 = sum(v[1] for v in d.values())
            tiers = []
            for t in TIERS:
                members = [v for cid, v in d.items() if TIER.get(cid) == t]
                tiers.append(f"{sum(v[1] for v in members):2d}/{len(members):2d}")
            gain = f"{a2 - a0:+5d}" if kind != "raw" else f"{'---':>5s}"
            a2_cell = f"{a2:3d}" if kind != "raw" else f"{'---':>3s}"
            print(f"{label:44s} {fw:9s} {a0:3d} {a2_cell} {gain}  " + "  ".join(f"{x:>6s}" for x in tiers))

    print("\nPooled Cross50 execution success (200 tasks)")
    for label in ("Gemini-3.1-Flash-Lite, raw prompt", "Qwen3-4B IR + Gemini-3.1-Flash-Lite, MIRACLE",
                  "GPT-5.4-nano, raw prompt", "GPT-5.4-nano IR + GPT-5.4-nano, MIRACLE"):
        k = sum(v[1] for fw in FRAMEWORKS for v in data[(label, fw)].values())
        print(f"  {label:44s} {k}/200 = {pct(k, 200, 1)}%")

    print("\nTable 9. Execution success (%) on the 30 GPT-5.5-assisted and the 20 manually converted tasks, all frameworks")
    for label in ("Gemini-3.1-Flash-Lite, raw prompt", "Qwen3-4B IR + Gemini-3.1-Flash-Lite, MIRACLE",
                  "GPT-5.4-nano, raw prompt", "GPT-5.4-nano IR + GPT-5.4-nano, MIRACLE"):
        cells = []
        for subset in SUBSETS:
            vals = [data[(label, fw)][cid][1] for fw in FRAMEWORKS for cid in IDS[(fw, subset)] if cid in data[(label, fw)]]
            cells.append(f"{pct(sum(vals), len(vals), 1):>5s} ({len(vals)} cases)")
        print(f"  {label:44s} 30 tasks {cells[0]}   20 tasks {cells[1]}")


if __name__ == "__main__":
    main()
