"use strict";
/* 到站预测简报工作台：截止时刻预览 -> 发布原版（编号可重开）-> 迟到资料修订 -> 对照复查。
   全部逻辑包在 IIFE 里，避免与主地图 app.js 的顶层绑定冲突。 */
(function () {
  const $ = (id) => document.getElementById(id);

  const TIER_COLORS = ["#4ade80", "#a3e635", "#fbbf24", "#fb923c", "#f87171"];
  const TIER_NAMES = ["T1 0-10%", "T2 10-25%", "T3 25-50%", "T4 50-75%", "T5 75-100%"];
  const PROB_TOL = 0.00025;

  const ui = {
    cutoff: $("brief-cutoff"),
    model: $("brief-model"),
    demoBtn: $("brief-demo-btn"),
    previewBtn: $("brief-preview-btn"),
    publishBtn: $("brief-publish-btn"),
    openId: $("brief-open-id"),
    openBtn: $("brief-open-btn"),
    reviseBtn: $("brief-revise-btn"),
    compareBtn: $("brief-compare-btn"),
    downloadBtn: $("brief-download-btn"),
    importBtn: $("brief-import-btn"),
    importFile: $("brief-import-file"),
    audit: $("brief-audit"),
    summary: $("brief-summary"),
    stations: $("brief-stations"),
    detail: $("brief-detail"),
    compare: $("brief-compare"),
    list: $("brief-list"),
  };

  const state = {
    scenario: null,
    preview: null,
    mode: "idle",            // "preview" uses in-memory snapshot; "view" fetches by id
    currentId: null,
    currentView: null,
    rounds: [],
  };

  async function api(url, opts) {
    const res = await fetch(url, opts);
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
    return data;
  }
  const post = (url, body) => api(url, {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });

  // ------------------------------------------------------------- time/model
  function epochToLocalInput(sec) {
    const d = new Date(sec * 1000);
    const p = (n) => String(n).padStart(2, "0");
    return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`
      + `T${p(d.getHours())}:${p(d.getMinutes())}`;
  }
  function localInputToEpoch(v) {
    return Math.floor(new Date(v).getTime() / 1000);
  }

  function selectedModelSpec() {
    const v = ui.model.value;
    if (v === "scenario") return state.scenario ? state.scenario.model : null;
    if (v === "builtin") return { source: "builtin" };
    if (v.startsWith("round:")) return { source: "round", round_id: Number(v.slice(6)) };
    return null;
  }

  function buildRequest(cutoffEpoch) {
    if (!state.scenario) throw new Error("请先载入验收批次，或通过 API 提供批次数据");
    return {
      cutoff: cutoffEpoch,
      model_state: selectedModelSpec(),
      title: "到站预测简报",
      editor: "值班编辑",
      roster: state.scenario.roster,
      prediction_messages: state.scenario.prediction_messages,
      arrivals: state.scenario.arrivals_base,
    };
  }

  // ------------------------------------------------------------- rendering
  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, (c) => (
      { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }
  function fmtP(p) { return p === null || p === undefined ? "-" : Number(p).toFixed(4); }
  function fmtClock(sec) {
    if (sec === null || sec === undefined) return "-";
    const d = new Date(Number(sec) * 1000);
    const p = (n) => String(n).padStart(2, "0");
    return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
  }
  function fmtFull(sec) {
    if (sec === null || sec === undefined) return "-";
    const d = new Date(Number(sec) * 1000);
    const p = (n) => String(n).padStart(2, "0");
    return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} `
      + `${p(d.getHours())}:${p(d.getMinutes())}`;
  }

  function renderAudit(audit, extra) {
    if (!audit) { ui.audit.className = "brief-audit"; ui.audit.textContent = ""; return; }
    const ok = audit.tol_ok && audit.reconcile_ok;
    ui.audit.className = "brief-audit " + (ok ? "ok" : "bad");
    const lines = [];
    lines.push(`逐站独立标尺复查：对比 ${audit.n_compared ?? "-"} 个有效班次，`
      + `延误概率最大偏差 ${audit.max_prob_diff === undefined ? "-" : Number(audit.max_prob_diff).toExponential(2)}`
      + `（上限 ${PROB_TOL}）→ ${audit.tol_ok ? "通过" : "超限"}`);
    lines.push(`分档汇总逐站对账：${audit.reconcile_ok ? "一致" : "不一致"}`);
    if (audit.merge_counters) {
      const c = audit.merge_counters;
      lines.push(`两分区消息合并：收到 ${c.messages} 条，截稿后过滤 ${c.filtered_after_cutoff?.answer ?? 0} 应答 / `
        + `${c.filtered_after_cutoff?.arrival ?? 0} 实到，重复报告 ${c.duplicate_reports} 条，`
        + `去重后实到 ${c.distinct_reports} 条`);
    }
    if (extra) lines.push(extra);
    ui.audit.textContent = lines.join("\n");
  }

  function renderSummary(totals, binsTotal) {
    const cards = [
      ["班次总数", totals.scheduled],
      ["有效预测", totals.valid, "ok"],
      ["未作答（保留原班号）", totals.unanswered, totals.unanswered ? "bad" : "ok"],
      ["实到记录", totals.actual],
      ["迟到", totals.late, totals.late ? "bad" : "ok"],
      ["提前到站", totals.early],
    ];
    ui.summary.innerHTML = cards.map(([k, v, cls]) =>
      `<div class="brief-stat"><span class="k">${k}</span>`
      + `<span class="v ${cls || ""}">${v}</span></div>`).join("")
      + `<div class="brief-stat"><span class="k">概率分档 T1..T5</span>`
      + `<span class="v" style="font-size:13px">${(binsTotal || []).join(" / ")}</span></div>`;
  }

  function binBar(bins) {
    const total = bins.reduce((a, b) => a + b, 0) || 1;
    const segs = bins.map((n, i) => n
      ? `<i style="width:${(100 * n / total).toFixed(1)}%;background:${TIER_COLORS[i]}" title="${TIER_NAMES[i]}: ${n} 班"></i>`
      : "").join("");
    return `<div class="brief-binbar">${segs}</div>`;
  }

  function binLegend(bins) {
    return `<div class="brief-bin-legend">${TIER_NAMES.map((n, i) =>
      `<span><i style="background:${TIER_COLORS[i]}"></i>${n} ${bins[i] || 0}</span>`).join("")}</div>`;
  }

  function globalBinLegend() {
    return `<div class="brief-bin-legend brief-global-bin-legend">${TIER_NAMES.map((n, i) =>
      `<span><i style="background:${TIER_COLORS[i]}"></i>${n}</span>`).join("")}</div>`;
  }

  function renderStationTable(stations, activeSid) {
    ui.stations.innerHTML = globalBinLegend() + stations.map((sb) => `
      <div class="brief-station-row ${activeSid === sb.station_id ? "active" : ""}"
           data-station="${sb.station_id}">
        <span class="sid">站 ${sb.station_id}${sb.obs_missing ? ' <span class="pill blind">缺观测</span>' : ""}</span>
        <span class="num ok" title="有效预测">${sb.n_valid}</span>
        <span class="num ${sb.n_unanswered ? "bad" : ""}" title="未作答">${sb.n_unanswered}</span>
        <span class="num" title="实到记录">${sb.n_actual}</span>
        <span class="num ${sb.n_late ? "warn" : ""}" title="迟到">${sb.n_late}</span>
        ${binBar(sb.bins)}
      </div>`).join("");
    ui.stations.querySelectorAll(".brief-station-row").forEach((row) => {
      row.addEventListener("click", () => {
        const sid = Number(row.dataset.station);
        const sb = stations.find((x) => x.station_id === sid);
        if (state.mode === "preview" && state.preview) {
          const full = state.preview.stations.find((x) => x.station_id === sid);
          renderStationDetail(sid, full.rows, full || sb);
        } else if (state.currentId) {
          api(`/api/briefings/${encodeURIComponent(state.currentId)}/rows?station=${sid}&limit=5000`)
            .then((data) => renderStationDetail(sid, data.rows, sb))
            .catch((err) => { ui.detail.innerHTML = `<p class="bad">${esc(err.message)}</p>`; });
        }
        renderStationTable(stations, sid);
      });
    });
  }

  function renderStationDetail(sid, rows, stat) {
    const unans = (stat && stat.unanswered) || [];
    ui.detail.innerHTML = `<div class="small" style="margin-bottom:6px">站 ${sid} · `
      + `有效 ${stat ? stat.n_valid : rows.filter((r) => r.status === "valid").length} · `
      + `未答 ${unans.length} · 实到 ${stat ? stat.n_actual : "-"} · 迟到 ${stat ? stat.n_late : "-"}</div>`
      + binBar(stat ? stat.bins : [0, 0, 0, 0, 0])
      + binLegend(stat ? stat.bins : [0, 0, 0, 0, 0])
      + rows.map((r) => {
        if (r.status === "unanswered") {
          return `<div class="brief-row-card unanswered">
            <div class="tid">未答班次 ${esc(r.trip_no)}</div>
            <div class="small">截至截稿没有分区预测结果，原班次号原样保留；${r.last_bus ? "末班车 · " : ""}${r.obs_missing ? "缺观测站 · " : ""}该站未出预测，原版中不动。</div>
          </div>`;
        }
        const tier = r.bin == null ? "-" : TIER_NAMES[r.bin];
        const tierColor = r.bin == null ? "#64748b" : TIER_COLORS[r.bin];
        return `<div class="brief-row-card">
          <div class="tid">班次 ${esc(r.trip_no)}
            <span class="brief-tier-pill" style="background:${tierColor}22;color:${tierColor}">${tier}</span>
            <span class="pill">延误概率 ${fmtP(r.p_delay)}</span>
            ${r.last_bus ? '<span class="pill warn">末班车</span>' : ""}
            ${r.obs_missing ? '<span class="pill blind">缺观测</span>' : ""}
          </div>
          <table><thead><tr><th>计划到站</th><th>预测延误(分)</th><th>σ</th><th>实到延误(秒)</th><th>状态</th><th>报告号</th></tr></thead>
          <tbody><tr>
            <td>${fmtClock(r.scheduled_at)}</td><td>${r.mu_delay === null ? "-" : Number(r.mu_delay).toFixed(2)}</td>
            <td>${r.sigma_eff === null ? "-" : Number(r.sigma_eff).toFixed(2)}</td>
            <td>${r.arrival_delay_s === null ? "-" : r.arrival_delay_s}</td>
            <td>${r.is_late === true ? '<span class="bad">迟到</span>' : r.is_late === false ? "准点/早到" : "无实到"}</td>
            <td>${esc(r.report_id || "-")}</td>
          </tr></tbody></table>
        </div>`;
      }).join("")
      + (unans.length && !rows.some((r) => r.status === "unanswered")
        ? `<div class="brief-row-card unanswered"><div class="tid">未答班次号</div><div>${unans.map(esc).join("、")}</div></div>`
        : "");
  }

  function renderCompare(cmp) {
    if (!cmp) { ui.compare.innerHTML = ""; return; }
    const dcls = (v) => (v > 0 ? "brief-delta-pos" : v < 0 ? "brief-delta-neg" : "");
    const freeze = `<div class="brief-freeze">原版冻结证据：${esc(cmp.original_id)} · `
      + `内容哈希 ${esc((cmp.original_sha256 || "").slice(0, 16))}… · 原版行只增不改，`
      + `对照涉及 ${cmp.n_stations} 个站，其中 ${cmp.changed_stations.length} 个站账目变化（迟到补报只进修订版）。</div>`;
    const head = `<table class="brief-compare-table"><thead><tr>
      <th>站</th><th>原版有效</th><th>修订有效</th><th>原版未答</th><th>修订未答</th>
      <th>原版实到</th><th>修订实到</th><th>Δ实到</th><th>原版迟到</th><th>修订迟到</th><th>Δ迟到</th>
      </tr></thead><tbody>`;
    const body = cmp.stations.map((s) => `<tr>
      <td>站 ${s.station_id}</td>
      <td>${s.a.n_valid}</td><td>${s.b.n_valid}</td>
      <td>${s.a.n_unanswered}</td><td>${s.b.n_unanswered}</td>
      <td>${s.a.n_actual}</td><td>${s.b.n_actual}</td>
      <td class="${dcls(s.delta.n_actual)}">${s.delta.n_actual > 0 ? "+" : ""}${s.delta.n_actual}</td>
      <td>${s.a.n_late}</td><td>${s.b.n_late}</td>
      <td class="${dcls(s.delta.n_late)}">${s.delta.n_late > 0 ? "+" : ""}${s.delta.n_late}</td>
    </tr>`).join("");
    const binRow = `<tr><td>分档合计</td>`
      + cmp.bins_a.map((n) => `<td>${n}</td>`).join("")
      + cmp.bins_b.map((n) => `<td>${n}</td>`).join("")
      + `</tr>`;
    const freezeUnanswered = cmp.stations
      .filter((s) => (s.unanswered_a || []).length || (s.unanswered_b || []).length)
      .map((s) => {
        const same = JSON.stringify(s.unanswered_a || []) === JSON.stringify(s.unanswered_b || []);
        return `<div class="brief-freeze-line">站 ${s.station_id} 未答班号：`
          + `<span class="${same ? "ok" : "bad"}">${same ? "两版一致，原样冻结" : "两版不一致"}</span> `
          + `<code>${esc((s.unanswered_b || []).join("、") || "（无）")}</code></div>`;
      }).join("");
    ui.compare.innerHTML = `<h3>原版 ${esc(cmp.a_id)} ↔ 修订 ${esc(cmp.b_id)} 对照</h3>`
      + freeze + head + body + binRow + `</tbody></table>`
      + (freezeUnanswered ? `<div class="brief-freeze-unanswered"><h4>未答班次号冻结核对</h4>${freezeUnanswered}</div>` : "");
  }

  function renderVersionList(briefs) {
    if (!briefs.length) {
      ui.list.innerHTML = '<span class="small">版本库为空：先载入批次、预览并发布原版。</span>';
      return;
    }
    ui.list.innerHTML = briefs.map((b) => `
      <span class="brief-version-chip ${b.kind}" data-id="${esc(b.id)}">
        ${esc(b.id)}${b.kind === "revision" ? '<span class="kind">修订</span>' : '<span class="kind">原版</span>'}
        <span class="small"> · 截稿 ${fmtFull(b.cutoff)}</span></span>`).join("");
    ui.list.querySelectorAll(".brief-version-chip").forEach((chip) => {
      chip.addEventListener("click", () => openBrief(chip.dataset.id));
    });
  }

  // ------------------------------------------------------------- actions
  async function loadVersionList() {
    try {
      const data = await api("/api/briefings");
      renderVersionList(data.briefs);
    } catch (err) {
      ui.list.innerHTML = `<span class="bad">版本库读取失败：${esc(err.message)}</span>`;
    }
  }

  async function loadModelOptions() {
    try {
      const data = await api("/api/rounds");
      state.rounds = data.rounds || [];
    } catch (_) { state.rounds = []; }
    const roundOpts = state.rounds.map((r) =>
      `<option value="round:${r.round_id}">封存轮次 #${r.round_id} · K=${r.k}</option>`).join("");
    ui.model.innerHTML = `<option value="scenario">验收批次模型（随批次冻结）</option>`
      + `<option value="builtin">内置 β 基准模型（K=4）</option>` + roundOpts;
    ui.model.value = "scenario";
  }

  function loadDemo() {
    api("/api/briefings/demo-scenario").then((sc) => {
      state.scenario = sc;
      state.preview = null;
      ui.cutoff.value = epochToLocalInput(sc.cutoff);
      ui.model.value = "scenario";
      ui.compare.innerHTML = "";
      ui.detail.innerHTML = `<div class="small">已载入验收批次：${sc.roster.length} 个班次、`
        + `基础实到 ${sc.arrivals_base.length} 条（含提前上报 ${sc.injected.early_reports}）、`
        + `事后补到 ${sc.injected.late_supplements} 条暂存待修订；未答班次 ${sc.unanswered_trip_nos.length} 个。`
        + `截止时刻已设为 ${epochToLocalInput(sc.cutoff)}，点击“按站预览”。</div>`;
      ui.audit.className = "brief-audit";
      ui.audit.textContent = "";
      ui.summary.innerHTML = "";
      ui.stations.innerHTML = "";
    }).catch((err) => alert("载入验收批次失败：" + err.message));
  }

  async function doPreview() {
    const cutoff = localInputToEpoch(ui.cutoff.value);
    if (!Number.isFinite(cutoff)) return alert("请先设定截止时刻");
    ui.previewBtn.disabled = true; ui.previewBtn.textContent = "预览中…";
    try {
      const snap = await post("/api/briefings/preview", buildRequest(cutoff));
      state.preview = snap;
      state.mode = "preview";
      state.currentId = null;
      renderAudit(snap.audit);
      renderSummary(snap.totals, snap.bins_total);
      renderStationTable(snap.stations, null);
      if (snap.stations.length) renderStationDetail(snap.stations[0].station_id, snap.stations[0].rows, snap.stations[0]);
    } catch (err) {
      ui.audit.className = "brief-audit bad";
      ui.audit.textContent = "预览失败：" + err.message;
      alert("预览失败：" + err.message);
    } finally {
      ui.previewBtn.disabled = false; ui.previewBtn.textContent = "按站预览";
    }
  }

  async function doPublish() {
    const cutoff = localInputToEpoch(ui.cutoff.value);
    if (!Number.isFinite(cutoff)) return alert("请先设定截止时刻");
    ui.publishBtn.disabled = true; ui.publishBtn.textContent = "发布中…";
    try {
      const data = await post("/api/briefings/publish", buildRequest(cutoff));
      const id = data.brief.id;
      state.preview = data.snapshot;
      renderAudit(data.snapshot.audit, `原版已发布，编号 ${id}：凭此编号可随时重新调出；原版内容已冻结。`);
      renderSummary(data.snapshot.totals, data.snapshot.bins_total);
      renderStationTable(data.snapshot.stations, null);
      ui.openId.value = id;
      await loadVersionList();
      await openBrief(id);
      alert(`原版简报已发布：${id}\n凭编号可随时重新调出；迟到资料之后只能出修订版。`);
    } catch (err) {
      alert("发布失败：" + err.message);
    } finally {
      ui.publishBtn.disabled = false; ui.publishBtn.textContent = "确认无误，发布原版";
    }
  }

  async function openBrief(id) {
    id = (id || ui.openId.value || "").trim();
    if (!id) return alert("请输入简报编号，如 BR-0001");
    try {
      const view = await api(`/api/briefings/${encodeURIComponent(id)}`);
      state.currentId = view.brief.id;
      state.currentView = view;
      state.mode = "view";
      ui.openId.value = view.brief.id;
      renderAudit(view.audit, `已调出 ${view.brief.id}（${view.brief.kind}，截稿 ${fmtFull(view.brief.cutoff)}，`
        + `版本链 ${view.chain.map((c) => c.id).join(" → ")}）。`);
      renderSummary(view.totals, null);
      renderStationTable(view.stations, null);
      if (view.stations.length) {
        const sb = view.stations[0];
        const rows = await api(`/api/briefings/${encodeURIComponent(id)}/rows?station=${sb.station_id}&limit=5000`);
        renderStationDetail(sb.station_id, rows.rows, sb);
      }
      await loadVersionList();
      ui.list.querySelectorAll(".brief-version-chip").forEach((c) => {
        c.classList.toggle("active", c.dataset.id === view.brief.id);
      });
    } catch (err) {
      alert("调出失败：" + err.message);
    }
  }

  async function doRevise() {
    if (!state.currentId) return alert("请先发布或调出一个原版编号");
    if (!state.scenario) return alert("修订演示需要先“载入验收批次”，其中带有 30 条事后补到记录");
    ui.reviseBtn.disabled = true; ui.reviseBtn.textContent = "修订中…";
    try {
      const body = {
        cutoff: state.scenario.revision_cutoff,
        added_arrivals: state.scenario.added_arrivals,
        editor: "值班编辑",
        title: "到站预测简报（修订版：事后补到）",
      };
      const data = await post(`/api/briefings/${encodeURIComponent(state.currentId)}/revise`, body);
      state.currentId = data.brief.id;
      state.mode = "view";
      state.currentView = { brief: data.brief, stations: data.snapshot.stations,
        totals: data.snapshot.totals, audit: data.snapshot.audit };
      ui.openId.value = data.brief.id;
      renderAudit(data.snapshot.audit,
        `修订版 ${data.brief.id} 已生成；原版 ${data.compare.original_id} 保持冻结，补到记录只进本版。`);
      renderSummary(data.snapshot.totals, data.snapshot.bins_total);
      renderStationTable(data.snapshot.stations, null);
      const first = data.snapshot.stations[0];
      if (first) {
        const rows = await api(`/api/briefings/${encodeURIComponent(data.brief.id)}`
          + `/rows?station=${first.station_id}&limit=5000`);
        renderStationDetail(first.station_id, rows.rows, first);
      }
      renderCompare(data.compare);
      await loadVersionList();
      alert(`修订版已发布：${data.brief.id}\n对照见下方；原版未答站点与班次号原封不动。`);
    } catch (err) {
      alert("修订失败：" + err.message);
    } finally {
      ui.reviseBtn.disabled = false; ui.reviseBtn.textContent = "迟到资料出修订版";
    }
  }

  function rootIdOf(id) {
    return String(id || "").trim().replace(/-R\d+$/, "");
  }

  async function doCompare() {
    const id = rootIdOf(ui.openId.value || state.currentId || "");
    if (!id) return alert("请先调出原版编号");
    try {
      const cmp = await api(`/api/briefings/${encodeURIComponent(id)}/compare`);
      renderCompare(cmp);
      ui.compare.scrollIntoView({ behavior: "smooth", block: "start" });
    } catch (err) {
      alert("对照失败：" + err.message);
    }
  }

  async function doDownload() {
    const id = (ui.openId.value || state.currentId || "").trim();
    if (!id) return alert("请先调出要下载的简报编号");
    try {
      const res = await fetch(`/api/briefings/${encodeURIComponent(id)}/download`);
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url; a.download = `${id}.json`;
      document.body.appendChild(a); a.click(); a.remove();
      URL.revokeObjectURL(url);
    } catch (err) {
      alert("下载失败：" + err.message);
    }
  }

  function doImportFile(file) {
    const reader = new FileReader();
    reader.onload = async () => {
      try {
        const bundle = JSON.parse(String(reader.result));
        const meta = await post("/api/briefings/import", bundle);
        await loadVersionList();
        ui.openId.value = meta.id;
        await openBrief(meta.id);
        alert(`原版包已按编号 ${meta.id} 重新打开`);
      } catch (err) {
        alert("导入失败：" + err.message);
      }
    };
    reader.readAsText(file);
  }

  // ------------------------------------------------------------- wire+boot
  ui.demoBtn.addEventListener("click", loadDemo);
  ui.previewBtn.addEventListener("click", doPreview);
  ui.publishBtn.addEventListener("click", doPublish);
  ui.openBtn.addEventListener("click", () => openBrief());
  ui.reviseBtn.addEventListener("click", doRevise);
  ui.compareBtn.addEventListener("click", doCompare);
  ui.downloadBtn.addEventListener("click", doDownload);
  ui.importBtn.addEventListener("click", () => ui.importFile.click());
  ui.importFile.addEventListener("change", () => {
    if (ui.importFile.files && ui.importFile.files[0]) doImportFile(ui.importFile.files[0]);
  });
  ui.openId.addEventListener("keydown", (e) => { if (e.key === "Enter") openBrief(); });

  loadModelOptions();
  loadVersionList();
})();
