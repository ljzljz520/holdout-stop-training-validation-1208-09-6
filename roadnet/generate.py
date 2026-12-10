"""Deterministic bundled-sample generator.

900 stations, 60,000 trips and exactly 300,000 edge rows. An edge row is one
traversal (a single trip leg); the same station pair may be traversed by many
trips, so every row has its own entity id, features and label. Exactly 5,000
trips are holdout entities touching one of 25 blind stations.
Everything derives from a fixed-seed LCG so regeneration is byte-stable.
"""
from __future__ import annotations

import json
import math
import os
import struct

from roadnet import config as cfg

MASK = (1 << 64) - 1
MULT = 6364136223846793005
INC = 1442695040888963407


class Rng:
    def __init__(self, seed: int):
        self.s = seed & MASK

    def next_u(self) -> int:
        self.s = (self.s * MULT + INC) & MASK
        return self.s

    def uniform(self) -> float:
        return (self.next_u() >> 11) / float(1 << 53)

    def randint(self, hi_exclusive: int) -> int:
        return self.next_u() % hi_exclusive

    def gauss(self) -> float:
        u = max(self.uniform(), 1e-12)
        v = self.uniform()
        return math.sqrt(-2.0 * math.log(u)) * math.cos(2.0 * math.pi * v)


def _farthest_blind(rng: Rng, coords: list[tuple[float, float]], k: int) -> list[int]:
    n = len(coords)
    first = rng.randint(n)
    chosen = [first]
    chosen_flag = [False] * n
    chosen_flag[first] = True
    min_d = [math.dist(coords[i], coords[first]) for i in range(n)]
    while len(chosen) < k:
        nxt, best = -1, -1.0
        for i in range(n):
            if not chosen_flag[i] and min_d[i] > best:
                best, nxt = min_d[i], i
        chosen.append(nxt)
        chosen_flag[nxt] = True
        cn = coords[nxt]
        for i in range(n):
            d = math.dist(coords[i], cn)
            if d < min_d[i]:
                min_d[i] = d
    return chosen


def _build_knn(coords: list[tuple[float, float]], k: int) -> list[list[int]]:
    cell = 15.0
    grid: dict[tuple[int, int], list[int]] = {}
    for i, (x, y) in enumerate(coords):
        grid.setdefault((int(x // cell), int(y // cell)), []).append(i)
    adj: list[set] = [set() for _ in coords]
    for u, cu in enumerate(coords):
        gx, gy = int(cu[0] // cell), int(cu[1] // cell)
        near: list[tuple[float, int]] = []
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for v in grid.get((gx + dx, gy + dy), ()):
                    if v != u:
                        near.append((math.dist(cu, coords[v]), v))
        near.sort()
        adj[u] = {v for _, v in near[:k]}
    for u in range(len(coords)):
        for v in list(adj[u]):
            adj[v].add(u)
    return [sorted(a) for a in adj]


def generate(data_dir: str = cfg.DATA_DIR) -> dict:
    rng = Rng(cfg.SEED)
    n = cfg.N_STATIONS

    centers = [(rng.uniform() * 90 + 5, rng.uniform() * 90 + 5) for _ in range(12)]
    coords = []
    for i in range(n):
        cx, cy = centers[i % 12]
        x = min(100.0, max(0.0, cx + rng.gauss() * 7.0))
        y = min(100.0, max(0.0, cy + rng.gauss() * 7.0))
        coords.append((x, y))

    blind = _farthest_blind(Rng(cfg.SEED ^ 0x5151), coords, cfg.N_BLIND)
    blind_set = set(blind)
    adj = _build_knn(coords, cfg.K_NEIGHBORS)

    trips: list[dict] = []
    edge_rows: list[tuple[int, int]] = []  # (src, dst), one row per traversal

    def walk(start: int, length: int, allow_blind: bool) -> list[int] | None:
        path, cur = [start], start
        for _ in range(length):
            candidates = adj[cur]
            if not allow_blind:
                candidates = [v for v in candidates if v not in blind_set]
                if not candidates or cur in blind_set:
                    return None
            cur = candidates[rng.randint(len(candidates))]
            path.append(cur)
        ids = []
        for i in range(length):
            ids.append(len(edge_rows))
            edge_rows.append((path[i], path[i + 1]))
        return ids

    # 5,000 holdout trip entities, each touching >= 1 blind station.
    holdout_ids = []
    while len(holdout_ids) < cfg.N_HOLDOUT:
        start = blind[rng.randint(len(blind))]
        length = 4 + rng.randint(3)
        edge_ids = walk(start, length, allow_blind=True)
        if edge_ids is None:
            continue
        trip_id = f"T{len(trips):06d}"
        stations = [edge_rows[e][0] for e in edge_ids] + [edge_rows[edge_ids[-1]][1]]
        trips.append({"id": trip_id, "edges": edge_ids, "stations": stations, "blind": True})
        holdout_ids.append(trip_id)

    # Regular trips never touch blind stations; fill exactly the edge budget.
    open_stations = [s for s in range(n) if s not in blind_set]
    while len(edge_rows) < cfg.N_EDGES:
        start = open_stations[rng.randint(len(open_stations))]
        remaining = cfg.N_EDGES - len(edge_rows)
        length = min(4 + rng.randint(3), remaining)
        edge_ids = walk(start, length, allow_blind=False)
        if edge_ids is None:
            continue
        trip_id = f"T{len(trips):06d}"
        stations = [edge_rows[e][0] for e in edge_ids] + [edge_rows[edge_ids[-1]][1]]
        trips.append({"id": trip_id, "edges": edge_ids, "stations": stations, "blind": False})

    n_edges = len(edge_rows)
    assert n_edges == cfg.N_EDGES, (n_edges, cfg.N_EDGES)

    beta = (1.7, -0.8, 0.5, 1.2)
    intercept = 3.0
    feat_rng = Rng(cfg.SEED ^ 0x777)
    X = [0.0] * (4 * n_edges)
    y = [0.0] * n_edges
    for e in range(n_edges):
        x0 = feat_rng.uniform() * 10.0
        x1 = feat_rng.uniform() * 8.0 - 2.0
        x2 = feat_rng.gauss()
        x3 = math.log1p(feat_rng.uniform() * 50.0)
        X[4 * e:4 * e + 4] = (x0, x1, x2, x3)
        y[e] = beta[0] * x0 + beta[1] * x1 + beta[2] * x2 + beta[3] * x3 \
            + intercept + feat_rng.gauss() * 0.1

    os.makedirs(data_dir, exist_ok=True)
    with open(os.path.join(data_dir, "stations.bin"), "wb") as fh:
        for sid, (lo, la) in enumerate(coords):
            fh.write(struct.pack("<Idd", sid, lo, la))
    with open(os.path.join(data_dir, "edges.bin"), "wb") as fh:
        for eid, (u, v) in enumerate(edge_rows):
            fh.write(struct.pack("<iii", eid, u, v))
    with open(os.path.join(data_dir, "features.bin"), "wb") as fh:
        fh.write(struct.pack(f"<{4 * n_edges}d", *X))
    with open(os.path.join(data_dir, "labels.bin"), "wb") as fh:
        fh.write(struct.pack(f"<{n_edges}d", *y))
    with open(os.path.join(data_dir, "trips.json"), "w", encoding="utf-8") as fh:
        json.dump(trips, fh, separators=(",", ":"))

    sample_dir = os.path.join(data_dir, "sample_config")
    os.makedirs(sample_dir, exist_ok=True)
    with open(os.path.join(sample_dir, "holdout.json"), "w", encoding="utf-8") as fh:
        json.dump(holdout_ids, fh, separators=(",", ":"))
    with open(os.path.join(sample_dir, "blind.json"), "w", encoding="utf-8") as fh:
        json.dump({"station_ids": blind}, fh, separators=(",", ":"))
    meta = {
        "seed": cfg.SEED,
        "n_stations": n,
        "n_edges": n_edges,
        "n_trips": len(trips),
        "n_holdout_trips": len(holdout_ids),
        "n_blind_stations": len(blind),
        "beta": list(beta),
        "intercept": intercept,
    }
    with open(os.path.join(data_dir, "meta.json"), "w", encoding="utf-8") as fh:
        json.dump(meta, fh, indent=2)
    return meta


if __name__ == "__main__":
    print(json.dumps(generate(), indent=2))
