"""Spatial partitioning and per-edge region views.

Stations are mapped onto a coarse grid, ordered by Morton (Z-order) code and
split into K contiguous, compact regions. Every edge is visible in the regions
of both endpoints; intra-region edges have one view, cross-region edges have
two replica views (one per adjacent region). The owner region is the
lower-numbered endpoint region and is the only view that contributes a row to
training, so the union over regions counts each eligible edge exactly once.
"""
from __future__ import annotations

import array

from roadnet.data_model import Dataset

GRID = 64


def _part1by1(x: int) -> int:
    x &= 0xFFFF
    x = (x | (x << 8)) & 0x00FF00FF
    x = (x | (x << 4)) & 0x0F0F0F0F
    x = (x | (x << 2)) & 0x33333333
    x = (x | (x << 1)) & 0x55555555
    return x


def morton(gx: int, gy: int) -> int:
    return _part1by1(gx) | (_part1by1(gy) << 1)


def station_regions(ds: Dataset, k: int) -> array.array:
    """Return int32 region id per station."""
    if k < 1:
        raise ValueError("k must be >= 1")
    n = ds.n_stations
    keys = []
    for s in range(n):
        gx = min(GRID - 1, int(ds.lon[s] / 100.0 * GRID))
        gy = min(GRID - 1, int(ds.lat[s] / 100.0 * GRID))
        keys.append((morton(gx, gy), s))
    keys.sort()
    region = array.array("i", [-1]) * n
    per = n / float(k)
    for idx, (_, s) in enumerate(keys):
        r = min(k - 1, int(idx / per))
        region[s] = r
    return region


def edge_views(ds: Dataset, region: array.array):
    """Yield (edge_row, region_id, is_owner) for every region view."""
    src, dst = ds.edge_src, ds.edge_dst
    for e in range(ds.n_edges):
        r1, r2 = region[src[e]], region[dst[e]]
        if r1 == r2:
            yield e, r1, True
        elif r1 < r2:
            yield e, r1, True
            yield e, r2, False
        else:
            yield e, r1, False
            yield e, r2, True
