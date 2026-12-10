"""Training kernel: per-region OLS with exact-once row accounting.

Owners: int32 array of length n_edges. owner[e] is the unique training region
for eligible edge e, or -1 when the edge is ineligible (blind-station / holdout
trip). Replica views are never owners, so no cross-region replica can leak in
and no eligible edge is double counted or dropped.
"""
from __future__ import annotations

import array
import ctypes
import os
import subprocess
import threading

from roadnet import config as cfg

_lock = threading.Lock()
_lib = None
_load_failed = False


def _build_lib() -> str:
    subprocess.run(
        ["g++", "-O3", "-std=c++17", "-fPIC", "-shared",
         "-pthread", cfg.NATIVE_SRC, "-o", cfg.LIB_PATH],
        check=True, capture_output=True,
    )
    return cfg.LIB_PATH


def _get_lib():
    global _lib, _load_failed
    with _lock:
        if _lib is not None or _load_failed:
            return _lib
        try:
            if not os.path.exists(cfg.LIB_PATH):
                _build_lib()
            lib = ctypes.CDLL(cfg.LIB_PATH)
            lib.fit_regions.argtypes = [
                ctypes.c_int64, ctypes.c_int,
                ctypes.POINTER(ctypes.c_int32),
                ctypes.POINTER(ctypes.c_double),
                ctypes.POINTER(ctypes.c_double),
                ctypes.c_int,
                ctypes.POINTER(ctypes.c_double),
                ctypes.POINTER(ctypes.c_int64),
            ]
            lib.fit_regions.restype = ctypes.c_int
            _lib = lib
        except (OSError, subprocess.CalledProcessError):
            _load_failed = True
        return _lib


def fit(owner: array.array, X: array.array, y: array.array,
        k: int, nthreads: int = cfg.N_THREADS):
    """Return (coef[k][5], counts[k]) OLS coefficients and row counts."""
    n = len(owner)
    lib = _get_lib()
    coef = array.array("d", [0.0]) * (5 * k)
    counts = array.array("q", [0]) * k
    if lib:
        rc = lib.fit_regions(
            ctypes.c_int64(n), ctypes.c_int(k),
            (ctypes.c_int32 * n).from_buffer(owner),
            (ctypes.c_double * (4 * n)).from_buffer(X),
            (ctypes.c_double * n).from_buffer(y),
            ctypes.c_int(nthreads),
            (ctypes.c_double * (5 * k)).from_buffer(coef),
            (ctypes.c_int64 * k).from_buffer(counts),
        )
        if rc == 0:
            return [[coef[5 * r + j] for j in range(5)] for r in range(k)], list(counts)
    return _fit_python(owner, X, y, k)


def _fit_python(owner, X, y, k):
    mats = [[[0.0] * 5 for _ in range(5)] for _ in range(k)]
    rhs = [[0.0] * 5 for _ in range(k)]
    counts = [0] * k
    for e in range(len(owner)):
        r = owner[e]
        if r < 0:
            continue
        counts[r] += 1
        xv = [X[4 * e], X[4 * e + 1], X[4 * e + 2], X[4 * e + 3], 1.0]
        A, b = mats[r], rhs[r]
        for i in range(5):
            xi = xv[i]
            for j in range(i, 5):
                A[i][j] += xi * xv[j]
            b[i] += xi * y[e]
    out = []
    for r in range(k):
        A = mats[r]
        M = [[(A[i][j] if i <= j else A[j][i]) for j in range(5)] + [rhs[r][i]]
             for i in range(5)]
        out.append(_gauss(M))
    return out, counts


def _gauss(M):
    n = 5
    for c in range(n):
        p = max(range(c, n), key=lambda r: abs(M[r][c]))
        if abs(M[p][c]) < 1e-12:
            raise ValueError("singular normal equations")
        M[c], M[p] = M[p], M[c]
        d = M[c][c]
        M[c] = [v / d for v in M[c]]
        for r in range(n):
            if r == c:
                continue
            f = M[r][c]
            if f:
                M[r] = [a - f * b for a, b in zip(M[r], M[c])]
    return [M[i][5] for i in range(n)]
