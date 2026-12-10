import json
import threading
import unittest
from http.server import ThreadingHTTPServer
from urllib.request import Request, urlopen
from urllib.error import HTTPError

from roadnet import config as cfg
from roadnet.data_model import Dataset
from roadnet.engine import Engine
from roadnet.server import Handler, get_engine


def _req(url, body=None, raw=False):
    data = json.dumps(body).encode() if body is not None else None
    req = Request(url, data=data,
                  headers={"Content-Type": "application/json"})
    try:
        with urlopen(req, timeout=30) as resp:
            payload = resp.read()
            return resp.status, (payload if raw else json.loads(payload))
    except HTTPError as exc:
        return exc.code, json.loads(exc.read())


class TestHttpApi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import roadnet.server as srv
        srv.ENGINE = Engine(Dataset.load(), runs_dir=cfg.RUNS_DIR)
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.port}"

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()

    def test_stations_and_static(self):
        st, data = _req(self.base + "/api/stations")
        self.assertEqual(st, 200)
        self.assertEqual(len(data["stations"]), cfg.N_STATIONS)
        self.assertEqual(len(data["blind"]), cfg.N_BLIND)
        st, html = _req(self.base + "/", raw=True)
        self.assertEqual(st, 200)
        self.assertIn("路网".encode(), html)

    def test_round_run_and_drilldown(self):
        st, data = _req(self.base + "/api/rounds", {"k": 4, "label": "http"})
        self.assertEqual(st, 200)
        rec = data["round"]
        self.assertEqual(rec["leaked_replicas"], 0)
        self.assertLessEqual(rec["ref_max_abs_diff"], cfg.REF_TOL)
        rid = rec["round_id"]
        st, data = _req(self.base + f"/api/round?id={rid}")
        self.assertEqual(len(data["station_regions"]), cfg.N_STATIONS)
        sid = rec["blind_stations"][0]
        st, dd = _req(self.base + f"/api/drilldown?station={sid}&round={rid}")
        self.assertEqual(st, 200)
        self.assertTrue(dd["isolated_trip_entities"])

    def test_manifest_endpoint(self):
        st, v = _req(self.base + "/api/manifests", {"k": 3})
        self.assertEqual(st, 200)
        self.assertTrue(v["identical_row_sets"])
        self.assertEqual(v["banned_rows_in_either"], [])

    def test_blind_reset(self):
        st, data = _req(self.base + "/api/blind/reset", {})
        self.assertEqual(st, 200)
        self.assertEqual(len(data["blind_stations"]), cfg.N_BLIND)
        self.assertEqual(data["holdout_trip_count"], cfg.N_HOLDOUT)


if __name__ == "__main__":
    unittest.main(verbosity=2)
