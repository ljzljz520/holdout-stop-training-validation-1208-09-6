"""Stdlib HTTP server exposing the engine to the map UI."""
from __future__ import annotations

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

from roadnet import config as cfg
from roadnet.data_model import Dataset
from roadnet.engine import Engine, RoundError
from roadnet import partition as part_mod

ENGINE: Engine | None = None


def get_engine() -> Engine:
    global ENGINE
    if ENGINE is None:
        ENGINE = Engine(Dataset.load())
    return ENGINE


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
        eng = get_engine()
        parsed = urlparse(self.path)
        path, qs = parsed.path, parse_qs(parsed.query)
        try:
            if path in ("/", "/index.html"):
                return self._file("index.html", "text/html; charset=utf-8")
            if path == "/app.js":
                return self._file("app.js", "application/javascript; charset=utf-8")
            if path == "/styles.css":
                return self._file("styles.css", "text/css; charset=utf-8")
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
        except Exception as exc:  # noqa: BLE001 - surface as API error
            self._send({"error": f"{type(exc).__name__}: {exc}"}, 500)

    def do_POST(self):
        eng = get_engine()
        path = urlparse(self.path).path
        try:
            length = int(self.headers.get("Content-Length", 0))
            payload = json.loads(self.rfile.read(length) or b"{}")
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
        except Exception as exc:  # noqa: BLE001
            self._send({"error": f"{type(exc).__name__}: {exc}"}, 500)


def main(host="127.0.0.1", port=8000):
    server = ThreadingHTTPServer((host, port), Handler)
    print(f"roadnet tool on http://{host}:{port}")
    server.serve_forever()


if __name__ == "__main__":
    main()
