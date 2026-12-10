"""Filesystem layout and fixed knobs."""
from __future__ import annotations

import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(ROOT, "data")
RUNS_DIR = os.path.join(ROOT, "runs")
BRIEF_DIR = os.path.join(RUNS_DIR, "briefings")
SAMPLE_DIR = os.path.join(DATA_DIR, "sample_config")
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
LIB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "libfit.so")
NATIVE_SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "native.cpp")

SEED = 20261210
N_STATIONS = 900
N_TRIPS = 60_000          # 20k each of length 4/5/6 -> exactly 300,000 edges
N_EDGES = 300_000
N_HOLDOUT = 5_000
N_BLIND = 25
K_NEIGHBORS = 6
N_FEATURES = 4
N_THREADS = 4
PERF_BUDGET_S = 1.8
REF_TOL = 1e-3

# Arrival briefing acceptance knobs.
BRIEF_PROB_TOL = 0.00025
BRIEF_BROWSE_BUDGET_S = 2.0
BRIEF_BIG_RECORDS = 4_000_000

os.makedirs(RUNS_DIR, exist_ok=True)
os.makedirs(SAMPLE_DIR, exist_ok=True)
