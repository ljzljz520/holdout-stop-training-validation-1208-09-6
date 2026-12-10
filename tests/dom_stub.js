// Minimal DOM/fetch stubs to smoke-test the vanilla frontend in Node.
const path = require("path");
const fs = require("fs");

function makeEl(id) {
  return {
    id,
    innerHTML: "",
    textContent: "",
    disabled: false,
    value: id === "select-mode" ? "rect" : (id === "k-input" ? "4" : ""),
    width: 820,
    height: 760,
    listeners: {},
    classList: {
      _set: new Set(),
      add(c) { this._set.add(c); },
      remove(c) { this._set.delete(c); },
      contains(c) { return this._set.has(c); },
    },
    addEventListener(ev, fn) { (this.listeners[ev] ||= []).push(fn); },
    dispatch(ev, payload) {
      (this.listeners[ev] || []).forEach((fn) => fn(payload));
    },
    querySelectorAll() { return []; },
    getContext() {
      return new Proxy({}, { get: (t, p) => {
        if (p === "canvas") return null;
        return typeof p === "string" ? () => {} : undefined;
      }, set: () => true });
    },
    getBoundingClientRect: () => ({ left: 0, top: 0 }),
  };
}

global.alert = (msg) => { global.__alerts.push(msg); };
global.__alerts = [];

const elements = new Proxy({}, {
  get: (map, id) => (id in map ? map[id] : (map[id] = makeEl(id))),
});
global.document = {
  getElementById: (id) => elements[id],
};

const stations = [];
for (let i = 0; i < 900; i++) {
  stations.push({ id: i, lon: (i * 37) % 100, lat: (i * 53) % 100 });
}
const blind = new Set(stations.slice(0, 25).map((s) => s.id));

const roundPayload = () => ({
  round: {
    round_id: 1, k: 4, holdout_trip_count: 5000, n_eligible: 275065,
    n_excluded: 24935, n_cross_replicas: 22930, leaked_replicas: 0,
    missing_eligible: 0, ref_max_abs_diff: 0, elapsed_s: 0.12,
    blind_stations: [...blind], spec: { blind_stations: [...blind], holdout_trip_count: 5000 },
  },
  evaluation: [...blind].map((sid) => ({
    station_id: sid, region: sid % 4, n_points: 10, mae: 0.08,
  })),
  station_regions: stations.map((s) => ({ station_id: s.id, region: s.id % 4 })),
});
const apiRoutes = {
  "/api/stations": () => ({ stations, blind: [...blind] }),
  "/api/rounds": () => ({ rounds: [roundPayload().round] }),
};
global.fetch = async (url, opts) => {
  const u = url.split("?")[0];
  const body = opts ? JSON.parse(opts.body) : null;
  let data;
  if (u === "/api/drilldown") {
    const sid = Number(url.match(/station=(\d+)/)[1]);
    data = {
      round_id: 1, station_id: sid, region: sid % 4, is_blind: true,
      sealed_spec: { blind_stations: [...blind], holdout_trip_count: 5000 },
      isolated_trip_entities: [{
        trip_id: "T000001",
        rows: [{ edge_id: 7, dst_station: 9, actual: 1.1, predicted: 1.2, abs_error: 0.1 }],
      }],
      training_edges: [],
    };
  } else if (u === "/api/blind/select") {
    data = { blind_stations: body.station_ids, holdout_trip_count: 5100 };
  } else if (u === "/api/blind/reset") {
    data = { blind_stations: [...blind], holdout_trip_count: 5000 };
  } else if (u === "/api/manifests") {
    data = { rows_A: 275065, rows_B: 275065, identical_row_sets: true,
             equal_to_eligible: true, banned_rows_in_either: [], duplicate_rows: 0 };
  } else if (u === "/api/round") {
    data = roundPayload();
  } else if (u === "/api/rounds" && !opts) {
    data = { rounds: [roundPayload().round] };
  } else {
    data = apiRoutes[u]();
  }
  return { ok: true, status: 200, json: async () => data };
};

const appPath = path.join(__dirname, "..", "roadnet", "static", "app.js");
require(appPath);

// expose internals for the test after bootstrap microtasks settle
module.exports = {
  elements,
  stations,
  blind,
  getAlerts: () => global.__alerts,
  flush: () => new Promise((r) => setTimeout(r, 10)),
};
