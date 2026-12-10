// Minimal DOM/fetch harness for roadnet/static/briefing.js (Node test runner).
// Unlike dom_stub.js this one only loads the briefing IIFE and serves a
// canned version of the acceptance flow so the wiring (demo -> preview ->
// publish -> reopen -> revise -> compare -> download) can be exercised.
const path = require("path");

global.__alerts = [];
global.__requests = [];
global.__anchorDownloads = [];
global.alert = (msg) => { global.__alerts.push(String(msg)); };

function classList() {
  const set = new Set();
  return {
    add: (c) => set.add(c),
    remove: (c) => set.delete(c),
    contains: (c) => set.has(c),
    toggle: (c, force) => {
      const on = force === undefined ? !set.has(c) : !!force;
      if (on) set.add(c); else set.delete(c);
      return on;
    },
  };
}

function fakeChild(dataset) {
  return {
    dataset,
    listeners: {},
    addEventListener(ev, fn) { (this.listeners[ev] ||= []).push(fn); },
    dispatch(ev, payload) { (this.listeners[ev] || []).forEach((fn) => fn(payload)); },
  };
}

function makeEl(id) {
  const el = {
    id,
    innerHTML: "",
    textContent: "",
    value: "",
    disabled: false,
    files: null,
    dataset: {},
    listeners: {},
    classList: classList(),
    fakeRows: [],
    addEventListener(ev, fn) { (this.listeners[ev] ||= []).push(fn); },
    dispatch(ev, payload) { (this.listeners[ev] || []).forEach((fn) => fn(payload)); },
    querySelectorAll() { return this.fakeRows; },
    click() {},
    appendChild() {},
    remove() {},
  };
  if (id === "brief-stations") {
    el.fakeRows = [fakeChild({ station: "3" }), fakeChild({ station: "87" })];
  }
  if (id === "brief-list") {
    el.fakeRows = [
      fakeChild({ id: "BR-0001" }),
      fakeChild({ id: "BR-0001-R2" }),
    ];
  }
  if (id === "brief-import-file") el.files = null;
  return el;
}

const elements = {};
global.document = {
  getElementById: (id) => (elements[id] ||= makeEl(id)),
  createElement: (tag) => ({
    tagName: tag, href: "", download: "",
    click() { if (tag === "a") global.__anchorDownloads.push(this.download); },
    remove() {},
  }),
  body: { appendChild() {} },
};

if (!global.URL) global.URL = {};
global.URL.createObjectURL = () => "blob:roadnet-stub";
global.URL.revokeObjectURL = () => {};

// ---------------------------------------------------------------- fixtures
const C0 = 1800057600; // 2027-01-16T00:00:00Z
const C1 = C0 + 5 * 3600;
const MODEL = {
  state_id: "acceptance-w-v1", k: 2,
  coef: [[1.7, -0.8, 0.5, 1.2, 3.0], [1.5, -0.9, 0.6, 1.1, 3.2]],
  region: { "3": 0, "87": 1 }, sigma: 0.9, source: "acceptance-fixture",
};

function validRow(over) {
  return {
    trip_no: "B003-000", station_id: 3, partition: 0, scheduled_at: C0 - 3 * 3600,
    last_bus: false, obs_missing: false, x: [1.0, -1.0, 0.2, 2.0], plan_min: 9.0,
    status: "valid", answered_at: C0 - 300, mu_leg: 10.4, mu_delay: 1.4,
    sigma_eff: 0.9, p_delay: 0.0321, bin: 0,
    arrived_at: C0 - 3 * 3600 + 180, reported_at: C0 - 3 * 3600 + 300,
    arrival_delay_s: 180, is_late: true, report_id: "BASE-0001", ...over,
  };
}
const unansweredRow = {
  trip_no: "B003-071", station_id: 3, partition: 0, scheduled_at: C0 - 3600,
  last_bus: true, obs_missing: false, x: [2, 0.5, -0.3, 1], plan_min: 11,
  status: "unanswered", answered_at: null, mu_leg: null, mu_delay: null,
  sigma_eff: null, p_delay: null, bin: null, arrived_at: null, reported_at: null,
  arrival_delay_s: null, is_late: null, report_id: null,
};

function snapshot() {
  return {
    schema: "roadnet.briefing/1", title: "验收原版", cutoff: C0,
    model_state: MODEL, bin_edges: [0, 0.1, 0.25, 0.5, 0.75, 1],
    bin_labels: ["T1 0-10%", "T2 10-25%", "T3 25-50%", "T4 50-75%", "T5 75-100%"],
    bins_total: [1, 0, 0, 1, 0],
    totals: { scheduled: 3, valid: 2, unanswered: 1, actual: 2, late: 1, early: 1, reports: 3 },
    audit: {
      ruler: "per-station-independent-exact-erf", batch_kernel: "fast-as75",
      tolerance: 0.00025, n_compared: 2, max_prob_diff: 7.45e-8,
      tol_ok: true, reconcile_ok: true, orphan_reports: [],
      merge_counters: { messages: 7, seen: { roster: 3, answer: 2, arrival: 3 },
        filtered_after_cutoff: { answer: 0, arrival: 1 }, duplicate_reports: 0,
        distinct_reports: 3, trips_with_arrival: 2 },
    },
    stations: [
      { station_id: 3, n_scheduled: 2, n_valid: 1, n_unanswered: 1, n_actual: 1,
        n_late: 1, n_early: 0, bins: [1, 0, 0, 0, 0], unanswered: ["B003-071"],
        rows: [validRow(), unansweredRow] },
      { station_id: 87, n_scheduled: 1, n_valid: 1, n_unanswered: 0, n_actual: 1,
        n_late: 0, n_early: 1, bins: [0, 0, 0, 1, 0], unanswered: [],
        rows: [validRow({ trip_no: "B087-000", station_id: 87, partition: 1,
          obs_missing: true, last_bus: false, p_delay: 0.62, bin: 3, sigma_eff: 1.35,
          mu_delay: 2.6, arrival_delay_s: -300, is_late: false,
          report_id: "EARLY-001" })] },
    ],
    content_sha256: "stub-sha-original",
  };
}

const VIEW = {
  brief: { id: "BR-0001", root_id: "BR-0001", version: 1, kind: "original",
    parent_id: null, title: "验收原版", editor: "tester", created_at: "2027-01-16T08:00:00",
    cutoff: C0, content_sha256: "stub-sha-original" },
  stations: [
    { station_id: 3, partition: 0, obs_missing: 0, n_scheduled: 2, n_valid: 1,
      n_unanswered: 1, n_actual: 1, n_late: 1, n_early: 0,
      bins: [1, 0, 0, 0, 0], unanswered: ["B003-071"] },
    { station_id: 87, partition: 1, obs_missing: 1, n_scheduled: 1, n_valid: 1,
      n_unanswered: 0, n_actual: 1, n_late: 0, n_early: 1,
      bins: [0, 0, 0, 1, 0], unanswered: [] },
  ],
  totals: { scheduled: 3, valid: 2, unanswered: 1, actual: 2, late: 1, early: 1 },
  audit: snapshot().audit, model_state: MODEL,
  chain: [{ id: "BR-0001", version: 1, kind: "original", cutoff: C0 }],
};

const COMPARE = {
  a_id: "BR-0001", b_id: "BR-0001-R2", a_kind: "original", b_kind: "revision",
  root_id: "BR-0001", original_id: "BR-0001", original_sha256: "stub-sha-original",
  original_immutable: true, n_stations: 2, changed_stations: [3],
  totals_a: VIEW.totals,
  totals_b: { scheduled: 3, valid: 2, unanswered: 1, actual: 3, late: 2, early: 1 },
  totals_delta: { scheduled: 0, valid: 0, unanswered: 0, actual: 1, late: 1, early: 0 },
  bins_a: [1, 0, 0, 1, 0], bins_b: [1, 0, 0, 1, 0], bins_delta: [0, 0, 0, 0, 0],
  stations: [
    { station_id: 3,
      a: { n_scheduled: 2, n_valid: 1, n_unanswered: 1, n_actual: 1, n_late: 1, n_early: 0 },
      b: { n_scheduled: 2, n_valid: 1, n_unanswered: 1, n_actual: 2, n_late: 2, n_early: 0 },
      delta: { n_scheduled: 0, n_valid: 0, n_unanswered: 0, n_actual: 1, n_late: 1, n_early: 0 },
      bins_a: [1, 0, 0, 0, 0], bins_b: [1, 0, 0, 0, 0], bins_delta: [0, 0, 0, 0, 0],
      unanswered_a: ["B003-071"], unanswered_b: ["B003-071"] },
    { station_id: 87,
      a: { n_scheduled: 1, n_valid: 1, n_unanswered: 0, n_actual: 1, n_late: 0, n_early: 1 },
      b: { n_scheduled: 1, n_valid: 1, n_unanswered: 0, n_actual: 1, n_late: 0, n_early: 1 },
      delta: { n_scheduled: 0, n_valid: 0, n_unanswered: 0, n_actual: 0, n_late: 0, n_early: 0 },
      bins_a: [0, 0, 0, 1, 0], bins_b: [0, 0, 0, 1, 0], bins_delta: [0, 0, 0, 0, 0],
      unanswered_a: [], unanswered_b: [] },
  ],
};

const SCENARIO = {
  name: "acceptance-30-30", seed: 1, cutoff: C0, revision_cutoff: C1,
  stations: [3, 87], obs_missing_stations: [87], n_per_station: 2, model: MODEL,
  roster: [
    { trip_no: "B003-000", station_id: 3, scheduled_at: C0 - 3 * 3600, partition: 0,
      last_bus: false, obs_missing: false, x: [1, 0, 0, 1], plan_min: 10 },
    { trip_no: "B003-071", station_id: 3, scheduled_at: C0 - 3600, partition: 0,
      last_bus: true, obs_missing: false, x: [0, 0, 0, 0], plan_min: 11 },
    { trip_no: "B087-000", station_id: 87, scheduled_at: C0 - 4 * 3600, partition: 1,
      last_bus: false, obs_missing: true, x: [0, 0, 0, 0], plan_min: 9 },
  ],
  prediction_messages: [
    { trip_no: "B003-000", answered_at: C0 - 300, partition: 0, seq: 0 },
    { trip_no: "B087-000", answered_at: C0 - 400, partition: 1, seq: 0 },
  ],
  arrivals_base: [
    { trip_no: "B003-000", station_id: 3, arrived_at: C0 - 3 * 3600 + 180,
      reported_at: C0 - 3 * 3600 + 300, report_id: "BASE-0001" },
    { trip_no: "B087-000", station_id: 87, arrived_at: C0 - 4 * 3600 - 300,
      reported_at: C0 - 4 * 3600 - 200, report_id: "EARLY-001" },
  ],
  added_arrivals: Array.from({ length: 30 }, (_, i) => ({
    trip_no: "B003-000", station_id: 3,
    arrived_at: C0 - 1000 + i, reported_at: C0 + 480 * (i + 1),
    report_id: `SUPPL-${String(i + 1).padStart(3, "0")}`,
  })),
  unanswered_trip_nos: ["B003-071"].concat(Array.from({ length: 15 }, (_, i) => `X-${i}`)),
  injected: { early_reports: 30, late_supplements: 30, base_real: 240 },
};

function jsonResponse(data, status = 200) {
  return {
    ok: status < 400, status,
    json: async () => data,
    blob: async () => new Blob([JSON.stringify(data)]),
  };
}

global.fetch = async (url, opts = {}) => {
  global.__requests.push({ url, method: opts.method || "GET",
    body: opts.body ? JSON.parse(opts.body) : null });
  const u = url.split("?")[0];
  const qs = new URL(url, "http://localhost").searchParams;

  if (u === "/api/rounds") return jsonResponse({ rounds: [] });
  if (u === "/api/briefings") return jsonResponse({ briefs: [
    { id: "BR-0001", root_id: "BR-0001", version: 1, kind: "original",
      cutoff: C0, content_sha256: "stub-sha-original" },
    { id: "BR-0001-R2", root_id: "BR-0001", version: 2, kind: "revision",
      cutoff: C1, content_sha256: "stub-sha-r2" },
  ] });
  if (u === "/api/briefings/demo-scenario") return jsonResponse(SCENARIO);
  if (u === "/api/briefings/preview") return jsonResponse(snapshot());
  if (u === "/api/briefings/publish") {
    return jsonResponse({ brief: VIEW.brief, snapshot: snapshot() });
  }
  if (u === "/api/briefings/import") {
    return jsonResponse({ id: "BR-0001", root_id: "BR-0001", version: 1,
      kind: "original", content_sha256: "stub-sha-original" });
  }
  const revMatch = u.match(/^\/api\/briefings\/([^/]+)\/revise$/);
  if (revMatch) {
    const snap = snapshot();
    snap.cutoff = C1;
    snap.content_sha256 = "stub-sha-r2";
    snap.totals = COMPARE.totals_b;
    return jsonResponse({ brief: { id: "BR-0001-R2", root_id: "BR-0001",
      version: 2, kind: "revision", cutoff: C1, content_sha256: "stub-sha-r2" },
      snapshot: snap, compare: COMPARE });
  }
  const rowsMatch = u.match(/^\/api\/briefings\/([^/]+)\/rows$/);
  if (rowsMatch) {
    const sid = Number(qs.get("station"));
    const rows = sid === 87
      ? [validRow({ trip_no: "B087-000", station_id: 87, partition: 1,
          obs_missing: true, p_delay: 0.62, bin: 3, sigma_eff: 1.35,
          arrival_delay_s: -300, is_late: false, report_id: "EARLY-001" })]
      : [validRow(), unansweredRow];
    return jsonResponse({ total: rows.length, limit: 5000, offset: 0, rows });
  }
  if (u.match(/^\/api\/briefings\/([^/]+)\/compare$/)) return jsonResponse(COMPARE);
  if (u.match(/^\/api\/briefings\/([^/]+)\/audit$/)) {
    return jsonResponse({ brief_id: "BR-0001", n_compared: 2,
      max_prob_diff: 7.45e-8, tolerance: 0.00025, tol_ok: true,
      per_station_max_diff: { "3": 7e-8, "87": 7.45e-8 } });
  }
  if (u.match(/^\/api\/briefings\/([^/]+)\/download$/)) {
    return { ok: true, status: 200, json: async () => ({}),
      blob: async () => new Blob([JSON.stringify({ format: "roadnet-briefing-bundle/1" })]) };
  }
  const viewMatch = u.match(/^\/api\/briefings\/([^/]+)$/);
  if (viewMatch) {
    const id = decodeURIComponent(viewMatch[1]);
    if (id === "BR-0001-R2") {
      const v = JSON.parse(JSON.stringify(VIEW));
      v.brief = { ...VIEW.brief, id: "BR-0001-R2", version: 2, kind: "revision", cutoff: C1,
        content_sha256: "stub-sha-r2" };
      v.totals = COMPARE.totals_b;
      v.chain.push({ id: "BR-0001-R2", version: 2, kind: "revision", cutoff: C1 });
      return jsonResponse(v);
    }
    return jsonResponse(VIEW);
  }
  return jsonResponse({ error: `unrouted ${u}` }, 404);
};

require(path.join(__dirname, "..", "roadnet", "static", "briefing.js"));

module.exports = {
  elements,
  flush: (ms = 40) => new Promise((resolve) => setTimeout(resolve, ms)),
  alerts: () => global.__alerts,
  requests: () => global.__requests,
  anchorDownloads: () => global.__anchorDownloads,
};
