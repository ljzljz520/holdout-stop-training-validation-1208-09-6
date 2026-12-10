"""Stdlib HTTP server exposing the engine and the briefing workbench to the UI."""
from __future__ import annotations

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

from roadnet import config as cfg
from roadnet.data_model import Dataset
from roadnet.engine import Engine, RoundError
from roadnet import partition as part_mod
from roadnet.briefing import BriefingError, ModelSnapshot
from roadnet.brief_store import BriefStore, BriefingService

ENGINE: Engine | None = None
BRIEF_SERVICE: BriefingService | None = None


def get_engine() -> Engine:
    global ENGINE
    if ENGINE is None:
        ENGINE = Engine(Dataset.load())
    return ENGINE


def default_brief_model(spec: dict | None) -> ModelSnapshot:
    """Resolve a UI-selected model state: a sealed round or the seed model."""
    spec = spec or {}
    if spec.get("source") == "round" and spec.get("round_id"):
        eng = get_engine()
        rec = eng._round(int(spec["round_id"]))
        return ModelSnapshot.from_round(eng.ds, rec)
    if spec.get("source") == "acceptance":
        from roadnet.brief_feed import scenario_model
        return scenario_model()
    eng = get_engine()
    ds = eng.ds
    beta = list(ds.meta.get("beta", [1.7, -0.8, 0.5, 1.2]))
    w = tuple(beta + [float(ds.meta.get("intercept", 3.0))])
    region = part_mod.station_regions(ds, 4)
    return ModelSnapshot(
        state_id="builtin-seed-k4", k=4,
        coef=tuple(w for _ in range(4)),
        region={s: int(region[s]) for s in range(ds.n_stations)},
        sigma=0.9, source="builtin-seed")


def get_brief_service() -> BriefingService:
    global BRIEF_SERVICE
    if BRIEF_SERVICE is None:
        BRIEF_SERVICE = BriefingService(
            BriefStore(cfg.BRIEF_DIR), model_resolver=default_brief_model)
    return BRIEF_SERVICE


class Handler(BaseHTTPRequestHandler):
    server_version = "RoadnetTool/1.0"

    def log_message(self, fmt, *args):  # quiet console
        return

    def _send(self, obj, status=200):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_json_bytes(self, body: bytes, status=200, filename: str | None = None):
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        if filename:
            self.send_header("Content-Disposition",
                             f'attachment; filename="{filename}"')
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_brief_error(self, exc: Exception):
        status = 404 if "不存在" in str(exc) else 409
        self._send({"error": str(exc)}, status)

    def _file(self, rel, ctype):
        path = os.path.join(cfg.STATIC_DIR, rel)
        if not os.path.isfile(path):
            self._send({"error": "not found"}, 404)
            return
        with open(path, "rb") as fh:
            body = fh.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urlparse(self.path)
        path, qs = parsed.path, parse_qs(parsed.query)
        try:
            if path in ("/", "/index.html"):
                return self._file("index.html", "text/html; charset=utf-8")
            if path == "/app.js":
                return self._file("app.js", "application/javascript; charset=utf-8")
            if path == "/briefing.js":
                return self._file("briefing.js", "application/javascript; charset=utf-8")
            if path == "/styles.css":
                return self._file("styles.css", "text/css; charset=utf-8")
            if path.startswith("/api/briefings"):
                return self._brief_get(path, qs)
            eng = get_engine()
            if path == "/api/stations":
                ds = eng.ds
                return self._send({
                    "stations": [
                        {"id": int(ds.station_ids[i]), "lon": ds.lon[i], "lat": ds.lat[i]}
                        for i in range(ds.n_stations)
                    ],
                    "blind": sorted(eng.blind_stations),
                })
            if path == "/api/rounds":
                return self._send({"rounds": eng.rounds})
            if path == "/api/round":
                rid = int(qs.get("id", [eng.rounds[-1]["round_id"] if eng.rounds else 0])[0])
                rec = eng._round(rid)
                region = part_mod.station_regions(eng.ds, rec["k"])
                return self._send({
                    "round": rec,
                    "evaluation": eng.evaluate_round(rec),
                    "station_regions": [
                        {"station_id": s, "region": int(region[s])}
                        for s in range(eng.ds.n_stations)
                    ],
                })
            if path == "/api/drilldown":
                sid = int(qs["station"][0])
                rid = int(qs["round"][0]) if "round" in qs else None
                return self._send(eng.station_drilldown(sid, rid))
            if path == "/api/state":
                return self._send({
                    "blind_stations": sorted(eng.blind_stations),
                    "holdout_trip_count": len(eng.holdout_trips),
                    "n_edges": eng.ds.n_edges,
                })
            self._send({"error": "unknown route"}, 404)
        except RoundError as exc:
            self._send({"error": str(exc)}, 409)
        except BriefingError as exc:
            self._send_brief_error(exc)
        except Exception as exc:  # noqa: BLE001 - surface as API error
            self._send({"error": f"{type(exc).__name__}: {exc}"}, 500)

    # ------------------------------------------------------- briefing API
    def _brief_get(self, path: str, qs: dict[str, list[str]]):
        svc = get_brief_service()
        parts = [p for p in path.split("/") if p]
        # /api/briefings[...]
        if len(parts) == 2:
            return self._send({"briefs": svc.store.list_meta()})
        if len(parts) == 3 and parts[2] == "demo-scenario":
            from roadnet.brief_feed import acceptance_scenario
            return self._send(acceptance_scenario())
        bid = parts[2] if len(parts) >= 3 else ""
        if len(parts) == 3:
            return self._send(svc.get_view(bid))
        sub = parts[3]
        if sub == "rows":
            sid = int(qs["station"][0]) if "station" in qs else None
            limit = int(qs.get("limit", ["200"])[0])
            offset = int(qs.get("offset", ["0"])[0])
            return self._send(svc.store.get_rows(bid, sid, limit, offset))
        if sub == "compare":
            with_id = qs["with"][0] if "with" in qs else None
            return self._send(svc.compare(bid, with_id))
        if sub == "audit":
            return self._send(svc.audit(bid))
        if sub == "download":
            bundle = svc.export_bundle(bid)
            body = json.dumps(bundle, ensure_ascii=False).encode("utf-8")
            return self._send_json_bytes(body, filename=f"{bid}.json")
        self._send({"error": "unknown briefing route"}, 404)

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            length = int(self.headers.get("Content-Length", 0))
            payload = json.loads(self.rfile.read(length) or b"{}")
            if path.startswith("/api/briefings"):
                return self._brief_post(path, payload)
            eng = get_engine()
            if path == "/api/rounds":
                k = int(payload["k"])
                if not 1 <= k <= 32:
                    raise RoundError("k must be in [1, 32]")
                rec = eng.run_round(k, label=payload.get("label", ""))
                region = part_mod.station_regions(eng.ds, k)
                return self._send({
                    "round": rec,
                    "evaluation": eng.evaluate_round(rec),
                    "station_regions": [
                        {"station_id": s, "region": int(region[s])}
                        for s in range(eng.ds.n_stations)
                    ],
                })
            if path == "/api/blind/select":
                eng.set_blind_stations([int(s) for s in payload["station_ids"]])
                return self._send({"blind_stations": sorted(eng.blind_stations),
                                   "holdout_trip_count": len(eng.holdout_trips)})
            if path == "/api/blind/move":
                out = eng.move_station_to_blind(int(payload["station_id"]))
                return self._send(out)
            if path == "/api/blind/reset":
                eng.set_blind_stations(eng.ds.blind_stations)
                return self._send({
                    "blind_stations": sorted(eng.blind_stations),
                    "holdout_trip_count": len(eng.holdout_trips),
                })
            if path == "/api/manifests":
                verify = eng.export_manifests(
                    int(payload["k"]),
                    os.path.join(cfg.RUNS_DIR, f"manifests_k{int(payload['k'])}"))
                return self._send(verify)
            self._send({"error": "unknown route"}, 404)
        except RoundError as exc:
            self._send({"error": str(exc)}, 409)
        except BriefingError as exc:
            self._send_brief_error(exc)
        except Exception as exc:  # noqa: BLE001
            self._send({"error": f"{type(exc).__name__}: {exc}"}, 500)

    def _brief_post(self, path: str, payload: dict):
        svc = get_brief_service()
        if path == "/api/briefings/preview":
            return self._send(svc.preview(payload))
        if path == "/api/briefings/publish":
            return self._send(svc.publish_original(payload))
        if path == "/api/briefings/import":
            return self._send(svc.import_bundle(payload))
        parts = [p for p in path.split("/") if p]
        # /api/briefings/<root>/revise
        if len(parts) == 4 and parts[3] == "revise":
            return self._send(svc.revise(parts[2], payload))
        self._send({"error": "unknown briefing route"}, 404)


def main(host="127.0.0.1", port=8000):
    server = ThreadingHTTPServer((host, port), Handler)
    print(f"roadnet tool on http://{host}:{port}")
    server.serve_forever()


if __name__ == "__main__":
    main()
