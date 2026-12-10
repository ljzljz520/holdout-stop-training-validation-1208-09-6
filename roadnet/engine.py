"""Round engine: eligibility, leakage audit, sealed rounds and drill-down.

Isolation rules (both holdout semantics are enforced simultaneously):
  * trip rule  - every edge belonging to a holdout trip entity is ineligible;
  * station rule - every edge incident to a blind station is ineligible,
    including every cross-region replica view in the adjacent region.

An edge contributes to training only through its owner-region view, so the
union of per-region training rows equals the eligible edge set exactly once.
"""
from __future__ import annotations

import array
import json
import os
import time

from roadnet import config as cfg
from roadnet.data_model import Dataset
from roadnet import partition as part_mod
from roadnet import trainer


class RoundError(RuntimeError):
    pass


class Engine:
    def __init__(self, ds: Dataset, runs_dir: str = cfg.RUNS_DIR):
        self.ds = ds
        self.runs_dir = runs_dir
        os.makedirs(runs_dir, exist_ok=True)
        self.blind_stations = set(ds.blind_stations)
        # Holdout trip entities for the current blind configuration.
        self.holdout_trips = set(ds.holdout_ids)
        self.rounds: list[dict] = []
        self._trip_index = {t["id"]: t for t in ds.trips}
        self._edge_trips: list[list[str]] | None = None
        self._load_state()

    # ------------------------------------------------------------------ state
    def _state_path(self):
        return os.path.join(self.runs_dir, "state.json")

    def _load_state(self):
        path = self._state_path()
        if os.path.exists(path):
            with open(path, encoding="utf-8") as fh:
                state = json.load(fh)
            self.blind_stations = set(state["blind_stations"])
            self.holdout_trips = set(state["holdout_trips"])
            for name in sorted(
                f for f in os.listdir(self.runs_dir)
                if f.startswith("round_") and f.endswith(".json")
            ):
                with open(os.path.join(self.runs_dir, name), encoding="utf-8") as fh:
                    self.rounds.append(json.load(fh))
            self.rounds.sort(key=lambda r: r["round_id"])

    def save_state(self):
        with open(self._state_path(), "w", encoding="utf-8") as fh:
            json.dump({
                "blind_stations": sorted(self.blind_stations),
                "holdout_trips": sorted(self.holdout_trips),
            }, fh, indent=2)

    # ------------------------------------------------------------- eligibility
    def edge_trip_owners(self) -> list[list[str]]:
        """edge row -> list of trip entity ids that traverse it (cached)."""
        if self._edge_trips is None:
            owners = [[] for _ in range(self.ds.n_edges)]
            for trip in self.ds.trips:
                for e in trip["edges"]:
                    owners[e].append(trip["id"])
            self._edge_trips = owners
        return self._edge_trips

    def eligible_flags(self):
        """Boolean eligibility per edge under the current configuration."""
        ds = self.ds
        blind = self.blind_stations
        holdout_edges = bytearray(ds.n_edges)
        for tid in self.holdout_trips:
            for e in self._trip_index[tid]["edges"]:
                holdout_edges[e] = 1
        flags = bytearray(ds.n_edges)
        src, dst = ds.edge_src, ds.edge_dst
        for e in range(ds.n_edges):
            if holdout_edges[e]:
                continue
            if src[e] in blind or dst[e] in blind:
                continue
            flags[e] = 1
        return flags

    def build_owners(self, region: array.array, flags: bytearray) -> array.array:
        """Owner region per edge; -1 for ineligible edges and replica views."""
        owner = array.array("i", [-1]) * self.ds.n_edges
        for e, _r, is_owner in part_mod.edge_views(self.ds, region):
            if is_owner and flags[e]:
                owner[e] = part_owner_region(self.ds, region, e)
        return owner

    # ----------------------------------------------------------------- rounds
    def run_round(self, k: int, label: str = "") -> dict:
        ds = self.ds
        t0 = time.perf_counter()
        region = part_mod.station_regions(ds, k)
        flags = self.eligible_flags()
        owner = self.build_owners(region, flags)

        # Independent reference pipeline: rebuild eligibility from scratch
        # (separate code path) and fit on the same owner semantics.
        ref_flags = self._reference_eligible()
        ref_owner = array.array("i", [-1]) * ds.n_edges
        for e in range(ds.n_edges):
            if ref_flags[e]:
                ref_owner[e] = part_owner_region(ds, region, e)

        coef, counts = trainer.fit(owner, ds.X, ds.y, k)
        ref_coef, ref_counts = trainer.fit(ref_owner, ds.X, ds.y, k)
        max_diff = max(
            abs(coef[r][j] - ref_coef[r][j])
            for r in range(k) for j in range(5)
        )
        elapsed = time.perf_counter() - t0

        audit = self.audit(region, flags, owner)
        if audit["leaked_replicas"] or audit["missing_eligible"]:
            raise RoundError(f"leakage audit failed: {audit}")
        if sum(counts) != sum(flags):
            raise RoundError("training row total differs from eligible total")
        if max_diff > cfg.REF_TOL:
            raise RoundError(
                f"reference mismatch {max_diff:.6f} > {cfg.REF_TOL}")

        round_id = (self.rounds[-1]["round_id"] + 1) if self.rounds else 1
        record = {
            "round_id": round_id,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "k": k,
            "label": label,
            "blind_stations": sorted(self.blind_stations),
            "holdout_trip_count": len(self.holdout_trips),
            "n_edges": ds.n_edges,
            "n_eligible": sum(flags),
            "n_excluded": ds.n_edges - sum(flags),
            "region_row_counts": counts,
            "region_counts_ref": ref_counts,
            "coef": coef,
            "ref_coef": ref_coef,
            "ref_max_abs_diff": max_diff,
            "n_region_views": audit["n_region_views"],
            "n_cross_replicas": audit["n_cross_replicas"],
            "leaked_replicas": audit["leaked_replicas"],
            "missing_eligible": audit["missing_eligible"],
            "elapsed_s": elapsed,
            "sealed": True,
            "spec": {
                "blind_stations": sorted(self.blind_stations),
                "holdout_trip_count": len(self.holdout_trips),
            },
        }
        path = os.path.join(self.runs_dir, f"round_{round_id:04d}.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(record, fh, indent=2)
        self.rounds.append(record)
        self.save_state()
        return record

    def _reference_eligible(self) -> bytearray:
        """Independent re-derivation: set algebra on raw entities, no reuse
        of the primary flags array."""
        ds = self.ds
        blind_edges = set()
        inc = ds.incident_edges()
        for s in self.blind_stations:
            blind_edges.update(inc[s])
        trip_edges = set()
        for tid in self.holdout_trips:
            trip_edges.update(self._trip_index[tid]["edges"])
        banned = blind_edges | trip_edges
        flags = bytearray(ds.n_edges)
        for e in range(ds.n_edges):
            if e not in banned:
                flags[e] = 1
        return flags

    # ------------------------------------------------------------------ audit
    def audit(self, region, flags, owner):
        ds = self.ds
        n_views = 0
        n_cross = 0
        leaked = 0
        per_region_rows = [0] * (max(region) + 1)
        for e, r, is_owner in part_mod.edge_views(ds, region):
            n_views += 1
            if not is_owner:
                n_cross += 1
            if not flags[e]:
                # Ineligible edge: no region view may carry an owner slot.
                if is_owner and owner[e] == r:
                    leaked += 1
            elif is_owner and owner[e] == r:
                per_region_rows[r] += 1
        missing = sum(flags) - sum(per_region_rows)
        return {
            "n_region_views": n_views,
            "n_cross_replicas": n_cross,
            "leaked_replicas": leaked,
            "missing_eligible": missing,
            "per_region_rows": per_region_rows,
        }

    # ------------------------------------------------------- blind-set changes
    def move_station_to_blind(self, station_id: int):
        if station_id in self.blind_stations:
            raise RoundError(f"station {station_id} is already blind")
        self.blind_stations.add(station_id)
        # Holdout entities = trips touching any blind station; newly isolated
        # trips become holdout even when they were previously training trips.
        inc_trips = self._trips_via_station(station_id)
        self.holdout_trips.update(inc_trips)
        self.save_state()
        return {
            "blind_stations": sorted(self.blind_stations),
            "newly_isolated_trips": sorted(inc_trips),
        }

    def set_blind_stations(self, station_ids):
        self.blind_stations = set(station_ids)
        touching = set()
        for s in self.blind_stations:
            touching.update(self._trips_via_station(s))
        self.holdout_trips = touching
        self.save_state()

    def _trips_via_station(self, station_id: int) -> set[str]:
        out = set()
        for trip in self.ds.trips:
            if station_id in trip["stations"]:
                out.add(trip["id"])
        return out

    # ------------------------------------------------------------- manifests
    def export_manifests(self, k: int, out_dir: str):
        """Two independently generated, leak-free training manifests.

        manifest A streams region views and keeps owner views of eligible rows;
        manifest B enumerates eligible edges first and assigns each owner once.
        Both must list the identical row set and no banned edge.
        """
        os.makedirs(out_dir, exist_ok=True)
        ds = self.ds
        region = part_mod.station_regions(ds, k)
        flags = self.eligible_flags()

        path_a = os.path.join(out_dir, "manifest_A.jsonl")
        path_b = os.path.join(out_dir, "manifest_B.jsonl")

        rows_a: list[tuple[int, int]] = []
        with open(path_a, "w", encoding="utf-8") as fh:
            for e, r, is_owner in part_mod.edge_views(ds, region):
                if is_owner and flags[e]:
                    rows_a.append((e, r))
                    fh.write(json.dumps({"edge_id": int(ds.edge_ids[e]),
                                         "region": r}) + "\n")
        rows_b: list[tuple[int, int]] = []
        with open(path_b, "w", encoding="utf-8") as fh:
            for e in range(ds.n_edges):
                if flags[e]:
                    r = part_owner_region(ds, region, e)
                    rows_b.append((e, r))
                    fh.write(json.dumps({"edge_id": int(ds.edge_ids[e]),
                                         "region": r}) + "\n")

        set_a = {e for e, _ in rows_a}
        set_b = {e for e, _ in rows_b}
        eligible = {e for e in range(ds.n_edges) if flags[e]}
        banned = (eligible ^ set_a) | (eligible ^ set_b)
        verification = {
            "k": k,
            "rows_A": len(rows_a),
            "rows_B": len(rows_b),
            "identical_row_sets": set_a == set_b,
            "equal_to_eligible": set_a == eligible and set_b == eligible,
            "banned_rows_in_either": sorted(banned),
            "duplicate_rows": len(rows_a) - len(set_a),
        }
        with open(os.path.join(out_dir, "manifest_verify.json"), "w",
                  encoding="utf-8") as fh:
            json.dump(verification, fh, indent=2)
        return verification

    # ------------------------------------------------------------ evaluation
    def evaluate_round(self, record: dict):
        """Per blind-station actual vs predicted values with provenance."""
        ds = self.ds
        k = record["k"]
        region = part_mod.station_regions(ds, k)
        coef = record["coef"]
        trip_index = self._trip_index
        result = []
        for s in sorted(self.blind_stations):
            r = int(region[s])
            w = coef[r]
            actuals, preds, trip_refs = [], [], []
            for tid in sorted(self.holdout_trips):
                trip = trip_index[tid]
                if s not in trip["stations"]:
                    continue
                for e in trip["edges"]:
                    if ds.edge_src[e] != s:
                        continue
                    x = ds.X
                    p = (w[0] * x[4 * e] + w[1] * x[4 * e + 1]
                         + w[2] * x[4 * e + 2] + w[3] * x[4 * e + 3] + w[4])
                    actuals.append(ds.y[e])
                    preds.append(p)
                    trip_refs.append({
                        "trip_id": tid,
                        "edge_id": int(ds.edge_ids[e]),
                        "actual": ds.y[e],
                        "predicted": p,
                        "abs_error": abs(ds.y[e] - p),
                    })
            mae = (sum(abs(a - p) for a, p in zip(actuals, preds)) / len(actuals)
                   if actuals else None)
            result.append({
                "station_id": s,
                "lon": ds.lon[s],
                "lat": ds.lat[s],
                "region": r,
                "n_points": len(actuals),
                "mae": mae,
                "points": trip_refs,
            })
        return result

    def station_drilldown(self, station_id: int, round_id: int | None = None):
        """Reverse lookup: which isolated entities back this blind station."""
        record = self._round(round_id)
        ds = self.ds
        region = part_mod.station_regions(ds, record["k"])
        coef = record["coef"]
        r = int(region[station_id])
        w = coef[r]
        entities = []
        train_provenance = []
        for tid in sorted(self.holdout_trips):
            trip = self._trip_index[tid]
            if station_id not in trip["stations"]:
                continue
            rows = []
            for e in trip["edges"]:
                if ds.edge_src[e] != station_id:
                    continue
                x = ds.X
                p = (w[0] * x[4 * e] + w[1] * x[4 * e + 1]
                     + w[2] * x[4 * e + 2] + w[3] * x[4 * e + 3] + w[4])
                rows.append({
                    "edge_id": int(ds.edge_ids[e]),
                    "dst_station": int(ds.edge_dst[e]),
                    "actual": ds.y[e],
                    "predicted": p,
                    "abs_error": abs(ds.y[e] - p),
                })
            entities.append({"trip_id": tid, "rows": rows})
        # Training evidence: eligible edges incident to this station that fed
        # the region model (empty when the station itself is blind).
        flags = self.eligible_flags()
        for e in ds.incident_edges()[station_id]:
            if flags[e]:
                train_provenance.append({
                    "edge_id": int(ds.edge_ids[e]),
                    "owner_region": part_owner_region(ds, region, e),
                    "trip_entities": self.edge_trip_owners()[e],
                })
        return {
            "round_id": record["round_id"],
            "station_id": station_id,
            "region": r,
            "is_blind": station_id in self.blind_stations,
            "isolated_trip_entities": entities,
            "training_edges": train_provenance,
            "sealed_spec": record["spec"],
        }

    def _round(self, round_id: int | None) -> dict:
        if not self.rounds:
            raise RoundError("no sealed rounds")
        if round_id is None:
            return self.rounds[-1]
        for rec in self.rounds:
            if rec["round_id"] == round_id:
                return rec
        raise RoundError(f"round {round_id} not found")


def part_owner_region(ds: Dataset, region: array.array, e: int) -> int:
    r1, r2 = region[ds.edge_src[e]], region[ds.edge_dst[e]]
    return min(r1, r2)
