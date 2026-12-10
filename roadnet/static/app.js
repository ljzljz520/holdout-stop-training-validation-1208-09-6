"use strict";

const canvas = document.getElementById("map");
const ctx = canvas.getContext("2d");
const REGION_COLORS = ["#4f8ff7", "#34d399", "#fbbf24", "#f472b6",
  "#a78bfa", "#22d3ee", "#fb923c", "#a3e635", "#f87171", "#818cf8",
  "#2dd4bf", "#e879f9", "#facc15", "#60a5fa", "#4ade80", "#fb7185"];

const state = {
  stations: [],
  blind: new Set(),
  stationRegion: new Map(),
  rounds: [],
  currentRound: null,
  evaluation: [],
  selected: new Set(),
  view: { scale: 7.2, ox: 30, oy: 30 },
  mode: document.getElementById("select-mode").value,
  drag: null,
  lasso: [],
};

const api = async (url, opts) => {
  const res = await fetch(url, opts);
  const data = await res.json();
  if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
};
const post = (url, body) => api(url, {
  method: "POST", headers: { "Content-Type": "application/json" },
  body: JSON.stringify(body),
});

// ---------------------------------------------------------------- projection
const toPx = (st) => ({
  x: state.view.ox + st.lon * state.view.scale,
  y: state.view.oy + (100 - st.lat) * state.view.scale,
});
const toCoord = (px, py) => ({
  lon: (px - state.view.ox) / state.view.scale,
  lat: 100 - (py - state.view.oy) / state.view.scale,
});
const regionColor = (sid) => {
  const r = state.stationRegion.get(sid);
  return r === undefined ? "#475569" : REGION_COLORS[r % REGION_COLORS.length];
};

// ---------------------------------------------------------------- rendering
function draw() {
  ctx.clearRect(0, 0, canvas.width, canvas.height);
  for (const st of state.stations) {
    const { x, y } = toPx(st);
    const isBlind = state.blind.has(st.id);
    ctx.beginPath();
    ctx.arc(x, y, isBlind ? 4.2 : 2.6, 0, Math.PI * 2);
    ctx.fillStyle = isBlind ? "#fda4af" : regionColor(st.id);
    ctx.fill();
    if (isBlind) {
      ctx.beginPath();
      ctx.arc(x, y, 7, 0, Math.PI * 2);
      ctx.strokeStyle = "#f87171";
      ctx.lineWidth = 1.2;
      ctx.stroke();
    }
    if (state.selected.has(st.id)) {
      ctx.beginPath();
      ctx.arc(x, y, 9, 0, Math.PI * 2);
      ctx.strokeStyle = "#fbbf24";
      ctx.lineWidth = 1.5;
      ctx.stroke();
    }
  }
  // evaluation markers: ring colored by MAE
  for (const ev of state.evaluation) {
    const st = state.stations[ev.station_id];
    const { x, y } = toPx(st);
    ctx.beginPath();
    ctx.arc(x, y, 11.5, 0, Math.PI * 2);
    ctx.strokeStyle = maeColor(ev.mae);
    ctx.lineWidth = 2;
      ctx.stroke();
  }
  drawOverlay();
}

function maeColor(mae) {
  if (mae === null) return "#64748b";
  if (mae < 0.1) return "#4ade80";
  if (mae < 0.25) return "#fbbf24";
  return "#f87171";
}

function drawOverlay() {
  const d = state.drag;
  if (!d) {
    if (state.lasso.length > 1) {
      ctx.beginPath();
      ctx.moveTo(state.lasso[0].x, state.lasso[0].y);
      for (const p of state.lasso.slice(1)) ctx.lineTo(p.x, p.y);
      ctx.strokeStyle = "#fbbf24";
      ctx.setLineDash([5, 4]);
      ctx.stroke();
      ctx.setLineDash([]);
    }
    return;
  }
  ctx.strokeStyle = "#fbbf24";
  ctx.setLineDash([5, 4]);
  ctx.beginPath();
  if (state.mode === "circle") {
    const r = Math.hypot(d.cur.x - d.start.x, d.cur.y - d.start.y);
    ctx.arc(d.start.x, d.start.y, r, 0, Math.PI * 2);
  } else {
    ctx.rect(d.start.x, d.start.y, d.cur.x - d.start.x, d.cur.y - d.start.y);
  }
  ctx.stroke();
  ctx.setLineDash([]);
}

// ---------------------------------------------------------------- selection
function hitTest(px, py) {
  let best = null, bestD = 10;
  for (const st of state.stations) {
    const p = toPx(st);
    const d = Math.hypot(p.x - px, p.y - py);
    if (d < bestD) { bestD = d; best = st; }
  }
  return best;
}

function selectInShape(mode, start, cur) {
  const picked = [];
  if (mode === "rect") {
    const x0 = Math.min(start.x, cur.x), x1 = Math.max(start.x, cur.x);
    const y0 = Math.min(start.y, cur.y), y1 = Math.max(start.y, cur.y);
    for (const st of state.stations) {
      const p = toPx(st);
      if (p.x >= x0 && p.x <= x1 && p.y >= y0 && p.y <= y1) picked.push(st.id);
    }
  } else if (mode === "circle") {
    const r = Math.hypot(cur.x - start.x, cur.y - start.y);
    for (const st of state.stations) {
      const p = toPx(st);
      if (Math.hypot(p.x - start.x, p.y - start.y) <= r) picked.push(st.id);
    }
  } else if (mode === "lasso") {
    for (const st of state.stations) {
      const p = toPx(st);
      if (pointInPolygon(p, state.lasso)) picked.push(st.id);
    }
  }
  return picked;
}

function pointInPolygon(p, poly) {
  let inside = false;
  for (let i = 0, j = poly.length - 1; i < poly.length; j = i++) {
    const a = poly[i], b = poly[j];
    if ((a.y > p.y) !== (b.y > p.y) &&
        p.x < (b.x - a.x) * (p.y - a.y) / (b.y - a.y) + a.x) {
      inside = !inside;
    }
  }
  return inside;
}

// ---------------------------------------------------------------- mouse
canvas.addEventListener("mousedown", (e) => {
  const rect = canvas.getBoundingClientRect();
  const p = { x: e.clientX - rect.left, y: e.clientY - rect.top };
  if (e.shiftKey || e.button === 1) {
    state.drag = { pan: true, start: p, orig: { ...state.view } };
  } else if (state.mode === "lasso") {
    state.lasso = [p];
    state.drag = { lasso: true, start: p, cur: p };
  } else {
    state.drag = { start: p, cur: p };
  }
});
canvas.addEventListener("mousemove", (e) => {
  const rect = canvas.getBoundingClientRect();
  const p = { x: e.clientX - rect.left, y: e.clientY - rect.top };
  const d = state.drag;
  if (!d) return;
  if (d.pan) {
    state.view.ox = d.orig.ox + (p.x - d.start.x);
    state.view.oy = d.orig.oy + (p.y - d.start.y);
  } else if (d.lasso) {
    state.lasso.push(p);
    d.cur = p;
  } else {
    d.cur = p;
  }
  draw();
});
canvas.addEventListener("mouseup", async (e) => {
  const rect = canvas.getBoundingClientRect();
  const p = { x: e.clientX - rect.left, y: e.clientY - rect.top };
  const d = state.drag;
  state.drag = null;
  if (!d) return;
  if (d.pan) return draw();
  const moved = Math.hypot(p.x - d.start.x, p.y - d.start.y);
  if (moved < 4 && state.mode !== "lasso") {
    const st = hitTest(p.x, p.y);
    if (st) await onStationClick(st);
    draw();
    return;
  }
  const picked = selectInShape(state.mode, d.start, p);
  state.selected = new Set(picked);
  state.lasso = [];
  renderStatus();
  draw();
});
canvas.addEventListener("wheel", (e) => {
  e.preventDefault();
  const rect = canvas.getBoundingClientRect();
  const px = e.clientX - rect.left, py = e.clientY - rect.top;
  const before = toCoord(px, py);
  const factor = e.deltaY < 0 ? 1.12 : 1 / 1.12;
  state.view.scale = Math.min(40, Math.max(1.2, state.view.scale * factor));
  state.view.ox = px - before.lon * state.view.scale;
  state.view.oy = py - (100 - before.lat) * state.view.scale;
  draw();
}, { passive: false });

// ---------------------------------------------------------------- panels
async function onStationClick(st) {
  if (!state.blind.has(st.id)) {
    state.selected = new Set([st.id]);
    renderStatus();
    return;
  }
  const rid = state.currentRound ? state.currentRound.round_id : undefined;
  try {
    const dd = await api(`/api/drilldown?station=${st.id}${rid ? `&round=${rid}` : ""}`);
    renderDetail(dd);
  } catch (err) {
    renderDetail({ error: err.message });
  }
}

function renderStatus() {
  const el = document.getElementById("status");
  const r = state.currentRound;
  el.innerHTML = `
    <div class="kv">
      <span>站点总数</span><b>${state.stations.length}</b>
      <span>当前盲测站</span><b class="bad">${state.blind.size}</b>
      <span>圈选待处理</span><b class="warn">${state.selected.size}</b>
      <span>隔离车次实体</span><b>${r ? r.holdout_trip_count : "-"}</b>
      <span>训练样本（应不变）</span><b>${r ? r.n_eligible : "-"}</b>
      <span>排除边 / 跨区副本</span><b>${r ? `${r.n_excluded} / ${r.n_cross_replicas}` : "-"}</b>
      <span>泄漏副本 / 漏训</span>
      <b class="${r && r.leaked_replicas === 0 && r.missing_eligible === 0 ? "ok" : "bad"}">
        ${r ? `${r.leaked_replicas} / ${r.missing_eligible}` : "-"}</b>
      <span>参考训练最大误差</span>
      <b class="${r && r.ref_max_abs_diff <= 0.001 ? "ok" : "bad"}">
        ${r ? r.ref_max_abs_diff.toExponential(1) : "-"}</b>
      <span>本轮耗时（预算 1.8s）</span>
      <b class="${r && r.elapsed_s <= 1.8 ? "ok" : "bad"}">${r ? r.elapsed_s.toFixed(3) + " s" : "-"}</b>
    </div>
    ${state.selected.size ? `<div class="selection-info">已圈选 ${state.selected.size} 个站，点击“把圈中站设为盲测”应用</div>` : ""}`;
}

function renderRounds() {
  const el = document.getElementById("rounds");
  if (!state.rounds.length) { el.innerHTML = '<div class="small">尚无封存轮次</div>'; return; }
  el.innerHTML = state.rounds.map((r) => `
    <div class="round-row ${state.currentRound && state.currentRound.round_id === r.round_id ? "active" : ""}"
         data-round="${r.round_id}">
      <span>#${r.round_id} · K=${r.k} ${r.label ? `<span class="small">${r.label}</span>` : ""}</span>
      <span>
        <span class="pill ${r.leaked_replicas === 0 ? "train" : "blind"}">泄漏 ${r.leaked_replicas}</span>
        <span class="pill">${r.elapsed_s.toFixed(2)}s</span>
      </span>
    </div>`).join("");
  el.querySelectorAll(".round-row").forEach((row) => {
    row.addEventListener("click", () => loadRound(Number(row.dataset.round)));
  });
}

async function loadRound(rid) {
  const data = await api(`/api/round?id=${rid}`);
  state.currentRound = data.round;
  state.evaluation = data.evaluation;
  state.stationRegion = new Map(data.station_regions.map((x) => [x.station_id, x.region]));
  renderRounds();
  renderStatus();
  renderMetrics();
  draw();
}

function renderMetrics() {
  const el = document.getElementById("metrics");
  if (!state.evaluation.length) { el.innerHTML = '<div class="small">先跑一轮实训</div>'; return; }
  el.innerHTML = `<div class="scrollbox">` + state.evaluation.map((ev) => `
    <div class="metric-row" data-station="${ev.station_id}">
      <span>站 ${ev.station_id} <span class="small">区域 ${ev.region} · ${ev.n_points} 点</span></span>
      <span class="pill" style="background:${maeColor(ev.mae)}22;color:${maeColor(ev.mae)}">
        MAE ${ev.mae === null ? "-" : ev.mae.toFixed(4)}</span>
    </div>`).join("") + `</div>`;
  el.querySelectorAll(".metric-row").forEach((row) => {
    row.addEventListener("click", async () => {
      el.querySelectorAll(".metric-row").forEach((x) => x.classList.remove("active"));
      row.classList.add("active");
      const sid = Number(row.dataset.station);
      const rid = state.currentRound.round_id;
      const dd = await api(`/api/drilldown?station=${sid}&round=${rid}`);
      renderDetail(dd);
    });
  });
}

function renderDetail(dd) {
  const card = document.getElementById("detail-card");
  card.classList.remove("hidden");
  document.getElementById("detail-title").textContent =
    dd.error ? "单站对照" : `站 ${dd.station_id} 对照（轮次 #${dd.round_id} · 区域 ${dd.region}）`;
  const el = document.getElementById("detail");
  if (dd.error) { el.innerHTML = `<p class="bad">${dd.error}</p>`; return; }
  const rows = dd.isolated_trip_entities.flatMap((t) =>
    t.rows.map((r) => ({ trip: t.trip_id, ...r })));
  el.innerHTML = `
    <p>隔离实体 <b>${dd.isolated_trip_entities.length}</b> 个车次 ·
       预测点 <b>${rows.length}</b> 个 ·
       资格：<span class="pill ${dd.is_blind ? "blind" : "train"}">
       ${dd.is_blind ? "盲测（当前口径）" : "训练站"}</span></p>
    <p class="small">封存口径：盲站 ${dd.sealed_spec.blind_stations.length} 个 ·
       隔离车次 ${dd.sealed_spec.holdout_trip_count} 个</p>
    <div class="scrollbox">
      ${dd.isolated_trip_entities.map((t) => `
        <div class="entity">
          <div class="tid">原始车次 ${t.trip_id}</div>
          <table><thead><tr><th>边</th><th>邻站</th><th>实测</th><th>预测</th><th>误差</th></tr></thead>
          <tbody>${t.rows.map((r) => `
            <tr><td>${r.edge_id}</td><td>${r.dst_station}</td>
            <td>${r.actual.toFixed(4)}</td><td>${r.predicted.toFixed(4)}</td>
            <td>${r.abs_error.toFixed(4)}</td></tr>`).join("")}</tbody></table>
        </div>`).join("")}
    </div>
    <p class="small">该站当前参与训练的边：${dd.training_edges.length} 条
       （盲站应为 0；由训练移到盲测后此前复制的邻边会在后续轮次重新到达）</p>`;
}

// ---------------------------------------------------------------- controls
document.getElementById("select-mode").addEventListener("change", (e) => {
  state.mode = e.target.value;
  state.lasso = [];
  draw();
});
document.getElementById("run-btn").addEventListener("click", async () => {
  const k = Number(document.getElementById("k-input").value);
  const btn = document.getElementById("run-btn");
  btn.disabled = true; btn.textContent = "训练中…";
  try {
    const data = await post("/api/rounds", { k, label: `UI K=${k}` });
    state.rounds.push(data.round);
    await loadRound(data.round.round_id);
  } catch (err) {
    alert("实训失败：" + err.message);
  } finally {
    btn.disabled = false; btn.textContent = "跑一轮实训";
  }
});
document.getElementById("apply-blind-btn").addEventListener("click", async () => {
  if (!state.selected.size) return alert("先在地图上圈选站点");
  const union = new Set([...state.blind, ...state.selected]);
  const data = await post("/api/blind/select", { station_ids: [...union] });
  state.blind = new Set(data.blind_stations);
  state.selected.clear();
  state.evaluation = [];
  renderStatus(); renderMetrics(); draw();
  alert(`已更新盲测站 ${data.blind_stations.length} 个，隔离车次 ${data.holdout_trip_count} 个；旧轮次保持封存口径`);
});
document.getElementById("clear-blind-btn").addEventListener("click", async () => {
  const data = await post("/api/blind/reset", {});
  state.blind = new Set(data.blind_stations);
  state.selected.clear();
  renderStatus(); draw();
});
document.getElementById("manifest-btn").addEventListener("click", async () => {
  const k = Number(document.getElementById("k-input").value);
  const v = await post("/api/manifests", { k });
  alert(`清单 A/B 各 ${v.rows_A} / ${v.rows_B} 行\n` +
        `行集一致：${v.identical_row_sets}\n等于合格集：${v.equal_to_eligible}\n` +
        `泄漏行：${v.banned_rows_in_either.length} · 重复行：${v.duplicate_rows}`);
});

// ---------------------------------------------------------------- bootstrap
(async function init() {
  const data = await api("/api/stations");
  state.stations = data.stations;
  state.blind = new Set(data.blind);
  const roundsData = await api("/api/rounds");
  state.rounds = roundsData.rounds;
  renderRounds(); renderStatus(); renderMetrics();
  if (state.rounds.length) await loadRound(state.rounds.at(-1).round_id);
  draw();
})();
