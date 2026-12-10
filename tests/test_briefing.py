"""Acceptance tests for the arrival-prediction briefing feature.

Covers the load-bearing clauses of the task:

* fast A&S CDF batch kernel vs the independent ``math.erf`` ruler stays well
  inside ``cfg.BRIEF_PROB_TOL`` (0.00025), including the mixed batch with
  missing-observation stations and last buses;
* two partitions' messages merged in arbitrary/shuffled order produce the
  identical canonical snapshot; unanswered shifts keep their original numbers;
* the deterministic 30-early + 30-post-hoc scenario matches an inline
  independent paper-slip ledger station by station; the original
  ``BR-0001`` is immutable, reopens by id from a fresh store and from a
  downloaded bundle, and the 30 supplements live only in revision
  ``BR-0001-R2``;
* the HTTP API exposes the whole flow plus 404/409 semantics and static assets;
* a 4,000,000-record store keeps reopen / compare / drilldown under
  ``cfg.BRIEF_BROWSE_BUDGET_S`` (2 s).  Scale is tunable with
  ``ROADNET_BRIEF_BIG_N``; the default is the full 2M+2M = 4M acceptance.
"""
from __future__ import annotations

import dataclasses
import json
import os
import random
import shutil
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from roadnet import config as cfg
from roadnet.brief_feed import (
    CUTOFF0,
    CUTOFF1,
    OBS_MISSING_STATIONS,
    acceptance_scenario,
    big_arrival_batches,
    big_row_batches,
    scenario_model,
)
from roadnet.briefing import (
    BIN_EDGES,
    DELAY_PROB_TOL,
    KERNEL_EXACT,
    Message,
    ModelSnapshot,
    AnswerGate,
    Arrival,
    Shift,
    bin_index,
    build_snapshot,
    canonical_hash,
    cross_check_snapshot,
    exact_phi,
    fast_phi,
    merge_messages,
    score_shift,
)
from roadnet.brief_store import BriefStore, BriefingService


# ------------------------------------------------------- independent ledger
def _canonical_merge_json(merged):
    def default(obj):
        if dataclasses.is_dataclass(obj):
            return dataclasses.asdict(obj)
        return str(obj)
    return json.dumps(merged, sort_keys=True, default=default)


def independent_paper_ledger(roster, answered_trips, reports, cutoff):
    """Second-opinion paper-slip ledger, written independently of briefing.py.

    Rules: a report counts iff ``reported_at <= cutoff``; same ``report_id``
    is one paper slip; for one trip the slip with the largest
    ``(reported_at, report_id)`` is the effective arrival.  Lateness uses the
    strict > 120 s grace.  Returns ``station_id -> counts`` and the expected
    unanswered trip lists.  ``roster`` is a sequence of :class:`Shift`.
    """
    latest = {}
    seen_report_ids = set()
    ordered = sorted(reports, key=lambda r: (r["reported_at"], r["report_id"]))
    for rep in ordered:
        if rep["reported_at"] > cutoff:
            continue
        if rep["report_id"] in seen_report_ids:
            continue
        seen_report_ids.add(rep["report_id"])
        latest[rep["trip_no"]] = rep

    ledger = {}
    unanswered_lists = {}
    for sh in roster:
        sid = sh.station_id
        cell = ledger.setdefault(sid, {
            "n_scheduled": 0, "n_valid": 0, "n_unanswered": 0,
            "n_actual": 0, "n_late": 0, "n_early": 0,
        })
        cell["n_scheduled"] += 1
        if sh.trip_no in answered_trips:
            cell["n_valid"] += 1
        else:
            cell["n_unanswered"] += 1
            unanswered_lists.setdefault(sid, []).append(sh.trip_no)
        rep = latest.get(sh.trip_no)
        if rep is not None:
            cell["n_actual"] += 1
            delta = rep["arrived_at"] - sh.scheduled_at
            if delta > 120:
                cell["n_late"] += 1
            elif delta < 0:
                cell["n_early"] += 1
    for sid in unanswered_lists:
        unanswered_lists[sid].sort()
    return ledger, unanswered_lists


def _req(url, body=None, raw=False, method=None):
    data = json.dumps(body).encode() if body is not None else None
    req = Request(url, data=data, method=method,
                  headers={"Content-Type": "application/json"})
    try:
        with urlopen(req, timeout=120) as resp:
            payload = resp.read()
            return resp.status, (payload if raw else json.loads(payload))
    except HTTPError as exc:
        payload = exc.read()
        return exc.code, (payload if raw else json.loads(payload))


class TestCdfKernelAndBins(unittest.TestCase):
    def test_fast_kernel_matches_erf_ruler_within_tolerance(self):
        worst = 0.0
        worst_z = None
        zs = [i * 0.01 for i in range(-600, 601)]
        zs += [0.0001, -0.0001, 3.9, -3.9, 5.0, -5.0]
        for z in zs:
            diff = abs(fast_phi(z) - exact_phi(z))
            if diff > worst:
                worst, worst_z = diff, z
        self.assertLessEqual(worst, DELAY_PROB_TOL)
        # The two independent kernels agree far tighter than the spec bound.
        self.assertLess(worst, 1e-6, f"worst={worst} at z={worst_z}")

    def test_bin_boundary_rule(self):
        self.assertEqual(bin_index(0.0), 0)
        self.assertEqual(bin_index(0.099999), 0)
        self.assertEqual(bin_index(BIN_EDGES[1]), 1)       # 0.10 inclusive
        self.assertEqual(bin_index(BIN_EDGES[2]), 2)       # 0.25
        self.assertEqual(bin_index(BIN_EDGES[3]), 3)       # 0.50
        self.assertEqual(bin_index(BIN_EDGES[4]), 4)       # 0.75
        self.assertEqual(bin_index(1.0), 4)                # p == 1 -> last bin
        self.assertEqual(bin_index(-0.5), 0)
        self.assertEqual(bin_index(1.5), 4)

    def test_mixed_edge_batch_scores_and_reconciles(self):
        model = scenario_model()
        roster = [
            Shift("M-0", 156, 1_800_000_100, partition=0, obs_missing=True,
                  x=(1.0, -1.0, 0.2, 2.0), plan_min=9.0),
            Shift("M-1", 156, 1_800_000_200, partition=0, last_bus=True,
                  obs_missing=True, x=(2.0, 0.5, -0.3, 1.0), plan_min=11.0),
            Shift("M-2", 527, 1_800_000_300, partition=1, last_bus=True,
                  x=(0.4, 1.2, 0.9, 0.3), plan_min=10.0),
            Shift("M-3", 3, 1_800_000_400, partition=1,
                  x=(1.1, -0.2, 0.0, 3.0), plan_min=10.0),
        ]
        gates = [AnswerGate("M-0", 1_799_999_000, partition=0, seq=0),
                 AnswerGate("M-1", 1_799_999_100, partition=0, seq=1),
                 AnswerGate("M-2", 1_799_999_200, partition=1, seq=0)]
        snap = build_snapshot(cutoff=1_800_000_000, model=model, roster=roster,
                              answers=gates, arrivals=())
        audit = snap["audit"]
        self.assertTrue(audit["tol_ok"], audit)
        self.assertLessEqual(audit["max_prob_diff"], DELAY_PROB_TOL)
        self.assertTrue(audit["reconcile_ok"])
        self.assertEqual(audit["n_compared"], 3)
        by_trip = {r["trip_no"]: r for sb in snap["stations"] for r in sb["rows"]}
        # The unanswered last-bus-at-normal-station keeps its original number.
        self.assertEqual(by_trip["M-3"]["status"], "unanswered")
        self.assertIsNone(by_trip["M-3"]["p_delay"])
        # Missing-observation and last-bus sigma widening actually applies.
        self.assertAlmostEqual(by_trip["M-0"]["sigma_eff"], 0.9 * 1.5, places=9)
        self.assertAlmostEqual(by_trip["M-1"]["sigma_eff"], 0.9 * 1.5 * 1.25, places=9)
        self.assertAlmostEqual(by_trip["M-2"]["sigma_eff"], 0.9 * 1.25, places=9)
        # Stored rows survive an independent re-check from the frozen model.
        recheck = cross_check_snapshot(snap)
        self.assertTrue(recheck["tol_ok"])
        self.assertLessEqual(recheck["max_prob_diff"], DELAY_PROB_TOL)


class TestTwoPartitionMergeOrder(unittest.TestCase):
    def _stream(self):
        c = 2_000_000
        roster = [
            Shift("T-A", 1, 1_999_000, partition=0, x=(1, 0, 0, 1), plan_min=10),
            Shift("T-B", 2, 1_999_100, partition=1, obs_missing=True,
                  x=(0, 0, 0, 0), plan_min=10),
            Shift("T-C", 3, 1_999_200, partition=1, last_bus=True,
                  x=(1, 1, 1, 1), plan_min=10),
            Shift("T-D", 4, 1_999_300, partition=0, x=(0, 0, 0, 0), plan_min=10),
        ]
        msgs = []
        for sh in roster:
            msgs.append(Message(sh.partition, "roster", sh.scheduled_at - 3600,
                                sh.trip_no, sh.to_dict(), 0))
        # Two competing answers for T-A from different partitions/arrival times.
        msgs += [
            Message(0, "answer", c - 5000, "T-A",
                    AnswerGate("T-A", c - 5000, 0, 1).to_dict(), 1),
            Message(1, "answer", c - 100, "T-A",
                    AnswerGate("T-A", c - 100, 1, 9).to_dict(), 9),
            Message(1, "answer", c - 500, "T-B",
                    AnswerGate("T-B", c - 500, 1, 2).to_dict(), 2),
            # After-cutoff answer for T-C must be filtered (stays unanswered).
            Message(1, "answer", c + 100, "T-C",
                    AnswerGate("T-C", c + 100, 1, 3).to_dict(), 3),
        ]
        # R1 redelivered through the other partition (same report_id).
        r1 = Arrival("T-A", c - 4000, c - 2000, "R1", station_id=1)
        msgs += [
            Message(0, "arrival", r1.reported_at, "T-A", r1.to_dict(), 0),
            Message(1, "arrival", r1.reported_at, "T-A", r1.to_dict(), 7),
            # Newer effective report for T-A (must win despite list position).
        ]
        r2 = Arrival("T-A", c - 300, c - 100, "R2", station_id=1)
        msgs.append(Message(0, "arrival", r2.reported_at, "T-A", r2.to_dict(), 2))
        r3 = Arrival("T-B", c - 600, c - 300, "R3", station_id=2)
        msgs += [
            Message(1, "arrival", r3.reported_at, "T-B", r3.to_dict(), 4),
            Message(0, "arrival", r3.reported_at, "T-B", r3.to_dict(), 8),
            # After-cutoff report filtered.
            Message(1, "arrival", c + 50, "T-C",
                    Arrival("T-C", c + 20, c + 50, "R4", station_id=3).to_dict(), 5),
        ]
        return c, roster, msgs

    def test_shuffled_streams_merge_identically(self):
        c, roster, msgs = self._stream()
        base = merge_messages(msgs, c)
        base_norm = _canonical_merge_json(base)

        self.assertEqual(base["arrival_by_trip"]["T-A"].report_id, "R2")
        self.assertEqual(base["answers"]["T-A"].answered_at, c - 100)
        self.assertEqual(set(base["answers"]), {"T-A", "T-B"})
        counters = base["counters"]
        self.assertEqual(counters["filtered_after_cutoff"],
                         {"answer": 1, "arrival": 1})
        self.assertEqual(counters["duplicate_reports"], 2)
        self.assertEqual(counters["distinct_reports"], 3)
        self.assertEqual(counters["messages"], len(msgs))

        rng = random.Random(0x5EED)
        for seed in range(8):
            shuffled = list(msgs)
            rng.shuffle(shuffled)
            merged = merge_messages(shuffled, c)
            norm = _canonical_merge_json(merged)
            self.assertEqual(norm, base_norm, f"merge differs under shuffle seed {seed}")

    def test_snapshot_hash_invariant_to_input_order(self):
        model = scenario_model()
        roster = [
            Shift(f"O-{i}", sid, 1_800_000_000 + i * 600, partition=i % 2,
                  last_bus=(i == 11), obs_missing=(sid in OBS_MISSING_STATIONS),
                  x=(i * 0.3, -i * 0.1, (i % 5) * 0.2 - 0.4, i * 0.07),
                  plan_min=9.5 + (i % 4) * 0.5)
            for i, sid in enumerate([3, 156, 527, 869] * 3)
        ]
        gates = [AnswerGate(sh.trip_no, 1_799_900_000 + i, sh.partition, i)
                 for i, sh in enumerate(roster[:-2])]
        arrivals = [
            Arrival(sh.trip_no, sh.scheduled_at + 180 + i * 30,
                    sh.scheduled_at + 600 + i, f"RP-{i:03d}", sh.station_id)
            for i, sh in enumerate(roster[::2])
        ]
        s1 = build_snapshot(cutoff=1_800_001_000, model=model, roster=roster,
                            answers=gates, arrivals=arrivals)
        rng = random.Random(1234)
        r1, r2, r3 = list(roster), list(gates), list(arrivals)
        rng.shuffle(r1); rng.shuffle(r2); rng.shuffle(r3)
        s2 = build_snapshot(cutoff=1_800_001_000, model=model, roster=r1,
                            answers=r2, arrivals=r3)
        self.assertEqual(s1["content_sha256"], s2["content_sha256"])
        self.assertEqual(
            [ (sb["station_id"], sb["n_valid"], sb["n_unanswered"], sb["bins"])
              for sb in s1["stations"] ],
            [ (sb["station_id"], sb["n_valid"], sb["n_unanswered"], sb["bins"])
              for sb in s2["stations"] ])
        self.assertTrue(s1["audit"]["tol_ok"])
        self.assertTrue(s1["audit"]["reconcile_ok"])


class TestAcceptance30Plus30(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sc = acceptance_scenario()
        cls.model = ModelSnapshot.from_dict(cls.sc["model"])
        cls.roster = [Shift.from_dict(d) for d in cls.sc["roster"]]
        cls.gates = [AnswerGate.from_dict(d)
                     for d in cls.sc["prediction_messages"]]
        cls.base_reports = [Arrival.from_dict(d)
                            for d in cls.sc["arrivals_base"]]
        cls.suppl_reports = [Arrival.from_dict(d)
                             for d in cls.sc["added_arrivals"]]
        cls.tmp = tempfile.mkdtemp(prefix="roadnet-brief-accept-", dir="/tmp")
        cls.addClassCleanup(shutil.rmtree, cls.tmp, True)
        cls.store = BriefStore(cls.tmp)
        cls.svc = BriefingService(cls.store)

    def test_fixture_shape(self):
        sc = self.sc
        self.assertEqual(len(sc["roster"]), 12 * 72)
        self.assertEqual(len(sc["arrivals_base"]), 240 + 30)
        self.assertEqual(len(sc["added_arrivals"]), 30)
        early = [a for a in sc["arrivals_base"] if a["report_id"].startswith("EARLY-")]
        suppl = [a for a in sc["added_arrivals"] if a["report_id"].startswith("SUPPL-")]
        self.assertEqual(len(early), 30)
        self.assertEqual(len(suppl), 30)
        self.assertEqual(len(sc["unanswered_trip_nos"]), 16)
        # Every supplement is ingested strictly after the original cutoff.
        self.assertTrue(all(a["reported_at"] > CUTOFF0 for a in sc["added_arrivals"]))
        self.assertTrue(all(a["reported_at"] <= CUTOFF1 for a in sc["added_arrivals"]))
        # Edge batch really contains both kinds of special stations/runs.
        obs = {sh.station_id for sh in self.roster if sh.obs_missing}
        last = {sh.station_id for sh in self.roster if sh.last_bus}
        self.assertEqual(obs, set(OBS_MISSING_STATIONS))
        self.assertEqual(len(last), 12)

    def test_original_snapshot_matches_paper_slips_exactly(self):
        answered = {g.trip_no for g in self.gates if g.answered_at <= CUTOFF0}
        self.assertEqual(len(answered), 864 - 16)
        ledger, paper_unanswered = independent_paper_ledger(
            self.roster, answered,
            [a.to_dict() for a in self.base_reports], CUTOFF0)

        snap = build_snapshot(cutoff=CUTOFF0, model=self.model,
                              roster=self.roster, answers=self.gates,
                              arrivals=self.base_reports,
                              title="验收原版")
        self.assertTrue(snap["audit"]["tol_ok"], snap["audit"])
        self.assertLessEqual(snap["audit"]["max_prob_diff"], DELAY_PROB_TOL)
        self.assertLess(snap["audit"]["max_prob_diff"], 1e-6)
        self.assertTrue(snap["audit"]["reconcile_ok"])
        self.assertEqual(snap["audit"]["n_compared"], 848)

        by_station = {sb["station_id"]: sb for sb in snap["stations"]}
        self.assertEqual(set(by_station), set(self.sc["stations"]))
        for sid, paper in ledger.items():
            sb = by_station[sid]
            for key in paper:
                self.assertEqual(sb[key], paper[key],
                                 f"station {sid} field {key}: "
                                 f"brief={sb[key]} paper={paper[key]}")
            self.assertEqual(sb["unanswered"], paper_unanswered.get(sid, []),
                             f"station {sid} unanswered trip numbers")
            self.assertEqual(sum(sb["bins"]), sb["n_valid"])
            # Tier summary must line up station by station with row bins.
            row_bins = [r["bin"] for r in sb["rows"] if r["status"] == "valid"]
            self.assertEqual(sb["bins"], [row_bins.count(i) for i in range(5)])

        totals = snap["totals"]
        self.assertEqual(totals["scheduled"], 864)
        self.assertEqual(totals["valid"], 848)
        self.assertEqual(totals["unanswered"], 16)
        paper_actual = sum(c["n_actual"] for c in ledger.values())
        paper_late = sum(c["n_late"] for c in ledger.values())
        paper_early = sum(c["n_early"] for c in ledger.values())
        self.assertEqual(totals["actual"], paper_actual)
        self.assertEqual(totals["late"], paper_late)
        self.assertEqual(totals["early"], paper_early)
        self.assertEqual(totals["actual"], 270)
        # Global tier totals are the sum of per-station bins.
        self.assertEqual(snap["bins_total"],
                         [sum(sb["bins"][i] for sb in snap["stations"])
                          for i in range(5)])
        self.assertEqual(sum(snap["bins_total"]), 848)
        recheck = cross_check_snapshot(snap)
        self.assertTrue(recheck["tol_ok"])
        self.assertLessEqual(recheck["max_prob_diff"], DELAY_PROB_TOL)
        type(self)._original_snap = snap

    def test_publish_reopen_bundle_import_and_revise(self):
        req0 = {
            "cutoff": CUTOFF0,
            "model_state": self.sc["model"],
            "title": "验收原版",
            "editor": "纸签复核员",
            "roster": self.sc["roster"],
            "prediction_messages": self.sc["prediction_messages"],
            "arrivals": self.sc["arrivals_base"],
        }
        pub = self.svc.publish_original(req0)
        bid = pub["brief"]["id"]
        self.assertEqual(bid, "BR-0001")
        sha0 = pub["brief"]["content_sha256"]
        self.assertEqual(sha0, canonical_hash(self._original_snap))
        self.assertEqual(pub["snapshot"]["content_sha256"], sha0)

        # Reopen by number through a brand-new store handle on the same file.
        store_reopen = BriefStore(self.tmp)
        view = BriefingService(store_reopen).get_view("BR-0001")
        self.assertEqual(view["brief"]["id"], "BR-0001")
        self.assertEqual(view["totals"]["valid"], 848)
        self.assertEqual(view["totals"]["unanswered"], 16)
        self.assertEqual(view["audit"]["max_prob_diff"],
                         self._original_snap["audit"]["max_prob_diff"])
        stats = {s["station_id"]: s for s in store_reopen.get_station_stats("BR-0001")}
        self.assertEqual(stats[156]["n_valid"], 72)   # obs-missing station fully answered
        self.assertEqual(stats[156]["obs_missing"], 1)
        rows_156 = store_reopen.get_rows("BR-0001", station_id=156, limit=5000)
        self.assertEqual(rows_156["total"], 72)
        self.assertTrue(all(r["obs_missing"] for r in rows_156["rows"]))
        audit = self.svc.audit("BR-0001")
        self.assertTrue(audit["tol_ok"])

        # Download a self-contained bundle and reopen it in an empty store dir.
        bundle = self.store.export_bundle("BR-0001")
        self.assertEqual(bundle["format"], "roadnet-briefing-bundle/1")
        self.assertEqual(bundle["brief"]["content_sha256"], sha0)
        self.assertEqual(len(bundle["ledger"]["arrivals"]), 270)
        self.assertEqual(len(bundle["ledger"]["gates"]), 848)
        fresh_dir = tempfile.mkdtemp(prefix="roadnet-brief-bundle-", dir="/tmp")
        self.addCleanup(shutil.rmtree, fresh_dir, True)
        store_fresh = BriefStore(fresh_dir)
        meta = store_fresh.import_bundle(bundle)
        self.assertEqual(meta["id"], "BR-0001")
        self.assertEqual(meta["content_sha256"], sha0)
        reopened = BriefingService(store_fresh).get_view("BR-0001")
        self.assertEqual(reopened["totals"], pub["snapshot"]["totals"])
        # Import is idempotent; a same-id different-content bundle is rejected.
        self.assertEqual(store_fresh.import_bundle(bundle)["content_sha256"], sha0)
        tampered = json.loads(json.dumps(bundle))
        tampered["snapshot"]["totals"]["late"] += 1
        with self.assertRaises(Exception):
            store_fresh.import_bundle(tampered)

        # ---- revision carrying exactly the 30 post-hoc supplements ----
        req1 = {
            "cutoff": CUTOFF1,
            "added_arrivals": self.sc["added_arrivals"],
            "title": "验收修订版：事后补到",
            "editor": "纸签复核员",
        }
        rev = self.svc.revise("BR-0001", req1)
        rid = rev["brief"]["id"]
        self.assertEqual(rid, "BR-0001-R2")
        self.assertEqual(rev["brief"]["kind"], "revision")
        self.assertTrue(rev["snapshot"]["audit"]["tol_ok"])
        self.assertTrue(rev["snapshot"]["audit"]["reconcile_ok"])

        # Original is byte-frozen: same sha, original rows never gained SUPPL.
        self.assertEqual(self.store.get_meta("BR-0001")["content_sha256"], sha0)
        orig_rows = self.store.get_rows("BR-0001", limit=5000)["rows"]
        orig_reports = {r["report_id"] for r in orig_rows if r["report_id"]}
        self.assertEqual(len(orig_rows), 864)
        self.assertFalse(any(r.startswith("SUPPL-") for r in orig_reports))
        self.assertEqual(len(orig_reports), 270)

        rev_rows = self.store.get_rows(rid, limit=5000)["rows"]
        rev_reports = {r["report_id"] for r in rev_rows if r["report_id"]}
        self.assertEqual(len(rev_rows), 864)
        suppl_ids = {a.report_id for a in self.suppl_reports}
        self.assertTrue(suppl_ids.issubset(rev_reports))
        self.assertEqual(len(rev_reports), 300)

        # The 16 unanswered trip numbers are preserved verbatim in both versions.
        rev_stats = {s["station_id"]: s for s in self.store.get_station_stats(rid)}
        orig_stats = {s["station_id"]: s for s in self.store.get_station_stats("BR-0001")}
        for sid, ost in orig_stats.items():
            self.assertEqual(ost["unanswered"], rev_stats[sid]["unanswered"])
            self.assertEqual(rev_stats[sid]["n_unanswered"], ost["n_unanswered"])
        self.assertEqual(
            sorted(t for s in rev_stats.values() for t in s["unanswered"]),
            self.sc["unanswered_trip_nos"])

        # Revision ledger matches the paper slips at the later cutoff.
        answered = {g.trip_no for g in self.gates}
        all_reports = [a.to_dict() for a in self.base_reports + self.suppl_reports]
        ledger1, paper_unanswered1 = independent_paper_ledger(
            self.roster, answered, all_reports, CUTOFF1)
        for sid, paper in ledger1.items():
            rs = rev_stats[sid]
            for key in ("n_scheduled", "n_valid", "n_unanswered",
                        "n_actual", "n_late", "n_early"):
                self.assertEqual(rs[key], paper[key],
                                 f"rev station {sid} {key}: {rs[key]} != {paper[key]}")
            self.assertEqual(rs["unanswered"], paper_unanswered1.get(sid, []))
        self.assertEqual(rev["snapshot"]["totals"]["actual"], 300)
        self.assertEqual(rev["snapshot"]["totals"]["unanswered"], 16)

        cmp = rev["compare"]
        self.assertEqual(cmp["a_id"], "BR-0001")
        self.assertEqual(cmp["b_id"], "BR-0001-R2")
        self.assertEqual(cmp["original_id"], "BR-0001")
        self.assertEqual(cmp["original_sha256"], sha0)
        self.assertTrue(cmp["original_immutable"])
        self.assertEqual(cmp["totals_delta"]["actual"], 30)
        # Exactly the 30 supplement shifts changed per-station actual counts.
        changed = {s["station_id"]: s for s in cmp["stations"]
                   if s["delta"]["n_actual"]}
        self.assertEqual(sum(s["delta"]["n_actual"] for s in cmp["stations"]), 30)
        self.assertEqual(len(cmp["changed_stations"]), len(changed))
        # Every changed station delta is consistent with its drilldown rows.
        for sid, cs in changed.items():
            suppl_here = [a for a in self.suppl_reports
                          if any(sh.station_id == sid and sh.trip_no == a.trip_no
                                 for sh in self.roster)]
            self.assertEqual(cs["delta"]["n_actual"], len(suppl_here))

        # Chain ordering and list API.
        chain = self.store.chain("BR-0001")
        self.assertEqual([c["id"] for c in chain], ["BR-0001", "BR-0001-R2"])
        ids = [m["id"] for m in self.store.list_meta()]
        self.assertEqual(ids, ["BR-0001", "BR-0001-R2"])


class TestHttpBriefingApi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import roadnet.server as srv
        cls.srv = srv
        cls.tmp = tempfile.mkdtemp(prefix="roadnet-brief-http-", dir="/tmp")
        cls.addClassCleanup(shutil.rmtree, cls.tmp, True)
        cls.service = BriefingService(BriefStore(cls.tmp))
        cls.old_service = srv.BRIEF_SERVICE
        srv.BRIEF_SERVICE = cls.service
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), srv.Handler)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.port}"
        cls.sc = acceptance_scenario()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.srv.BRIEF_SERVICE = cls.old_service

    def test_static_assets_serve_briefing_workbench(self):
        st, html = _req(self.base + "/", raw=True)
        self.assertEqual(st, 200)
        self.assertIn("brief-panel".encode(), html)
        st, js = _req(self.base + "/briefing.js", raw=True)
        self.assertEqual(st, 200)
        self.assertIn(b"brief-station-row", js)
        self.assertIn(b"/api/briefings/", js)

    def test_demo_scenario_endpoint(self):
        st, sc = _req(self.base + "/api/briefings/demo-scenario")
        self.assertEqual(st, 200)
        self.assertEqual(len(sc["roster"]), 864)
        self.assertEqual(sc["injected"]["early_reports"], 30)
        self.assertEqual(sc["injected"]["late_supplements"], 30)

    def test_preview_publish_open_compare_audit_download_revise_import(self):
        sc = self.sc
        body = {
            "cutoff": sc["cutoff"], "model_state": sc["model"],
            "title": "HTTP 原版", "editor": "http-tester",
            "roster": sc["roster"],
            "prediction_messages": sc["prediction_messages"],
            "arrivals": sc["arrivals_base"],
        }
        st, prev = _req(self.base + "/api/briefings/preview", body)
        self.assertEqual(st, 200, prev)
        self.assertTrue(prev["audit"]["tol_ok"])
        self.assertEqual(prev["totals"]["valid"], 848)
        self.assertEqual(prev["totals"]["unanswered"], 16)
        self.assertLessEqual(prev["audit"]["max_prob_diff"], DELAY_PROB_TOL)

        st, pub = _req(self.base + "/api/briefings/publish", body)
        self.assertEqual(st, 200, pub)
        bid = pub["brief"]["id"]
        self.assertEqual(bid, "BR-0001")

        st, listing = _req(self.base + "/api/briefings")
        self.assertEqual(st, 200)
        self.assertIn(bid, [b["id"] for b in listing["briefs"]])

        st, view = _req(self.base + f"/api/briefings/{bid}")
        self.assertEqual(st, 200, view)
        self.assertEqual(view["brief"]["id"], bid)
        self.assertEqual(len(view["stations"]), 12)
        self.assertEqual(view["totals"]["late"], pub["snapshot"]["totals"]["late"])

        st, rows = _req(self.base + f"/api/briefings/{bid}/rows?station=3&limit=100")
        self.assertEqual(st, 200)
        self.assertEqual(rows["total"], 72)
        self.assertLessEqual(len(rows["rows"]), 100)

        st, audit = _req(self.base + f"/api/briefings/{bid}/audit")
        self.assertEqual(st, 200)
        self.assertTrue(audit["tol_ok"])
        self.assertEqual(audit["n_compared"], 848)

        # No revision yet: default compare aligns the original with itself.
        st, cmp0 = _req(self.base + f"/api/briefings/{bid}/compare")
        self.assertEqual(st, 200)
        self.assertEqual(cmp0["b_id"], bid)

        rev_body = {"cutoff": sc["revision_cutoff"],
                    "added_arrivals": sc["added_arrivals"],
                    "title": "HTTP 修订", "editor": "http-tester"}
        st, rev = _req(self.base + f"/api/briefings/{bid}/revise", rev_body)
        self.assertEqual(st, 200, rev)
        rid = rev["brief"]["id"]
        self.assertEqual(rid, "BR-0001-R2")
        self.assertEqual(rev["compare"]["totals_delta"]["actual"], 30)

        st, cmp1 = _req(self.base + f"/api/briefings/{bid}/compare")
        self.assertEqual(st, 200)
        self.assertEqual(cmp1["b_id"], rid)
        self.assertEqual(cmp1["original_sha256"], pub["brief"]["content_sha256"])

        st, bundle_bytes = _req(self.base + f"/api/briefings/{bid}/download", raw=True)
        self.assertEqual(st, 200)
        bundle = json.loads(bundle_bytes)
        self.assertEqual(bundle["format"], "roadnet-briefing-bundle/1")

        # Import the downloaded original bundle into a fresh service/store.
        fresh_dir = tempfile.mkdtemp(prefix="roadnet-brief-http-import-", dir="/tmp")
        self.addCleanup(shutil.rmtree, fresh_dir, True)
        fresh_svc = BriefingService(BriefStore(fresh_dir))
        self.srv.BRIEF_SERVICE = fresh_svc
        try:
            st, meta = _req(self.base + "/api/briefings/import", bundle)
            self.assertEqual(st, 200, meta)
            self.assertEqual(meta["id"], "BR-0001")
            st, view2 = _req(self.base + "/api/briefings/BR-0001")
            self.assertEqual(st, 200, view2)
            self.assertEqual(view2["totals"]["valid"], 848)
        finally:
            self.srv.BRIEF_SERVICE = self.service

    def test_error_routes_are_404_or_409(self):
        st, missing = _req(self.base + "/api/briefings/BR-9999")
        self.assertEqual(st, 404)
        self.assertIn("不存在", missing["error"])

        st, rev_missing = _req(
            self.base + "/api/briefings/BR-9999/revise", {"cutoff": CUTOFF1})
        self.assertEqual(st, 404)

        st, bad_route = _req(self.base + "/api/briefings/BR-0001/no-such-subroute")
        self.assertEqual(st, 404)

        st, bad_bundle = _req(self.base + "/api/briefings/import",
                              {"format": "not-a-bundle"})
        self.assertEqual(st, 409)
        self.assertIn("简报原版包", bad_bundle["error"])

        st, unknown_post = _req(self.base + "/api/briefings/nope/thing", {})
        self.assertEqual(st, 404)


class TestBigDataBrowseBudget(unittest.TestCase):
    """4M records (N prediction rows + N arrival rows); browse must be < 2 s."""

    def test_four_million_records_browse_within_budget(self):
        n = int(os.environ.get("ROADNET_BRIEF_BIG_N",
                               str(cfg.BRIEF_BIG_RECORDS // 2)))
        full_scale = (n == cfg.BRIEF_BIG_RECORDS // 2)
        tmp = tempfile.mkdtemp(prefix="roadnet-brief-big-", dir="/tmp")
        self.addCleanup(shutil.rmtree, tmp, True)
        store = BriefStore(tmp)
        svc = BriefingService(store)

        orig, rev = "BR-BIG-0001", "BR-BIG-0001-R2"
        t0 = time.perf_counter()
        n_rows = store.bulk_insert_rows(orig, big_row_batches(n))
        n_arr = store.bulk_insert_arrivals(orig, big_arrival_batches(n))
        store.insert_meta(bid=orig, root_id=orig, version=1, kind="original",
                          cutoff=CUTOFF0, model=scenario_model(),
                          totals={"scheduled": n, "valid": n,
                                  "unanswered": 0, "actual": n},
                          audit={"tol_ok": True, "reconcile_ok": True},
                          content_sha256=hashlib_sha(orig))
        store.build_station_stats(orig)
        copied = store.copy_rows(orig, rev)
        store.insert_meta(bid=rev, root_id=orig, version=2, kind="revision",
                          parent_id=orig, cutoff=CUTOFF1, model=scenario_model(),
                          totals={"scheduled": n, "valid": n,
                                  "unanswered": 0, "actual": n},
                          audit={"tol_ok": True, "reconcile_ok": True},
                          content_sha256=hashlib_sha(rev))
        store.build_station_stats(rev)
        setup_s = time.perf_counter() - t0

        self.assertEqual(n_rows, n)
        self.assertEqual(n_arr, n)
        self.assertEqual(copied, n)
        self.assertEqual(store.count_table("brief_row", "WHERE brief_id=?", (orig,)), n)
        self.assertEqual(store.count_table("arrival_record", "WHERE root_id=?", (orig,)), n)
        if full_scale:
            self.assertEqual(2 * n, cfg.BRIEF_BIG_RECORDS)

        timings = {}
        t = time.perf_counter()
        view = svc.get_view(orig)
        timings["reopen_view"] = time.perf_counter() - t
        self.assertEqual(view["totals"]["scheduled"], n)
        self.assertEqual(len(view["stations"]), 900)

        # Reopen by number through a fresh store handle (downloaded-db case).
        store2 = BriefStore(tmp)
        t = time.perf_counter()
        view2 = BriefingService(store2).get_view(orig)
        timings["fresh_handle_reopen"] = time.perf_counter() - t
        self.assertEqual(view2["brief"]["id"], orig)

        t = time.perf_counter()
        cmp = store.compare(orig, rev)
        timings["compare"] = time.perf_counter() - t
        self.assertEqual(cmp["n_stations"], 900)

        t = time.perf_counter()
        page = store.get_rows(orig, station_id=12, limit=200, offset=0)
        timings["station_drilldown"] = time.perf_counter() - t
        self.assertIn(page["total"], (n // 900, n // 900 + 1))
        self.assertEqual(len(page["rows"]), 200)

        t = time.perf_counter()
        page2 = store.get_rows(orig, station_id=833, limit=200, offset=200)
        timings["drilldown_page2"] = time.perf_counter() - t
        self.assertEqual(len(page2["rows"]), 200)

        for name, dt in timings.items():
            self.assertLess(
                dt, cfg.BRIEF_BROWSE_BUDGET_S,
                f"{name} took {dt:.3f}s > {cfg.BRIEF_BROWSE_BUDGET_S}s "
                f"(n={n}, setup={setup_s:.1f}s, all={timings})")
        print(f"\n[big-brief] n={n} records={2*n} setup={setup_s:.1f}s "
              f"browse timings=" + " ".join(f"{k}={v*1000:.1f}ms"
                                            for k, v in timings.items()))


def hashlib_sha(text: str) -> str:
    import hashlib
    return hashlib.sha256(text.encode()).hexdigest()


if __name__ == "__main__":
    unittest.main(verbosity=2)
