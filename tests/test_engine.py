import shutil
import tempfile
import unittest

from roadnet import config as cfg
from roadnet.data_model import Dataset
from roadnet.engine import Engine
from roadnet import partition as part_mod


class EngineTestBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ds = Dataset.load()

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="roadnet_runs_")
        self.eng = Engine(self.ds, runs_dir=self.tmp)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def assert_no_leak(self, rec, eligible_total):
        self.assertEqual(rec["leaked_replicas"], 0)
        self.assertEqual(rec["missing_eligible"], 0)
        self.assertEqual(sum(rec["region_row_counts"]), eligible_total)
        self.assertEqual(rec["n_eligible"], eligible_total)


class TestDataset(EngineTestBase):
    def test_fixed_sample_shape(self):
        ds = self.ds
        self.assertEqual(ds.n_stations, cfg.N_STATIONS)
        self.assertEqual(ds.n_edges, cfg.N_EDGES)
        self.assertEqual(len(ds.holdout_ids), cfg.N_HOLDOUT)
        self.assertEqual(len(ds.blind_stations), cfg.N_BLIND)

    def test_holdout_trips_touch_blind_stations(self):
        ds = self.ds
        blind = set(ds.blind_stations)
        index = {t["id"]: t for t in ds.trips}
        for tid in ds.holdout_ids:
            self.assertTrue(any(s in blind for s in index[tid]["stations"]))

    def test_regular_trips_avoid_blind_stations(self):
        ds = self.ds
        blind = set(ds.blind_stations)
        holdout = set(ds.holdout_ids)
        for trip in ds.trips:
            if trip["id"] in holdout:
                continue
            self.assertFalse(any(s in blind for s in trip["stations"]))


class TestNoLeakage(EngineTestBase):
    def test_replicas_never_leak_and_total_stable(self):
        ds = self.ds
        flags = self.eng.eligible_flags()
        eligible = sum(flags)
        for k in (1, 2, 3, 4, 5, 8, 16):
            region = part_mod.station_regions(ds, k)
            owner = self.eng.build_owners(region, flags)
            audit = self.eng.audit(region, flags, owner)
            self.assertEqual(audit["leaked_replicas"], 0, f"k={k}")
            self.assertEqual(audit["missing_eligible"], 0, f"k={k}")
            self.assertEqual(sum(audit["per_region_rows"]), eligible, f"k={k}")
            # Cross-region replicas exist for every multi-region split.
            if k > 1:
                self.assertGreater(audit["n_cross_replicas"], 0, f"k={k}")

    def test_training_total_identical_across_k(self):
        ds = self.ds
        flags = self.eng.eligible_flags()
        eligible = sum(flags)
        totals = set()
        for k in (2, 4, 8):
            rec = self.eng.run_round(k)
            totals.add(rec["n_eligible"])
            self.assert_no_leak(rec, eligible)
        self.assertEqual(totals, {eligible})
        self.assertEqual(eligible + rec["n_excluded"], ds.n_edges)

    def test_holdout_trip_edges_absent_from_every_region(self):
        ds = self.ds
        flags = self.eng.eligible_flags()
        region = part_mod.station_regions(ds, 4)
        owner = self.eng.build_owners(region, flags)
        banned_edges = set()
        for tid in self.eng.holdout_trips:
            banned_edges.update(self.eng._trip_index[tid]["edges"])
        for e in banned_edges:
            self.assertEqual(owner[e], -1)
        # And no replica view of a banned edge is treated as trainable.
        for e, r, is_owner in part_mod.edge_views(ds, region):
            if e in banned_edges:
                self.assertFalse(is_owner and owner[e] == r)


class TestReferenceParity(EngineTestBase):
    def test_matches_isolated_reference_within_tolerance(self):
        for k in (2, 4, 8):
            rec = self.eng.run_round(k, label="ref-check")
            self.assertLessEqual(rec["ref_max_abs_diff"], cfg.REF_TOL)
            self.assertEqual(rec["region_row_counts"], rec["region_counts_ref"])

    def test_recovers_data_generating_coefficients(self):
        rec = self.eng.run_round(4)
        truth = self.ds.meta["beta"] + [self.ds.meta["intercept"]]
        for w in rec["coef"]:
            for got, want in zip(w, truth):
                self.assertAlmostEqual(got, want, delta=0.02)


class TestRoundLifecycle(EngineTestBase):
    def test_move_station_to_blind_and_replica_rearrival(self):
        ds = self.ds
        first = self.eng.run_round(4, label="before")
        region = part_mod.station_regions(ds, 4)
        # pick a training station in a populated region
        target = next(s for s in range(ds.n_stations)
                      if s not in self.eng.blind_stations)
        before_flags = self.eng.eligible_flags()
        change = self.eng.move_station_to_blind(target)
        self.assertIn(target, self.eng.blind_stations)
        self.assertTrue(change["newly_isolated_trips"])

        second = self.eng.run_round(4, label="after")
        after_flags = self.eng.eligible_flags()
        # target's own incident edges are now isolated
        for e in ds.incident_edges()[target]:
            self.assertEqual(after_flags[e], 0)
        # The eligible total shrinks exactly by the union of newly banned
        # edges: target incident edges plus edges of newly isolated trips.
        newly_banned = {e for e in range(ds.n_edges)
                        if before_flags[e] and not after_flags[e]}
        self.assertEqual(first["n_eligible"] - second["n_eligible"],
                         len(newly_banned))
        self.assert_no_leak(second, second["n_eligible"])

        # Replica re-arrival: a cross-region neighbour edge that was copied
        # into the target's region before blinding stays trainable through its
        # owner region, and its replica is simply dropped (never counted twice).
        region_after = part_mod.station_regions(ds, 4)
        owner = self.eng.build_owners(region_after, after_flags)
        seen_owners = set()
        for e, r, is_owner in part_mod.edge_views(ds, region_after):
            if not after_flags[e]:
                self.assertEqual(owner[e], -1)
                continue
            if is_owner:
                self.assertEqual(owner[e], r)
                self.assertNotIn(e, seen_owners)  # exact-once accounting
                seen_owners.add(e)
            else:
                # replica views never own a training row
                self.assertNotEqual(owner[e], r)
        self.assertEqual(len(seen_owners), second["n_eligible"])

        # sealed old round keeps the old spec
        self.assertEqual(first["spec"]["blind_stations"],
                         first["blind_stations"])
        self.assertNotIn(target, first["spec"]["blind_stations"])
        self.assertIn(target, second["spec"]["blind_stations"])
        self.assertEqual(first["holdout_trip_count"],
                         first["spec"]["holdout_trip_count"])
        self.assertGreater(second["holdout_trip_count"],
                           first["holdout_trip_count"])

    def test_evaluation_eligibility_tracks_current_blind_set(self):
        self.eng.run_round(4)
        ev = self.eng.evaluate_round(self.eng.rounds[-1])
        self.assertEqual({e["station_id"] for e in ev}, self.eng.blind_stations)
        target = next(s for s in range(self.ds.n_stations)
                      if s not in self.eng.blind_stations)
        self.eng.move_station_to_blind(target)
        self.eng.run_round(4)
        ev2 = self.eng.evaluate_round(self.eng.rounds[-1])
        self.assertIn(target, {e["station_id"] for e in ev2})


class TestManifests(EngineTestBase):
    def test_two_independent_manifests_are_leak_free(self):
        ds = self.ds
        out = tempfile.mkdtemp(prefix="roadnet_manifest_")
        try:
            v = self.eng.export_manifests(4, out)
            self.assertTrue(v["identical_row_sets"])
            self.assertTrue(v["equal_to_eligible"])
            self.assertEqual(v["banned_rows_in_either"], [])
            self.assertEqual(v["duplicate_rows"], 0)
            flags = self.eng.eligible_flags()
            self.assertEqual(v["rows_A"], sum(flags))
            self.assertEqual(v["rows_B"], sum(flags))
        finally:
            shutil.rmtree(out, ignore_errors=True)


class TestDrilldown(EngineTestBase):
    def test_reverse_lookup_identifies_isolated_entities(self):
        self.eng.run_round(4)
        sid = sorted(self.eng.blind_stations)[0]
        dd = self.eng.station_drilldown(sid)
        self.assertTrue(dd["is_blind"])
        self.assertEqual(dd["training_edges"], [])
        self.assertTrue(dd["isolated_trip_entities"])
        for ent in dd["isolated_trip_entities"]:
            self.assertIn(ent["trip_id"], self.eng.holdout_trips)
            for row in ent["rows"]:
                self.assertGreater(row["abs_error"], 0.0)
        # every reported point matches the evaluation panel
        ev = next(e for e in self.eng.evaluate_round(self.eng.rounds[-1])
                  if e["station_id"] == sid)
        n_points = sum(len(t["rows"]) for t in dd["isolated_trip_entities"])
        self.assertEqual(n_points, ev["n_points"])

    def test_actual_vs_predicted_roundtrip(self):
        self.eng.run_round(4)
        sid = sorted(self.eng.blind_stations)[1]
        dd = self.eng.station_drilldown(sid)
        for ent in dd["isolated_trip_entities"]:
            for row in ent["rows"]:
                self.assertEqual(
                    abs(row["actual"] - row["predicted"]), row["abs_error"])


class TestPerformance(EngineTestBase):
    def test_round_under_budget_on_four_threads(self):
        import time
        self.eng.run_round(4)  # warm-up (library load)
        t0 = time.perf_counter()
        rec = self.eng.run_round(4)
        self.assertLessEqual(rec["elapsed_s"], cfg.PERF_BUDGET_S)
        self.assertLess(time.perf_counter() - t0, cfg.PERF_BUDGET_S)


if __name__ == "__main__":
    unittest.main(verbosity=2)
