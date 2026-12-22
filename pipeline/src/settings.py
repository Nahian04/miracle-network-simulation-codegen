"""Run-level settings that can be changed through environment variables.

The defaults are the settings used for the main results in the paper. The
alternative values reported in the paper (dense weights 0.4 and 0.8, candidate
pools of 10/5 and 40/20, and runs without framework rules) are obtained by
setting these variables before starting a run, for example:

    MIRACLE_DENSE_WEIGHT=0.4 python3 run_dataset_full_flow.py ...

Child processes started by the pipeline inherit the same values.
"""
from __future__ import annotations

import os

# Weight of the dense (embedding) score in hybrid retrieval. The sparse (BM25)
# score receives the remaining weight.
DENSE_WEIGHT = float(os.getenv("MIRACLE_DENSE_WEIGHT", "0.6"))
SPARSE_WEIGHT = round(1.0 - DENSE_WEIGHT, 4)

# Number of candidates taken from each retriever before fusion.
SPARSE_POOL = int(os.getenv("MIRACLE_SPARSE_POOL", "20"))
DENSE_POOL = int(os.getenv("MIRACLE_DENSE_POOL", "10"))

# Framework rules added to the generation prompt for ns.py and INET.
FRAMEWORK_RULES = os.getenv("MIRACLE_FRAMEWORK_RULES", "on").strip().lower() not in {"off", "0", "false", "no"}
