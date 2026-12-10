"""Arrival-prediction briefing core: cutoff snapshots, per-station inference,
out-of-order two-partition merge and tier reconciliation.

A briefing is built for one editor-chosen cutoff ``C``.  Its content is inferred
per station from a *frozen* :class:`ModelSnapshot` (the model state as of the
publication moment); the published original is immutable and is re-opened from
the stored rows, never re-inferred from the live model.

Accounting rules (all timestamps are integer epoch seconds; model durations
are minutes):

* A roster shift is **valid** when a partition prediction answer with
  ``answered_at <= C`` has arrived.  Otherwise it is **unanswered** and keeps
  its original ``trip_no``.
* An arrival report is visible at ``C`` iff ``reported_at <= C``.  Reports are
  de-duplicated by ``report_id``; several reports for one trip resolve to the
  latest one by ``(reported_at, seq)``.
* A visible arrival is **late** when
  ``arrived_at - scheduled_at > LATE_GRACE_S``.
* Delay probability is ``P(actual delay > grace)`` under a Gaussian residual
  model.  The production batch path uses a fast normal-CDF approximation; the
  independent per-station ruler uses ``math.erf``.  The acceptance bound is
  ``DELAY_PROB_TOL = 0.00025``.

The merge is order-independent: winners are selected by deterministic sort
keys, never by list position, so shuffling the two partitions' messages yields
the identical canonical snapshot.
"""
from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

from roadnet import partition as part_mod

DELAY_PROB_TOL = 0.00025
LATE_GRACE_S = 120            # 2 minutes of timetable grace before "late"
LATE_GRACE_MIN = LATE_GRACE_S / 60.0
DEFAULT_SIGMA_MIN = 0.9       # operational residual scale (minutes)
OBS_MISSING_SIGMA_FACTOR = 1.5
LAST_BUS_SIGMA_FACTOR = 1.25

# Five probability tiers (half-open; p == 1 lands in the last tier).
BIN_EDGES = (0.0, 0.10, 0.25, 0.50, 0.75, 1.0)
BIN_LABELS = (
    "T1 0-10%", "T2 10-25%", "T3 25-50%", "T4 50-75%", "T5 75-100%",
)
N_BINS = len(BIN_LABELS)

STATUS_VALID = "valid"
STATUS_UNANSWERED = "unanswered"

KERNEL_FAST = "fast-as75"
KERNEL_EXACT = "exact-erf"


# --------------------------------------------------------------------- CDF
def exact_phi(z: float) -> float:
    """Reference normal CDF via erf (the per-station ruler kernel)."""
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


# Abramowitz & Stegun 7.1.26, |error| < 7.5e-8.  Independent formula from the
# erf ruler so the 0.00025 cross-check is a real kernel-vs-kernel comparison.
_AS_B1 = 0.319381530
_AS_B2 = -0.356563782
_AS_B3 = 1.781477937
_AS_B4 = -1.821255978
_AS_B5 = 1.330274429
_AS_P = 0.2316419


def fast_phi(z: float) -> float:
    if z < 0.0:
        return 1.0 - fast_phi(-z)
    t = 1.0 / (1.0 + _AS_P * z)
    poly = ((((_AS_B5 * t + _AS_B4) * t + _AS_B3) * t + _AS_B2) * t
            + _AS_B1) * t
    phi_density = 0.3989422804014327 * math.exp(-0.5 * z * z)
    return min(1.0, max(0.0, 1.0 - phi_density * poly))


def bin_index(p: float) -> int:
    """Tier index for a delay probability; deterministic boundary rule."""
    p = min(1.0, max(0.0, float(p)))
    if p < BIN_EDGES[1]:
        return 0
    if p < BIN_EDGES[2]:
        return 1
    if p < BIN_EDGES[3]:
        return 2
    if p < BIN_EDGES[4]:
        return 3
    return 4


def bin_counts(probs: Iterable[float]) -> list[int]:
    out = [0] * N_BINS
    for p in probs:
        out[bin_index(p)] += 1
    return out


# ------------------------------------------------------------------ model
@dataclass(frozen=True)
class ModelSnapshot:
    """Frozen model state used to infer one briefing version."""

    state_id: str
    k: int
    coef: tuple[tuple[float, ...], ...]   # k rows x 5 (4 features + intercept)
    region: dict[int, int]                 # station_id -> model region
    sigma: float = DEFAULT_SIGMA_MIN
    source: str = "inline"

    def weight_for(self, station_id: int) -> tuple[float, ...]:
        r = self.region.get(int(station_id), 0)
        if r >= len(self.coef):
            r = 0
        return self.coef[r]

    def to_dict(self) -> dict[str, Any]:
        return {
            "state_id": self.state_id,
            "k": self.k,
            "coef": [[float(v) for v in row] for row in self.coef],
            "region": {str(s): int(r) for s, r in sorted(self.region.items())},
            "sigma": float(self.sigma),
            "source": self.source,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "ModelSnapshot":
        return cls(
            state_id=str(d["state_id"]),
            k=int(d["k"]),
            coef=tuple(tuple(float(v) for v in row) for row in d["coef"]),
            region={int(s): int(r) for s, r in d.get("region", {}).items()},
            sigma=float(d.get("sigma", DEFAULT_SIGMA_MIN)),
            source=str(d.get("source", "inline")),
        )

    @classmethod
    def from_round(cls, ds: Any, record: dict,
                   sigma: float = DEFAULT_SIGMA_MIN) -> "ModelSnapshot":
        """Freeze the coefficients + spatial partition of a sealed round."""
        region_arr = part_mod.station_regions(ds, int(record["k"]))
        return cls(
            state_id=f"round-{record['round_id']}-k{record['k']}",
            k=int(record["k"]),
            coef=tuple(tuple(float(v) for v in row) for row in record["coef"]),
            region={s: int(region_arr[s]) for s in range(ds.n_stations)},
            sigma=sigma,
            source=f"engine.round:{record['round_id']}",
        )


# ----------------------------------------------------------------- records
@dataclass(frozen=True)
class Shift:
    """One scheduled bus run at a station (the original 班次号 is stable)."""

    trip_no: str
    station_id: int
    scheduled_at: int                 # scheduled arrival epoch seconds
    partition: int = 0                # feed partition (0/1 in the tests)
    last_bus: bool = False            # 末班车
    obs_missing: bool = False         # station/run lacks observation data
    x: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
    plan_min: float = 10.0            # scheduled leg duration in model units

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Shift":
        return cls(
            trip_no=str(d["trip_no"]),
            station_id=int(d["station_id"]),
            scheduled_at=int(d["scheduled_at"]),
            partition=int(d.get("partition", 0)),
            last_bus=bool(d.get("last_bus", False)),
            obs_missing=bool(d.get("obs_missing", False)),
            x=tuple(float(v) for v in d.get("x", (0, 0, 0, 0))),
            plan_min=float(d.get("plan_min", 10.0)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "trip_no": self.trip_no,
            "station_id": self.station_id,
            "scheduled_at": self.scheduled_at,
            "partition": self.partition,
            "last_bus": self.last_bus,
            "obs_missing": self.obs_missing,
            "x": list(self.x),
            "plan_min": self.plan_min,
        }


@dataclass(frozen=True)
class Arrival:
    """One actual-arrival report (event time + ingestion/report time)."""

    trip_no: str
    arrived_at: int
    reported_at: int
    report_id: str
    station_id: int | None = None

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Arrival":
        return cls(
            trip_no=str(d["trip_no"]),
            arrived_at=int(d["arrived_at"]),
            reported_at=int(d["reported_at"]),
            report_id=str(d.get("report_id") or f"{d['trip_no']}@{d['reported_at']}"),
            station_id=None if d.get("station_id") is None else int(d["station_id"]),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "trip_no": self.trip_no,
            "arrived_at": self.arrived_at,
            "reported_at": self.reported_at,
            "report_id": self.report_id,
            "station_id": self.station_id,
        }


@dataclass(frozen=True)
class AnswerGate:
    """A partition worker's prediction answer becoming visible at ``answered_at``."""

    trip_no: str
    answered_at: int
    partition: int = 0
    seq: int = 0

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "AnswerGate":
        return cls(
            trip_no=str(d["trip_no"]),
            answered_at=int(d["answered_at"]),
            partition=int(d.get("partition", 0)),
            seq=int(d.get("seq", 0)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "trip_no": self.trip_no,
            "answered_at": self.answered_at,
            "partition": self.partition,
            "seq": self.seq,
        }


@dataclass(frozen=True)
class Message:
    """A partition-stream message.  ``at`` is the cutoff-visible timestamp."""

    partition: int
    kind: str                         # "roster" | "answer" | "arrival"
    at: int
    key: str                          # trip_no
    payload: dict[str, Any]
    seq: int = 0


@dataclass(frozen=True)
class Score:
    mu_leg: float
    mu_delay: float
    sigma_eff: float
    z: float
    p_delay: float
    bin: int


def score_shift(snap: ModelSnapshot, sh: Shift,
                kernel: str = KERNEL_FAST) -> Score:
    """Pure per-shift delay-probability inference from the frozen model."""
    w = snap.weight_for(sh.station_id)
    x = sh.x
    mu_leg = w[0] * x[0] + w[1] * x[1] + w[2] * x[2] + w[3] * x[3] + w[4]
    mu_delay = mu_leg - sh.plan_min
    sigma_eff = snap.sigma
    if sh.obs_missing:
        sigma_eff *= OBS_MISSING_SIGMA_FACTOR
    if sh.last_bus:
        sigma_eff *= LAST_BUS_SIGMA_FACTOR
    z = (mu_delay - LATE_GRACE_MIN) / sigma_eff
    if kernel == KERNEL_EXACT:
        p = exact_phi(z)
    elif kernel == KERNEL_FAST:
        p = fast_phi(z)
    else:
        raise ValueError(f"unknown kernel {kernel!r}")
    p = min(1.0, max(0.0, p))
    return Score(mu_leg, mu_delay, sigma_eff, z, p, bin_index(p))


def arrival_lateness_s(arrival: Arrival, shift: Shift) -> int:
    return arrival.arrived_at - shift.scheduled_at


def is_late_arrival(arrival: Arrival, shift: Shift) -> bool:
    return arrival_lateness_s(arrival, shift) > LATE_GRACE_S


# ------------------------------------------------------------- stream merge
def _winner(current: tuple[Any, ...] | None, candidate: tuple[Any, ...]) -> bool:
    """True when ``candidate`` sort key should replace ``current``.

    Keys are ``(time, seq)``; on a full tie the larger payload identity is
    irrelevant because identical keys carry the same record.  Selection by
    max key makes the merge independent of delivery order.
    """
    return current is None or candidate > current


def merge_messages(messages: Sequence[Message], cutoff: int) -> dict[str, Any]:
    """Merge two partitions' out-of-order messages at ``cutoff``.

    Returns ``roster`` (trip_no -> Shift), ``answers`` (trip_no -> AnswerGate,
    only answers visible by cutoff), ``arrivals`` (deduped visible reports,
    latest effective report per trip) and audit counters.
    """
    roster: dict[str, Shift] = {}
    roster_key: dict[str, tuple[int, int]] = {}
    answers: dict[str, AnswerGate] = {}
    answer_key: dict[str, tuple[int, int]] = {}
    reports: dict[str, Arrival] = {}          # report_id -> Arrival (dedup)
    report_key: dict[str, tuple[int, int]] = {}
    latest_by_trip: dict[str, Arrival] = {}
    latest_trip_key: dict[str, tuple[int, int, str]] = {}
    n_seen = {"roster": 0, "answer": 0, "arrival": 0}
    n_filtered = {"answer": 0, "arrival": 0}
    n_duplicate_report = 0

    for msg in messages:
        if msg.kind == "roster":
            n_seen["roster"] += 1
            sh = Shift.from_dict(msg.payload)
            key = (msg.at, msg.seq)
            if _winner(roster_key.get(msg.key), key):
                roster[msg.key] = sh
                roster_key[msg.key] = key
            continue

        if msg.at > cutoff:
            n_filtered[msg.kind] += 1
            continue

        if msg.kind == "answer":
            n_seen["answer"] += 1
            gate = AnswerGate.from_dict(msg.payload)
            key = (gate.answered_at, gate.seq or msg.seq)
            if _winner(answer_key.get(msg.key), key):
                answers[msg.key] = gate
                answer_key[msg.key] = key
            continue

        if msg.kind == "arrival":
            n_seen["arrival"] += 1
            arr = Arrival.from_dict(msg.payload)
            if arr.report_id in reports:
                n_duplicate_report += 1
                # Same report redelivered (possibly via the other partition):
                # keep the first canonical copy; payloads are identical by id.
                continue
            rkey = (arr.reported_at, msg.seq)
            reports[arr.report_id] = arr
            report_key[arr.report_id] = rkey
            tkey = (arr.reported_at, msg.seq, arr.report_id)
            if _winner(latest_trip_key.get(arr.trip_no), tkey):
                latest_by_trip[arr.trip_no] = arr
                latest_trip_key[arr.trip_no] = tkey
            continue

        raise BriefingError(f"unknown message kind {msg.kind!r}")

    return {
        "roster": roster,
        "answers": answers,
        "reports": [reports[rid] for rid in sorted(reports)],
        "arrival_by_trip": latest_by_trip,
        "counters": {
            "messages": len(messages),
            "seen": n_seen,
            "filtered_after_cutoff": n_filtered,
            "duplicate_reports": n_duplicate_report,
            "distinct_reports": len(reports),
            "trips_with_arrival": len(latest_by_trip),
        },
    }


def feed_to_messages(roster: Sequence[Shift],
                     answers: Sequence[AnswerGate] | None,
                     arrivals: Sequence[Arrival]) -> list[Message]:
    """Render the high-level feed into the partition message stream."""
    msgs: list[Message] = []
    for sh in roster:
        # Roster defines scope; its arrival into the pipeline is not gated by
        # the editorial cutoff (the timetable batch is the review universe).
        msgs.append(Message(partition=sh.partition, kind="roster",
                            at=sh.scheduled_at - 3600, key=sh.trip_no,
                            payload=sh.to_dict(), seq=0))
    for gate in answers or []:
        msgs.append(Message(partition=gate.partition, kind="answer",
                            at=gate.answered_at, key=gate.trip_no,
                            payload=gate.to_dict(), seq=gate.seq))
    for i, arr in enumerate(arrivals):
        msgs.append(Message(partition=0, kind="arrival", at=arr.reported_at,
                            key=arr.trip_no, payload=arr.to_dict(), seq=i))
    return msgs


# ----------------------------------------------------------------- snapshot
class BriefingError(RuntimeError):
    pass


def _row_dict(sh: Shift, status: str, score: Score | None,
              arr: Arrival | None) -> dict[str, Any]:
    row: dict[str, Any] = {
        "trip_no": sh.trip_no,
        "station_id": sh.station_id,
        "partition": sh.partition,
        "scheduled_at": sh.scheduled_at,
        "last_bus": sh.last_bus,
        "obs_missing": sh.obs_missing,
        "x": list(sh.x),
        "plan_min": sh.plan_min,
        "status": status,
        "answered_at": None,
        "mu_leg": None,
        "mu_delay": None,
        "sigma_eff": None,
        "p_delay": None,
        "bin": None,
        "arrived_at": None,
        "reported_at": None,
        "arrival_delay_s": None,
        "is_late": None,
        "report_id": None,
    }
    if score is not None:
        row.update({
            "mu_leg": score.mu_leg,
            "mu_delay": score.mu_delay,
            "sigma_eff": score.sigma_eff,
            "p_delay": score.p_delay,
            "bin": score.bin,
        })
    if arr is not None:
        delay_s = arrival_lateness_s(arr, sh)
        row.update({
            "arrived_at": arr.arrived_at,
            "reported_at": arr.reported_at,
            "arrival_delay_s": delay_s,
            "is_late": delay_s > LATE_GRACE_S,
            "report_id": arr.report_id,
        })
    return row


def build_snapshot(*, cutoff: int, model: ModelSnapshot,
                   roster: Sequence[Shift],
                   answers: Sequence[AnswerGate] | None = None,
                   arrivals: Sequence[Arrival] = (),
                   kernel: str = KERNEL_FAST,
                   run_ruler: bool = True,
                   title: str = "") -> dict[str, Any]:
    """Build the immutable per-station briefing snapshot at ``cutoff``."""
    roster_list = list(roster)
    if answers is None:
        # Full-answer mode: the service-side inference has answered every
        # roster run at/before the cutoff.
        answers = [AnswerGate(trip_no=sh.trip_no, answered_at=int(cutoff),
                              partition=sh.partition)
                   for sh in roster_list]

    merged = merge_messages(feed_to_messages(roster_list, answers, arrivals),
                            int(cutoff))
    roster_map = merged["roster"]
    answer_map = merged["answers"]
    arrival_by_trip = merged["arrival_by_trip"]
    reports = merged["reports"]

    stations: dict[int, dict[str, Any]] = {}

    def station_brief(sid: int) -> dict[str, Any]:
        if sid not in stations:
            stations[sid] = {
                "station_id": sid,
                "n_scheduled": 0,
                "n_valid": 0,
                "n_unanswered": 0,
                "n_actual": 0,
                "n_late": 0,
                "n_early": 0,
                "bins": [0] * N_BINS,
                "unanswered": [],
                "rows": [],
            }
        return stations[sid]

    max_diff = 0.0
    n_compared = 0
    ruler_rows: list[tuple[Shift, float]] = []

    # Stable order: station id, then original trip number.
    for sh in sorted(roster_list, key=lambda s: (s.station_id, s.trip_no)):
        sb = station_brief(sh.station_id)
        sb["n_scheduled"] += 1
        arr = arrival_by_trip.get(sh.trip_no)
        gate = answer_map.get(sh.trip_no)
        if gate is None or sh.trip_no not in roster_map:
            sb["n_unanswered"] += 1
            sb["unanswered"].append(sh.trip_no)
            sb["rows"].append(_row_dict(sh, STATUS_UNANSWERED, None, arr))
            continue

        score = score_shift(model, sh, kernel=kernel)
        sb["n_valid"] += 1
        sb["bins"][score.bin] += 1
        n_compared += 1
        if run_ruler:
            exact = score_shift(model, sh, kernel=KERNEL_EXACT).p_delay
            max_diff = max(max_diff, abs(exact - score.p_delay))
            ruler_rows.append((sh, exact))
        if arr is not None:
            sb["n_actual"] += 1
            delay_s = arrival_lateness_s(arr, sh)
            if delay_s > LATE_GRACE_S:
                sb["n_late"] += 1
            elif delay_s < 0:
                sb["n_early"] += 1
        sb["rows"].append(_row_dict(sh, STATUS_VALID, score, arr))

    # Reports attributed to stations even when their trip is missing from the
    # roster are surfaced as orphan audit counters (never silently dropped).
    roster_trip_station = {sh.trip_no: sh.station_id for sh in roster_list}
    orphan_reports = [
        {"report_id": a.report_id, "trip_no": a.trip_no}
        for a in reports if a.trip_no not in roster_trip_station
    ]
    station_list = [stations[s] for s in sorted(stations)]

    bins_total = [0] * N_BINS
    totals = {"scheduled": 0, "valid": 0, "unanswered": 0,
              "actual": 0, "late": 0, "early": 0,
              "reports": len(reports)}
    for sb in station_list:
        totals["scheduled"] += sb["n_scheduled"]
        totals["valid"] += sb["n_valid"]
        totals["unanswered"] += sb["n_unanswered"]
        totals["actual"] += sb["n_actual"]
        totals["late"] += sb["n_late"]
        totals["early"] += sb["n_early"]
        for i in range(N_BINS):
            bins_total[i] += sb["bins"][i]

    reconcile_ok = all(
        sum(sb["bins"]) == sb["n_valid"]
        and len(sb["unanswered"]) == sb["n_unanswered"]
        and sb["n_valid"] + sb["n_unanswered"] == sb["n_scheduled"]
        for sb in station_list
    )
    reconcile_ok = reconcile_ok and bins_total == bin_counts(
        r["p_delay"] for sb in station_list for r in sb["rows"]
        if r["status"] == STATUS_VALID)

    audit = {
        "ruler": "per-station-independent-exact-erf",
        "batch_kernel": kernel,
        "tolerance": DELAY_PROB_TOL,
        "n_compared": n_compared,
        "max_prob_diff": max_diff,
        "tol_ok": max_diff <= DELAY_PROB_TOL,
        "reconcile_ok": reconcile_ok,
        "orphan_reports": orphan_reports,
        "merge_counters": merged["counters"],
    }

    snapshot = {
        "schema": "roadnet.briefing/1",
        "title": title,
        "cutoff": int(cutoff),
        "model_state": model.to_dict(),
        "bin_edges": list(BIN_EDGES),
        "bin_labels": list(BIN_LABELS),
        "stations": station_list,
        "bins_total": bins_total,
        "totals": totals,
        "audit": audit,
    }
    snapshot["content_sha256"] = canonical_hash(snapshot)
    return snapshot


def cross_check_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Re-run the independent per-station ruler over a stored snapshot.

    Uses the frozen model state embedded in the brief, so a re-check years
    later audits exactly what was published.
    """
    model = ModelSnapshot.from_dict(snapshot["model_state"])
    max_diff = 0.0
    n = 0
    per_station: dict[int, float] = {}
    for sb in snapshot["stations"]:
        sid = sb["station_id"]
        station_max = 0.0
        for row in sb["rows"]:
            if row["status"] != STATUS_VALID:
                continue
            sh = Shift(
                trip_no=row["trip_no"], station_id=sid,
                scheduled_at=row["scheduled_at"], partition=row["partition"],
                last_bus=row["last_bus"], obs_missing=row["obs_missing"],
                x=tuple(row["x"]), plan_min=row["plan_min"],
            )
            exact = score_shift(model, sh, kernel=KERNEL_EXACT).p_delay
            diff = abs(exact - float(row["p_delay"]))
            max_diff = max(max_diff, diff)
            station_max = max(station_max, diff)
            n += 1
        per_station[sid] = station_max
    return {
        "n_compared": n,
        "max_prob_diff": max_diff,
        "per_station_max_diff": {str(s): d for s, d in sorted(per_station.items())},
        "tolerance": DELAY_PROB_TOL,
        "tol_ok": max_diff <= DELAY_PROB_TOL,
    }


# --------------------------------------------------------------- paper ledger
def paper_slip_counts(roster: Sequence[Shift],
                      visible_answer_trips: set[str],
                      arrivals: Sequence[Arrival],
                      cutoff: int) -> dict[int, dict[str, int]]:
    """Independent-style paper-slip ledger.

    Kept as a small, obviously-correct reference accounting path (the acceptance
    tests re-implement the same rules inline as a second opinion).
    """
    by_trip = {sh.trip_no: sh for sh in roster}
    latest: dict[str, Arrival] = {}
    seen_reports: set[str] = set()
    for a in arrivals:
        if a.reported_at > cutoff or a.report_id in seen_reports:
            continue
        seen_reports.add(a.report_id)
        cur = latest.get(a.trip_no)
        if cur is None or (a.reported_at, a.report_id) > (cur.reported_at, cur.report_id):
            latest[a.trip_no] = a
    out: dict[int, dict[str, int]] = {}
    for sh in roster:
        c = out.setdefault(sh.station_id, {
            "n_scheduled": 0, "n_valid": 0, "n_unanswered": 0,
            "n_actual": 0, "n_late": 0, "n_early": 0})
        c["n_scheduled"] += 1
        if sh.trip_no in visible_answer_trips:
            c["n_valid"] += 1
        else:
            c["n_unanswered"] += 1
        arr = latest.get(sh.trip_no)
        if arr is not None:
            c["n_actual"] += 1
            d = arr.arrived_at - sh.scheduled_at
            if d > LATE_GRACE_S:
                c["n_late"] += 1
            elif d < 0:
                c["n_early"] += 1
    return out


# -------------------------------------------------------------- hashing/io
def _canonical_payload(snapshot: dict[str, Any]) -> str:
    """Stable JSON of the content that defines a version (no hash field)."""
    payload = {
        "schema": snapshot["schema"],
        "cutoff": snapshot["cutoff"],
        "model_state": snapshot["model_state"],
        "bins_total": snapshot["bins_total"],
        "totals": snapshot["totals"],
        "stations": [
            {
                "station_id": sb["station_id"],
                "n_scheduled": sb["n_scheduled"],
                "n_valid": sb["n_valid"],
                "n_unanswered": sb["n_unanswered"],
                "n_actual": sb["n_actual"],
                "n_late": sb["n_late"],
                "n_early": sb["n_early"],
                "bins": sb["bins"],
                "unanswered": sb["unanswered"],
                "rows": sb["rows"],
            }
            for sb in snapshot["stations"]
        ],
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False)


def canonical_hash(snapshot: dict[str, Any]) -> str:
    return hashlib.sha256(_canonical_payload(snapshot).encode("utf-8")).hexdigest()


def canonical_json(snapshot: dict[str, Any]) -> str:
    """Full stable JSON of a snapshot including its content hash."""
    return json.dumps(snapshot, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False)


def snapshot_from_json(text: str) -> dict[str, Any]:
    return json.loads(text)
