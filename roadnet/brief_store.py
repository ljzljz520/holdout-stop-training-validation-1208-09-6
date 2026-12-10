"""Numbered, immutable briefing version store and the publish/revise service.

Storage is a single SQLite database under ``<runs>/briefings/briefings.db``:

* ``briefing``        - one row per version (original ``BR-0001``, revisions
                        ``BR-0001-R2`` ...);
* ``station_stat``    - per-station accounted counts + tier totals per version
                        (the comparison browse only touches these 900 rows);
* ``brief_row``       - one row per roster shift per version (valid prediction
                        rows and unanswered rows keeping their original 班次号);
* ``answer_gate``     - partition prediction answers accumulated per root;
* ``arrival_record``  - append-only raw arrival reports accumulated per root.

Original versions are never updated or deleted; a late dataset produces a new
revision chain row.  A self-contained JSON bundle can be downloaded and later
imported into an empty store where the original reopens under its same number.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time
from typing import Any, Iterable, Sequence

from roadnet import config as cfg
from roadnet.briefing import (
    BIN_LABELS, N_BINS, STATUS_UNANSWERED, AnswerGate, Arrival, BriefingError,
    ModelSnapshot, Shift, build_snapshot, canonical_hash, cross_check_snapshot,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS briefing (
  id TEXT PRIMARY KEY,
  root_id TEXT NOT NULL,
  version INTEGER NOT NULL,
  kind TEXT NOT NULL,
  parent_id TEXT,
  title TEXT NOT NULL DEFAULT '',
  editor TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  cutoff INTEGER NOT NULL,
  model_json TEXT NOT NULL,
  totals_json TEXT NOT NULL,
  audit_json TEXT NOT NULL,
  content_sha256 TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS station_stat (
  brief_id TEXT NOT NULL,
  station_id INTEGER NOT NULL,
  partition INTEGER NOT NULL DEFAULT 0,
  obs_missing INTEGER NOT NULL DEFAULT 0,
  n_scheduled INTEGER NOT NULL,
  n_valid INTEGER NOT NULL,
  n_unanswered INTEGER NOT NULL,
  n_actual INTEGER NOT NULL,
  n_late INTEGER NOT NULL,
  n_early INTEGER NOT NULL,
  bins_json TEXT NOT NULL,
  unanswered_json TEXT NOT NULL,
  PRIMARY KEY (brief_id, station_id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS brief_row (
  brief_id TEXT NOT NULL,
  trip_no TEXT NOT NULL,
  station_id INTEGER NOT NULL,
  partition INTEGER NOT NULL,
  scheduled_at INTEGER NOT NULL,
  last_bus INTEGER NOT NULL,
  obs_missing INTEGER NOT NULL,
  x0 REAL NOT NULL, x1 REAL NOT NULL, x2 REAL NOT NULL, x3 REAL NOT NULL,
  plan_min REAL NOT NULL,
  status TEXT NOT NULL,
  answered_at INTEGER,
  mu_leg REAL, mu_delay REAL, sigma_eff REAL, p_delay REAL, bin INTEGER,
  arrived_at INTEGER, reported_at INTEGER, arrival_delay_s INTEGER,
  is_late INTEGER, report_id TEXT,
  PRIMARY KEY (brief_id, trip_no)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_brief_row_station
  ON brief_row(brief_id, station_id);
CREATE TABLE IF NOT EXISTS answer_gate (
  root_id TEXT NOT NULL,
  trip_no TEXT NOT NULL,
  answered_at INTEGER NOT NULL,
  partition INTEGER NOT NULL DEFAULT 0,
  seq INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (root_id, trip_no)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS arrival_record (
  root_id TEXT NOT NULL,
  report_id TEXT NOT NULL,
  trip_no TEXT NOT NULL,
  station_id INTEGER,
  arrived_at INTEGER NOT NULL,
  reported_at INTEGER NOT NULL,
  delay_s INTEGER,
  is_late INTEGER,
  PRIMARY KEY (root_id, report_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_arrival_trip
  ON arrival_record(root_id, trip_no);
"""

_ROW_COLUMNS = [
    "trip_no", "station_id", "partition", "scheduled_at", "last_bus",
    "obs_missing", "x0", "x1", "x2", "x3", "plan_min", "status",
    "answered_at", "mu_leg", "mu_delay", "sigma_eff", "p_delay", "bin",
    "arrived_at", "reported_at", "arrival_delay_s", "is_late", "report_id",
]


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def _bulk_row_insert_sql() -> str:
    placeholders = ",".join(["?"] * (len(_ROW_COLUMNS) + 1))
    return ("INSERT INTO brief_row(brief_id," + ",".join(_ROW_COLUMNS)
            + f") VALUES ({placeholders})")


class BriefStore:
    def __init__(self, root_dir: str = cfg.BRIEF_DIR):
        self.root_dir = root_dir
        os.makedirs(root_dir, exist_ok=True)
        self.db_path = os.path.join(root_dir, "briefings.db")
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def _init_schema(self):
        with self._lock, self._connect() as conn:
            conn.executescript(SCHEMA)

    # ------------------------------------------------------------- meta
    def insert_meta(self, *, bid: str, root_id: str, version: int, kind: str,
                    cutoff: int, model: ModelSnapshot | dict,
                    totals: dict | None = None, audit: dict | None = None,
                    content_sha256: str = "", parent_id: str | None = None,
                    title: str = "", editor: str = "",
                    created_at: str | None = None) -> dict[str, Any]:
        model_json = (model.to_dict() if isinstance(model, ModelSnapshot)
                      else model)
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO briefing(id, root_id, version, kind, parent_id, "
                "title, editor, created_at, cutoff, model_json, totals_json, "
                "audit_json, content_sha256) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (bid, root_id, version, kind, parent_id, title, editor,
                 created_at or now_iso(), int(cutoff),
                 json.dumps(model_json, ensure_ascii=False),
                 json.dumps(totals or {}, ensure_ascii=False),
                 json.dumps(audit or {}, ensure_ascii=False),
                 content_sha256 or hashlib.sha256(bid.encode()).hexdigest()))
        return self.require_meta(bid)

    def allocate_original_id(self) -> str:
        with self._lock, self._connect() as conn:
            n = conn.execute(
                "SELECT COUNT(*) FROM briefing WHERE kind='original'").fetchone()[0]
            return f"BR-{n + 1:04d}"

    def next_revision_id(self, root_id: str) -> tuple[str, int]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(version), 1) FROM briefing WHERE root_id=?",
                (root_id,)).fetchone()
            version = int(row[0]) + 1
            return f"{root_id}-R{version}", version

    def save_version(self, snapshot: dict[str, Any], *, bid: str, root_id: str,
                     version: int, kind: str, parent_id: str | None,
                     editor: str, title: str,
                     created_at: str | None = None) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO briefing(id, root_id, version, kind, "
                "parent_id, title, editor, created_at, cutoff, model_json, "
                "totals_json, audit_json, content_sha256) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (bid, root_id, version, kind, parent_id, title, editor,
                 created_at or now_iso(), int(snapshot["cutoff"]),
                 json.dumps(snapshot["model_state"], ensure_ascii=False),
                 json.dumps(snapshot["totals"], ensure_ascii=False),
                 json.dumps(snapshot["audit"], ensure_ascii=False),
                 snapshot["content_sha256"]))
            self._write_station_stats(conn, bid, snapshot["stations"])
            self._write_rows(conn, bid, snapshot["stations"])
        return self.get_meta(bid)  # type: ignore[return-value]

    def _write_station_stats(self, conn, bid: str, stations: Sequence[dict]):
        conn.executemany(
            "INSERT OR REPLACE INTO station_stat(brief_id, station_id, "
            "partition, obs_missing, n_scheduled, n_valid, n_unanswered, "
            "n_actual, n_late, n_early, bins_json, unanswered_json) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            [(bid, sb["station_id"],
              min((r["partition"] for r in sb["rows"]), default=0),
              1 if any(r["obs_missing"] for r in sb["rows"]) else 0,
              sb["n_scheduled"], sb["n_valid"], sb["n_unanswered"],
              sb["n_actual"], sb["n_late"], sb["n_early"],
              json.dumps(sb["bins"]), json.dumps(sb["unanswered"]))
             for sb in stations])

    def _write_rows(self, conn, bid: str, stations: Sequence[dict]):
        sql = ("INSERT OR REPLACE INTO brief_row(brief_id,"
               + ",".join(_ROW_COLUMNS) + ") VALUES ("
               + ",".join(["?"] * (len(_ROW_COLUMNS) + 1)) + ")")
        batch = []
        for sb in stations:
            for r in sb["rows"]:
                batch.append((bid, r["trip_no"], r["station_id"], r["partition"],
                              r["scheduled_at"], int(r["last_bus"]),
                              int(r["obs_missing"]), *r["x"], r["plan_min"],
                              r["status"], r["answered_at"], r["mu_leg"],
                              r["mu_delay"], r["sigma_eff"], r["p_delay"],
                              r["bin"], r["arrived_at"], r["reported_at"],
                              r["arrival_delay_s"],
                              None if r["is_late"] is None else int(r["is_late"]),
                              r["report_id"]))
        conn.executemany(sql, batch)

    def save_arrivals(self, root_id: str, arrivals: Sequence[Arrival]):
        if not arrivals:
            return
        with self._lock, self._connect() as conn:
            conn.executemany(
                "INSERT OR IGNORE INTO arrival_record(root_id, report_id, "
                "trip_no, station_id, arrived_at, reported_at) "
                "VALUES (?,?,?,?,?,?)",
                [(root_id, a.report_id, a.trip_no, a.station_id,
                  a.arrived_at, a.reported_at) for a in arrivals])

    def save_gates(self, root_id: str, gates: Sequence[AnswerGate]):
        if not gates:
            return
        with self._lock, self._connect() as conn:
            conn.executemany(
                "INSERT OR REPLACE INTO answer_gate(root_id, trip_no, "
                "answered_at, partition, seq) VALUES (?,?,?,?,?)",
                [(root_id, g.trip_no, g.answered_at, g.partition, g.seq)
                 for g in gates])

    # ------------------------------------------------------------- reads
    def get_meta(self, bid: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM briefing WHERE id=?", (bid,)).fetchone()
        return dict(row) if row else None

    def require_meta(self, bid: str) -> dict[str, Any]:
        meta = self.get_meta(bid)
        if meta is None:
            raise BriefingError(f"简报编号 {bid} 不存在")
        return meta

    def resolve_root(self, bid: str) -> str:
        return self.require_meta(bid)["root_id"]

    def list_meta(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, root_id, version, kind, parent_id, title, editor, "
                "created_at, cutoff, content_sha256 FROM briefing "
                "ORDER BY rowid").fetchall()
        return [dict(r) for r in rows]

    def latest_revision(self, root_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM briefing WHERE root_id=? AND kind='revision' "
                "ORDER BY version DESC LIMIT 1", (root_id,)).fetchone()
        return dict(row) if row else None

    def chain(self, root_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, version, kind, cutoff, created_at FROM briefing "
                "WHERE root_id=? ORDER BY version", (root_id,)).fetchall()
        return [dict(r) for r in rows]

    def get_station_stats(self, bid: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM station_stat WHERE brief_id=? ORDER BY station_id",
                (bid,)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["bins"] = json.loads(d.pop("bins_json"))
            d["unanswered"] = json.loads(d.pop("unanswered_json"))
            out.append(d)
        return out

    def get_rows(self, bid: str, station_id: int | None = None,
                 limit: int = 200, offset: int = 0) -> dict[str, Any]:
        limit = max(1, min(int(limit), 5000))
        where = "brief_id=?"
        params: list[Any] = [bid]
        if station_id is not None:
            where += " AND station_id=?"
            params.append(int(station_id))
        with self._connect() as conn:
            total = conn.execute(
                f"SELECT COUNT(*) FROM brief_row WHERE {where}", params).fetchone()[0]
            rows = conn.execute(
                f"SELECT * FROM brief_row WHERE {where} "
                "ORDER BY station_id, trip_no LIMIT ? OFFSET ?",
                params + [limit, offset]).fetchall()
        return {"total": total, "limit": limit, "offset": offset,
                "rows": [self._row_to_dict(r) for r in rows]}

    @staticmethod
    def _row_to_dict(r: sqlite3.Row) -> dict[str, Any]:
        d = dict(r)
        d["x"] = [d.pop("x0"), d.pop("x1"), d.pop("x2"), d.pop("x3")]
        for k in ("last_bus", "obs_missing", "is_late"):
            if d.get(k) is not None:
                d[k] = bool(d[k]) if k in ("last_bus", "obs_missing") else d[k] == 1
        return d

    def get_roster(self, root_id: str) -> list[Shift]:
        """Reconstruct the complete roster from the root's original rows."""
        original = self.get_meta(root_id)
        if original is None:
            raise BriefingError(f"root {root_id} missing")
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM brief_row WHERE brief_id=? ORDER BY station_id, trip_no",
                (root_id,)).fetchall()
        return [self._row_to_shift(r) for r in rows]

    @staticmethod
    def _row_to_shift(r: sqlite3.Row) -> Shift:
        d = dict(r)
        return Shift(
            trip_no=d["trip_no"], station_id=d["station_id"],
            scheduled_at=d["scheduled_at"], partition=d["partition"],
            last_bus=bool(d["last_bus"]), obs_missing=bool(d["obs_missing"]),
            x=(d["x0"], d["x1"], d["x2"], d["x3"]), plan_min=d["plan_min"])

    def get_arrivals(self, root_id: str) -> list[Arrival]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM arrival_record WHERE root_id=? ORDER BY report_id",
                (root_id,)).fetchall()
        return [Arrival(report_id=r["report_id"], trip_no=r["trip_no"],
                        station_id=r["station_id"], arrived_at=r["arrived_at"],
                        reported_at=r["reported_at"]) for r in rows]

    def get_gates(self, root_id: str) -> list[AnswerGate]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM answer_gate WHERE root_id=? ORDER BY trip_no",
                (root_id,)).fetchall()
        return [AnswerGate(trip_no=r["trip_no"], answered_at=r["answered_at"],
                           partition=r["partition"], seq=r["seq"]) for r in rows]

    def get_full_snapshot(self, bid: str) -> dict[str, Any]:
        meta = self.require_meta(bid)
        stats = self.get_station_stats(bid)
        stations = []
        for sb in stats:
            rows = self.get_rows(bid, station_id=sb["station_id"],
                                 limit=5000, offset=0)["rows"]
            # get_rows returns flat columns; rebuild the snapshot row shape.
            shaped = []
            for r in rows:
                shaped.append({
                    "trip_no": r["trip_no"], "station_id": r["station_id"],
                    "partition": r["partition"], "scheduled_at": r["scheduled_at"],
                    "last_bus": r["last_bus"], "obs_missing": r["obs_missing"],
                    "x": r["x"], "plan_min": r["plan_min"], "status": r["status"],
                    "answered_at": r["answered_at"], "mu_leg": r["mu_leg"],
                    "mu_delay": r["mu_delay"], "sigma_eff": r["sigma_eff"],
                    "p_delay": r["p_delay"], "bin": r["bin"],
                    "arrived_at": r["arrived_at"], "reported_at": r["reported_at"],
                    "arrival_delay_s": r["arrival_delay_s"], "is_late": r["is_late"],
                    "report_id": r["report_id"],
                })
            sb = dict(sb)
            sb["rows"] = shaped
            stations.append(sb)
        totals = json.loads(meta["totals_json"])
        audit = json.loads(meta["audit_json"])
        return {
            "schema": "roadnet.briefing/1",
            "title": meta["title"],
            "cutoff": meta["cutoff"],
            "model_state": json.loads(meta["model_json"]),
            "bin_edges": [0.0, 0.10, 0.25, 0.50, 0.75, 1.0],
            "bin_labels": list(BIN_LABELS),
            "stations": stations,
            "bins_total": [sum(sb["bins"][i] for sb in stations)
                           for i in range(N_BINS)],
            "totals": totals,
            "audit": audit,
            "content_sha256": meta["content_sha256"],
        }

    # ------------------------------------------------------------- compare
    def compare(self, a_id: str, b_id: str) -> dict[str, Any]:
        ma, mb = self.require_meta(a_id), self.require_meta(b_id)
        sa = {s["station_id"]: s for s in self.get_station_stats(a_id)}
        sb = {s["station_id"]: s for s in self.get_station_stats(b_id)}
        station_ids = sorted(set(sa) | set(sb))
        keys = ("n_scheduled", "n_valid", "n_unanswered", "n_actual",
                "n_late", "n_early")
        stations = []
        for sid in station_ids:
            x, y = sa.get(sid), sb.get(sid)
            ca = {k: (x[k] if x else 0) for k in keys}
            cb = {k: (y[k] if y else 0) for k in keys}
            ba = x["bins"] if x else [0] * N_BINS
            bb = y["bins"] if y else [0] * N_BINS
            stations.append({
                "station_id": sid,
                "a": ca, "b": cb,
                "delta": {k: cb[k] - ca[k] for k in keys},
                "bins_a": ba, "bins_b": bb,
                "bins_delta": [bb[i] - ba[i] for i in range(N_BINS)],
                "unanswered_a": x["unanswered"] if x else [],
                "unanswered_b": y["unanswered"] if y else [],
            })
        totals_a = json.loads(ma["totals_json"])
        totals_b = json.loads(mb["totals_json"])
        bins_a = [sum(s["bins"][i] for s in sa.values()) for i in range(N_BINS)]
        bins_b = [sum(s["bins"][i] for s in sb.values()) for i in range(N_BINS)]
        changed = [s["station_id"] for s in stations
                   if any(s["delta"][k] for k in keys)
                   or any(s["bins_delta"])]
        # Freeze evidence for the original side when it is the root original.
        root_id = ma["root_id"] if ma["kind"] == "original" else mb["root_id"]
        original = self.get_meta(root_id)
        return {
            "a_id": a_id, "b_id": b_id,
            "a_kind": ma["kind"], "b_kind": mb["kind"],
            "root_id": root_id,
            "original_id": root_id,
            "original_sha256": original["content_sha256"] if original else None,
            "original_immutable": True,
            "n_stations": len(station_ids),
            "changed_stations": changed,
            "totals_a": totals_a, "totals_b": totals_b,
            "totals_delta": {k: totals_b.get(k, 0) - totals_a.get(k, 0)
                             for k in totals_a},
            "bins_a": bins_a, "bins_b": bins_b,
            "bins_delta": [bins_b[i] - bins_a[i] for i in range(N_BINS)],
            "stations": stations,
        }

    # ------------------------------------------------------------- bundles
    def export_bundle(self, bid: str) -> dict[str, Any]:
        meta = self.require_meta(bid)
        snap = self.get_full_snapshot(bid)
        bundle = {
            "format": "roadnet-briefing-bundle/1",
            "brief": {k: meta[k] for k in (
                "id", "root_id", "version", "kind", "parent_id", "title",
                "editor", "created_at", "cutoff", "content_sha256")},
            "snapshot": snap,
            "ledger": {
                "arrivals": [a.to_dict() for a in self.get_arrivals(meta["root_id"])],
                "gates": [g.to_dict() for g in self.get_gates(meta["root_id"])],
            },
        }
        return bundle

    def import_bundle(self, bundle: dict[str, Any]) -> dict[str, Any]:
        if bundle.get("format") != "roadnet-briefing-bundle/1":
            raise BriefingError("不是有效的简报原版包")
        brief = bundle["brief"]
        snap = bundle["snapshot"]
        bid = brief["id"]
        digest = canonical_hash(snap)
        if digest != brief["content_sha256"] or digest != snap.get("content_sha256"):
            raise BriefingError("简报包校验和不符，拒绝导入")
        existing = self.get_meta(bid)
        if existing is not None:
            if existing["content_sha256"] == digest:
                return existing
            raise BriefingError(f"编号 {bid} 已存在且内容不同")
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO briefing(id, root_id, version, kind, parent_id, "
                "title, editor, created_at, cutoff, model_json, totals_json, "
                "audit_json, content_sha256) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (bid, brief["root_id"], brief["version"], brief["kind"],
                 brief.get("parent_id"), brief.get("title", ""),
                 brief.get("editor", ""), brief.get("created_at"),
                 brief["cutoff"],
                 json.dumps(snap["model_state"], ensure_ascii=False),
                 json.dumps(snap["totals"], ensure_ascii=False),
                 json.dumps(snap["audit"], ensure_ascii=False), digest))
            self._write_station_stats(conn, bid, snap["stations"])
            self._write_rows(conn, bid, snap["stations"])
        ledger = bundle.get("ledger") or {}
        self.save_arrivals(brief["root_id"],
                           [Arrival.from_dict(d) for d in ledger.get("arrivals", [])])
        self.save_gates(brief["root_id"],
                        [AnswerGate.from_dict(d) for d in ledger.get("gates", [])])
        return self.require_meta(bid)

    # ------------------------------------------------------------- big load
    def bulk_insert_rows(self, bid: str, row_batches: Iterable[list[tuple]]):
        sql = _bulk_row_insert_sql()
        total = 0
        with self._lock, self._connect() as conn:
            for batch in row_batches:
                conn.executemany(sql, [(bid,) + tuple(r) for r in batch])
                total += len(batch)
        return total

    def bulk_insert_arrivals(self, root_id: str,
                             batches: Iterable[list[tuple]]):
        sql = ("INSERT OR IGNORE INTO arrival_record(root_id, report_id, "
               "trip_no, station_id, arrived_at, reported_at, delay_s, is_late) "
               "VALUES (?,?,?,?,?,?,?,?)")
        total = 0
        with self._lock, self._connect() as conn:
            for batch in batches:
                conn.executemany(sql, [(root_id,) + tuple(r) for r in batch])
                total += len(batch)
        return total

    def build_station_stats(self, bid: str):
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM station_stat WHERE brief_id=?", (bid,))
            conn.execute(
                """
                INSERT INTO station_stat(brief_id, station_id, partition,
                  obs_missing, n_scheduled, n_valid, n_unanswered, n_actual,
                  n_late, n_early, bins_json, unanswered_json)
                SELECT brief_id, station_id, MIN(partition), MAX(obs_missing),
                  COUNT(*),
                  SUM(CASE WHEN status='valid' THEN 1 ELSE 0 END),
                  SUM(CASE WHEN status='unanswered' THEN 1 ELSE 0 END),
                  SUM(CASE WHEN report_id IS NOT NULL THEN 1 ELSE 0 END),
                  SUM(CASE WHEN is_late=1 THEN 1 ELSE 0 END),
                  SUM(CASE WHEN arrival_delay_s<0 THEN 1 ELSE 0 END),
                  json_array(
                    SUM(CASE WHEN bin=0 THEN 1 ELSE 0 END),
                    SUM(CASE WHEN bin=1 THEN 1 ELSE 0 END),
                    SUM(CASE WHEN bin=2 THEN 1 ELSE 0 END),
                    SUM(CASE WHEN bin=3 THEN 1 ELSE 0 END),
                    SUM(CASE WHEN bin=4 THEN 1 ELSE 0 END)),
                  '[]'
                FROM brief_row WHERE brief_id=? GROUP BY station_id
                """, (bid,))

    def copy_rows(self, src_bid: str, dst_bid: str):
        cols = ",".join(_ROW_COLUMNS)
        with self._lock, self._connect() as conn:
            conn.execute(
                f"INSERT INTO brief_row(brief_id,{cols}) "
                f"SELECT ?,{cols} FROM brief_row WHERE brief_id=?",
                (dst_bid, src_bid))
            return conn.execute(
                "SELECT COUNT(*) FROM brief_row WHERE brief_id=?",
                (dst_bid,)).fetchone()[0]

    def count_table(self, table: str, where: str = "", params: tuple = ()) -> int:
        with self._connect() as conn:
            return conn.execute(
                f"SELECT COUNT(*) FROM {table} {where}", params).fetchone()[0]


class BriefingService:
    """Orchestrates preview / publish / revise / review over a BriefStore."""

    def __init__(self, store: BriefStore, model_resolver=None):
        self.store = store
        self.model_resolver = model_resolver

    # ------------------------------------------------------------- model
    def resolve_model(self, spec: dict[str, Any] | None) -> ModelSnapshot:
        if spec is not None and ("coef" in spec or spec.get("source") == "inline"):
            return ModelSnapshot.from_dict(spec)
        if self.model_resolver is not None:
            return self.model_resolver(spec or {})
        raise BriefingError("缺少模型状态，且没有可用的模型解析器")

    @staticmethod
    def _parse_build_request(req: dict[str, Any]):
        cutoff = int(req["cutoff"])
        roster = [Shift.from_dict(d) for d in req.get("roster", [])]
        gates_raw = req.get("prediction_messages")
        gates = [AnswerGate.from_dict(d) for d in gates_raw] if gates_raw else None
        arrivals = [Arrival.from_dict(d) for d in req.get("arrivals", [])]
        return cutoff, roster, gates, arrivals

    def preview(self, req: dict[str, Any]) -> dict[str, Any]:
        model = self.resolve_model(req.get("model_state"))
        cutoff, roster, gates, arrivals = self._parse_build_request(req)
        return build_snapshot(
            cutoff=cutoff, model=model, roster=roster, answers=gates,
            arrivals=arrivals, title=str(req.get("title", "")),
            run_ruler=bool(req.get("run_ruler", True)))

    def publish_original(self, req: dict[str, Any]) -> dict[str, Any]:
        snap = self.preview(req)
        if not snap["audit"]["tol_ok"]:
            raise BriefingError(
                f"逐站标尺复查未通过：最大延误概率偏差 "
                f"{snap['audit']['max_prob_diff']:.6f} > {cfg.BRIEF_PROB_TOL}")
        if not snap["audit"]["reconcile_ok"]:
            raise BriefingError("分档汇总与逐站账目对不上，拒绝发布")
        arrivals = [Arrival.from_dict(d) for d in req.get("arrivals", [])]
        gates = [AnswerGate.from_dict(d)
                 for d in (req.get("prediction_messages") or [])]
        with self.store._lock:
            bid = self.store.allocate_original_id()
            meta = self.store.save_version(
                snap, bid=bid, root_id=bid, version=1, kind="original",
                parent_id=None, editor=str(req.get("editor", "")),
                title=str(req.get("title", "")))
            self.store.save_arrivals(bid, arrivals)
            self.store.save_gates(bid, gates)
        return {"brief": meta, "snapshot": self.store.get_full_snapshot(bid)}

    def revise(self, root_or_id: str, req: dict[str, Any]) -> dict[str, Any]:
        root_id = self.store.resolve_root(root_or_id)
        original = self.store.require_meta(root_id)
        cutoff = int(req["cutoff"])

        roster = self.store.get_roster(root_id)
        gates = self.store.get_gates(root_id)
        arrivals = self.store.get_arrivals(root_id)

        added_arrivals = [Arrival.from_dict(d)
                          for d in req.get("added_arrivals", [])]
        added_gates = [AnswerGate.from_dict(d)
                       for d in req.get("added_prediction_messages", [])]
        if added_arrivals:
            self.store.save_arrivals(root_id, added_arrivals)
            arrivals.extend(added_arrivals)
        if added_gates:
            self.store.save_gates(root_id, added_gates)
            gates = self.store.get_gates(root_id)

        model_spec = req.get("model_state")
        model = (self.resolve_model(model_spec) if model_spec
                 else ModelSnapshot.from_dict(json.loads(original["model_json"])))

        snap = build_snapshot(
            cutoff=cutoff, model=model, roster=roster, answers=gates,
            arrivals=arrivals, title=str(req.get("title", "")),
            run_ruler=bool(req.get("run_ruler", True)))
        if not snap["audit"]["tol_ok"]:
            raise BriefingError(
                f"修订版逐站标尺复查未通过：最大偏差 "
                f"{snap['audit']['max_prob_diff']:.6f}")
        if not snap["audit"]["reconcile_ok"]:
            raise BriefingError("修订版分档汇总与逐站账目对不上")

        with self.store._lock:
            bid, version = self.store.next_revision_id(root_id)
            parent = self.store.latest_revision(root_id)
            parent_id = parent["id"] if parent else root_id
            meta = self.store.save_version(
                snap, bid=bid, root_id=root_id, version=version,
                kind="revision", parent_id=parent_id,
                editor=str(req.get("editor", "")),
                title=str(req.get("title", "")))
        return {"brief": meta, "snapshot": self.store.get_full_snapshot(bid),
                "compare": self.store.compare(root_id, bid)}

    def get_view(self, bid: str) -> dict[str, Any]:
        meta = self.store.require_meta(bid)
        return {
            "brief": meta,
            "stations": self.store.get_station_stats(bid),
            "totals": json.loads(meta["totals_json"]),
            "audit": json.loads(meta["audit_json"]),
            "model_state": json.loads(meta["model_json"]),
            "chain": self.store.chain(meta["root_id"]),
        }

    def compare(self, a_id: str, b_id: str | None = None) -> dict[str, Any]:
        a = self.store.require_meta(a_id)
        if b_id is None:
            if a["kind"] == "original":
                rev = self.store.latest_revision(a["root_id"])
                b_id = rev["id"] if rev else a_id
            else:
                b_id = a["root_id"]
        return self.store.compare(a_id, b_id)

    def audit(self, bid: str) -> dict[str, Any]:
        snap = self.store.get_full_snapshot(bid)
        result = cross_check_snapshot(snap)
        result["brief_id"] = bid
        return result

    def export_bundle(self, bid: str) -> dict[str, Any]:
        return self.store.export_bundle(bid)

    def import_bundle(self, bundle: dict[str, Any]) -> dict[str, Any]:
        return self.store.import_bundle(bundle)
