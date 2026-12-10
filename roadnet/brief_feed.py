"""Deterministic feeds for briefing demos and acceptance tests.

``acceptance_scenario`` builds the headline 30 + 30 injection case:

* 12 stations x 72 scheduled shifts (864 班次), including 12 last buses and
  two stations with no observation feed;
* 16 shifts receive no partition prediction answer by the original cutoff
  (unanswered, original trip numbers preserved);
* 240 ordinary real arrival records + 30 early reports (all visible at the
  original cutoff) form the base ledger;
* 30 post-hoc supplementary reports arrive after the original cutoff and are
  handed to a revision only.

Everything derives from fixed LCG seeds, so paper-slip expectations in tests
can be recomputed independently and byte-stable.
"""
from __future__ import annotations

import math

from roadnet.briefing import ModelSnapshot
from roadnet.generate import Rng

ACCEPTANCE_SEED = 20261210 ^ 0xB1EF
DAY = 1_800_000_000                 # symbolic service day anchor (epoch s)
DAY_START_OFFSET = 5 * 3600         # first shift 05:00
DAY_END_OFFSET = 23 * 3600           # last bus 23:00
CUTOFF0 = DAY + 16 * 3600            # original 截稿 16:00
CUTOFF1 = CUTOFF0 + 5 * 3600         # revision 截稿 21:00

STATIONS = [3, 87, 156, 240, 311, 398, 455, 527, 601, 688, 742, 869]
OBS_MISSING_STATIONS = [156, 527]    # one in each feed partition
N_PER_STATION = 72
N_BASE_ARRIVALS = 240
N_EARLY = 30
N_LATE_SUPPLEMENT = 30
N_UNANSWERED = 16

# Scenario model state: the seed regression coefficients, two region weights.
_SCENARIO_COEF = (
    (1.7, -0.8, 0.5, 1.2, 3.0),
    (1.5, -0.9, 0.6, 1.1, 3.2),
)


def scenario_model() -> ModelSnapshot:
    region = {sid: (0 if i < 6 else 1) for i, sid in enumerate(STATIONS)}
    return ModelSnapshot(
        state_id="acceptance-w-v1", k=2, coef=_SCENARIO_COEF,
        region=region, sigma=0.9, source="acceptance-fixture",
    )


def _features(rng: Rng) -> tuple[float, float, float, float]:
    x0 = rng.uniform() * 10.0
    x1 = rng.uniform() * 8.0 - 2.0
    x2 = rng.gauss()
    x3 = math.log1p(rng.uniform() * 50.0)
    return (x0, x1, x2, x3)


def _uniform(rng: Rng, lo: float, hi: float) -> float:
    return lo + (hi - lo) * rng.uniform()


def acceptance_scenario(seed: int = ACCEPTANCE_SEED) -> dict:
    """Return the full deterministic acceptance fixture as JSON-ready dicts."""
    rng = Rng(seed)
    model = scenario_model()
    step = (DAY_END_OFFSET - DAY_START_OFFSET) / (N_PER_STATION - 1)

    roster = []
    for si, sid in enumerate(STATIONS):
        partition = 0 if si < 6 else 1
        obs_missing = sid in OBS_MISSING_STATIONS
        w = model.coef[model.region[sid]]
        for j in range(N_PER_STATION):
            scheduled_at = DAY + DAY_START_OFFSET + int(round(j * step))
            x = _features(rng)
            mu = (w[0] * x[0] + w[1] * x[1] + w[2] * x[2]
                  + w[3] * x[3] + w[4])
            center = _uniform(rng, -4.0, 4.0)  # planned-vs-forecast spread
            plan_min = mu - center
            roster.append({
                "trip_no": f"B{sid:03d}-{j:03d}",
                "station_id": sid,
                "scheduled_at": scheduled_at,
                "partition": partition,
                "last_bus": j == N_PER_STATION - 1,
                "obs_missing": obs_missing,
                "x": list(x),
                "plan_min": round(plan_min, 6),
            })

    by_trip = {sh["trip_no"]: sh for sh in roster}

    # Unanswered set: deterministic draw among ordinary shifts of stations
    # WITH observations; every last bus and every obs-missing-station shift
    # stays answered so the parity batch genuinely covers those edge cases.
    answerable_pool = [
        sh["trip_no"] for sh in roster
        if not sh["obs_missing"] and not sh["last_bus"]
    ]
    pick_rng = Rng(seed ^ 0xA71)
    pool = list(answerable_pool)
    unanswered: list[str] = []
    for _ in range(N_UNANSWERED):
        idx = pick_rng.randint(len(pool))
        unanswered.append(pool.pop(idx))
    unanswered_set = set(unanswered)

    prediction_messages = []
    for sh in roster:
        if sh["trip_no"] in unanswered_set:
            continue
        # Answers all land before C0; deterministic stagger per shift.
        j = int(sh["trip_no"].split("-", 1)[1])
        answered_at = CUTOFF0 - 300 - (j * 37) % 5000
        prediction_messages.append({
            "trip_no": sh["trip_no"],
            "answered_at": answered_at,
            "partition": sh["partition"],
            "seq": int(sh["trip_no"][5:]),
        })

    # Candidate shifts whose event + report lag can fit before C0.
    pre = [sh for sh in roster
           if sh["scheduled_at"] <= CUTOFF0 - 1800
           and sh["trip_no"] not in unanswered_set]
    cat_rng = Rng(seed ^ 0xC0FFEE)

    def take(pool_list: list[dict], n: int, tag: str) -> list[dict]:
        chosen = []
        remaining = list(pool_list)
        for i in range(n):
            idx = cat_rng.randint(len(remaining))
            sh = remaining.pop(idx)
            chosen.append((sh, i, tag))
        pool_list[:] = remaining
        return chosen

    work = list(pre)
    late_picks = take(work, N_LATE_SUPPLEMENT, "SUPPL")
    early_picks = take(work, N_EARLY, "EARLY")
    base_picks = take(work, N_BASE_ARRIVALS, "BASE")

    arrivals_base = []
    added_late = []

    for sh, i, _tag in early_picks:
        d_min = -_uniform(cat_rng, 2.0, 8.0)       # genuinely early arrival
        arrived_at = sh["scheduled_at"] + int(round(d_min * 60))
        lag = 30 + cat_rng.randint(270)
        arrivals_base.append({
            "trip_no": sh["trip_no"],
            "station_id": sh["station_id"],
            "arrived_at": arrived_at,
            "reported_at": arrived_at + lag,
            "report_id": f"EARLY-{i + 1:03d}",
        })

    for sh, i, _tag in base_picks:
        d_min = _uniform(cat_rng, -5.0, 14.0)
        arrived_at = sh["scheduled_at"] + int(round(d_min * 60))
        lag = 60 + cat_rng.randint(840)
        reported_at = arrived_at + lag
        if reported_at > CUTOFF0:  # pragma: no cover - guarded by margins
            reported_at = CUTOFF0 - 1
        arrivals_base.append({
            "trip_no": sh["trip_no"],
            "station_id": sh["station_id"],
            "arrived_at": arrived_at,
            "reported_at": reported_at,
            "report_id": f"BASE-{i + 1:04d}",
        })

    for sh, i, _tag in late_picks:
        d_min = _uniform(cat_rng, -3.0, 15.0)
        arrived_at = sh["scheduled_at"] + int(round(d_min * 60))
        if arrived_at > CUTOFF0 - 60:
            arrived_at = CUTOFF0 - 60
        added_late.append({
            "trip_no": sh["trip_no"],
            "station_id": sh["station_id"],
            "arrived_at": arrived_at,
            "reported_at": CUTOFF0 + 480 * (i + 1),
            "report_id": f"SUPPL-{i + 1:03d}",
        })

    return {
        "name": "acceptance-30-30",
        "seed": seed,
        "cutoff": CUTOFF0,
        "revision_cutoff": CUTOFF1,
        "stations": STATIONS,
        "obs_missing_stations": OBS_MISSING_STATIONS,
        "n_per_station": N_PER_STATION,
        "model": model.to_dict(),
        "roster": roster,
        "prediction_messages": prediction_messages,
        "arrivals_base": arrivals_base,
        "added_arrivals": added_late,
        "unanswered_trip_nos": sorted(unanswered),
        "injected": {"early_reports": N_EARLY,
                     "late_supplements": N_LATE_SUPPLEMENT,
                     "base_real": N_BASE_ARRIVALS},
    }


# ------------------------------------------------------------- big-data gen
def big_row_batches(n_shifts: int, n_stations: int = 900,
                    batch: int = 50_000, seed: int = 424242):
    """Yield batches of brief_row payload tuples (brief_id bound by store).

    Each shift yields one prediction row; the matching arrival records come
    from :func:`big_arrival_batches`.  Total prediction + arrival records is
    ``2 * n_shifts`` (default 4,000,000).  Tuple order matches
    ``brief_store._ROW_COLUMNS``.
    """
    mask = (1 << 64) - 1
    state = seed & mask

    def nxt() -> float:
        nonlocal state
        state = (state * 6364136223846793005 + 1442695040888963407) & mask
        return (state >> 11) / float(1 << 53)

    for lo in range(0, n_shifts, batch):
        hi = min(n_shifts, lo + batch)
        rows = []
        for i in range(lo, hi):
            sid = i % n_stations
            trip_no = f"B{sid:03d}-{i:07d}"
            scheduled_at = 1_800_000_000 + (i * 47) % 600_000
            last_bus = 1 if (i % 900 == 899) else 0
            obs_missing = 1 if (sid in (12, 407, 833)) else 0
            x0, x1, x2, x3 = (nxt() * 10.0, nxt() * 8.0 - 2.0,
                              nxt() * 2 - 1, nxt() * 4)
            mu = 1.7 * x0 - 0.8 * x1 + 0.5 * x2 + 1.2 * x3 + 3.0
            plan = mu + nxt() * 8.0 - 4.0
            mu_delay = mu - plan
            sigma = 0.9 * (1.5 if obs_missing else 1.0) * (1.25 if last_bus else 1.0)
            z = (mu_delay - 2.0) / sigma
            p = 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))
            p = min(1.0, max(0.0, p))
            b = 0 if p < 0.1 else 1 if p < 0.25 else 2 if p < 0.5 else 3 if p < 0.75 else 4
            # Every prediction row pairs with exactly one actual arrival
            # record (the 2M arrival_record rows give the 4M total).
            delay_s = int((nxt() * 40 - 10) * 60)
            arrived_at = scheduled_at + delay_s
            reported_at = arrived_at + 120
            is_late = 1 if delay_s > 120 else 0
            report_id = f"RPT-{i:08d}"
            rows.append((
                trip_no, sid, i % 2, scheduled_at, last_bus, obs_missing,
                x0, x1, x2, x3, plan, "valid", scheduled_at,
                mu, mu_delay, sigma, p, b,
                arrived_at, reported_at, delay_s, is_late, report_id,
            ))
        yield rows


def big_arrival_batches(n_arrivals: int, n_stations: int = 900,
                        batch: int = 50_000, seed: int = 987654):
    """Yield batches of ``arrival_record`` tuples (root_id bound by store)."""
    mask = (1 << 64) - 1
    state = seed & mask

    def nxt() -> float:
        nonlocal state
        state = (state * 6364136223846793005 + 1442695040888963407) & mask
        return (state >> 11) / float(1 << 53)

    for lo in range(0, n_arrivals, batch):
        hi = min(n_arrivals, lo + batch)
        rows = []
        for i in range(lo, hi):
            sid = i % n_stations
            trip_no = f"B{sid:03d}-{i:07d}"
            scheduled_at = 1_800_000_000 + (i * 47) % 600_000
            delay_s = int((nxt() * 40 - 10) * 60)
            arrived_at = scheduled_at + delay_s
            reported_at = arrived_at + 60 + int(nxt() * 600)
            rows.append((
                f"RPT-{i:08d}", trip_no, sid, arrived_at, reported_at,
                delay_s, 1 if delay_s > 120 else 0,
            ))
        yield rows
