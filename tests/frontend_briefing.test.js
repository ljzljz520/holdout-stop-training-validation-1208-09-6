const test = require("node:test");
const assert = require("node:assert");
const dom = require("./dom_brief_stub.js");

test("briefing workbench boots with model options and version chips", async () => {
  await dom.flush(60);
  const { elements } = dom;
  assert.ok(elements["brief-model"].innerHTML.includes("验收批次模型"));
  assert.ok(elements["brief-model"].innerHTML.includes("内置 β 基准模型"));
  assert.ok(elements["brief-list"].innerHTML.includes("BR-0001"));
  assert.ok(elements["brief-list"].innerHTML.includes("BR-0001-R2"));
});

test("demo load sets cutoff and preview renders station accounts and audit", async () => {
  const { elements } = dom;
  elements["brief-demo-btn"].dispatch("click");
  await dom.flush(60);

  // datetime-local round-trips the fixture cutoff in the runner's local zone.
  const cutoffValue = elements["brief-cutoff"].value;
  assert.match(cutoffValue, /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$/);
  assert.ok(Math.abs(new Date(cutoffValue).getTime() / 1000 - 1800057600) < 60);
  assert.ok(elements["brief-detail"].innerHTML.includes("已载入验收批次"));
  assert.ok(elements["brief-detail"].innerHTML.includes("事后补到 30"));
  assert.ok(elements["brief-detail"].innerHTML.includes("未答班次 16"));

  elements["brief-preview-btn"].dispatch("click");
  await dom.flush(80);

  assert.ok(elements["brief-audit"].textContent.includes("通过"));
  assert.ok(elements["brief-audit"].textContent.includes("7.45e-8"));
  assert.ok(elements["brief-audit"].textContent.includes("逐站对账：一致"));
  const summary = elements["brief-summary"].innerHTML;
  assert.ok(summary.includes("有效预测"));
  assert.ok(summary.includes('class="v ok">2<'));
  assert.ok(summary.includes('class="v bad">1<'));

  const stationsHtml = elements["brief-stations"].innerHTML;
  assert.ok(stationsHtml.includes("站 3"));
  assert.ok(stationsHtml.includes("站 87"));
  assert.ok(stationsHtml.includes("T5 75-100%"));
  // First station auto-detail shows the scored row and the preserved unanswered no.
  assert.ok(elements["brief-detail"].innerHTML.includes("B003-000"));
  assert.ok(elements["brief-detail"].innerHTML.includes("0.0321"));
  assert.ok(elements["brief-detail"].innerHTML.includes("B003-071"));
  assert.ok(elements["brief-detail"].innerHTML.includes("原班次号原样保留"));

  // Clicking the second station row re-renders its detail from the preview snapshot.
  elements["brief-stations"].fakeRows[1].dispatch("click");
  await dom.flush(40);
  const detail = elements["brief-detail"].innerHTML;
  assert.ok(detail.includes("B087-000"));
  assert.ok(detail.includes("0.6200"));
  assert.ok(detail.includes("缺观测"));
  assert.ok(elements["brief-stations"].fakeRows[1].dataset.station === "87");

  const reqs = dom.requests().map((r) => `${r.method} ${r.url}`);
  assert.ok(reqs.includes("POST /api/briefings/preview"));
});

test("publish original reopens by id, revise renders comparison, download works", async () => {
  const { elements } = dom;
  elements["brief-publish-btn"].dispatch("click");
  await dom.flush(120);

  assert.ok(dom.alerts().some((m) => m.includes("原版简报已发布：BR-0001")));
  assert.strictEqual(elements["brief-open-id"].value, "BR-0001");
  // Publish then auto-open replaces the banner with the reopen context.
  assert.ok(elements["brief-audit"].textContent.includes("已调出 BR-0001"));
  assert.ok(elements["brief-audit"].textContent.includes("版本链 BR-0001"));
  assert.ok(elements["brief-detail"].innerHTML.includes("B003-000"));
  const urlsAfterPublish = dom.requests().map((r) => r.url);
  assert.ok(urlsAfterPublish.some((u) => u === "/api/briefings/publish"));
  assert.ok(urlsAfterPublish.some((u) => u === "/api/briefings/BR-0001"));
  assert.ok(urlsAfterPublish.some((u) => u.includes("/rows?station=3")));

  elements["brief-revise-btn"].dispatch("click");
  await dom.flush(120);

  assert.ok(dom.alerts().some((m) => m.includes("修订版已发布：BR-0001-R2")));
  const cmp = elements["brief-compare"].innerHTML;
  assert.ok(cmp.includes("原版 BR-0001 ↔ 修订 BR-0001-R2 对照"));
  assert.ok(cmp.includes("原版冻结证据"));
  assert.ok(cmp.includes("stub-sha-or"));
  assert.ok(cmp.includes('brief-delta-pos">+1<'));
  // The unanswered numbers stay aligned across the two versions.
  assert.ok(cmp.includes("未答班次号冻结核对"));
  assert.ok(cmp.includes("两版一致，原样冻结"));
  assert.ok(cmp.includes("B003-071"));
  assert.strictEqual(elements["brief-open-id"].value, "BR-0001-R2");

  // Clicking a station after a revision drills into the revision id rather
  // than reusing the stale in-memory preview from the original publish.
  const r2RowsBefore = dom.requests()
    .filter((r) => r.url.startsWith("/api/briefings/BR-0001-R2/rows")).length;
  elements["brief-stations"].fakeRows[0].dispatch("click");
  await dom.flush(80);
  const r2RowsAfter = dom.requests()
    .filter((r) => r.url.startsWith("/api/briefings/BR-0001-R2/rows")).length;
  assert.ok(r2RowsAfter > r2RowsBefore);
  assert.ok(elements["brief-detail"].innerHTML.includes("B003-000"));

  elements["brief-compare-btn"].dispatch("click");
  await dom.flush(60);
  // openId currently holds BR-0001-R2; the compare button normalizes to the
  // root original so the server returns original -> latest revision orientation.
  assert.ok(dom.requests().some((r) => r.url === "/api/briefings/BR-0001/compare"));

  elements["brief-download-btn"].dispatch("click");
  await dom.flush(60);
  assert.ok(dom.requests().some((r) => r.url === "/api/briefings/BR-0001-R2/download"));
  assert.ok(dom.anchorDownloads().includes("BR-0001-R2.json"));

  // Typing an id and pressing the open button reopens that numbered version.
  elements["brief-open-id"].value = "BR-0001";
  elements["brief-open-btn"].dispatch("click");
  await dom.flush(80);
  assert.ok(dom.requests().filter((r) => r.url === "/api/briefings/BR-0001").length >= 2);
  assert.strictEqual(elements["brief-open-id"].value, "BR-0001");
});

test("version chips reopen their numbered brief", async () => {
  const { elements } = dom;
  const before = dom.requests().filter((r) => r.url === "/api/briefings/BR-0001").length;
  elements["brief-list"].fakeRows[0].dispatch("click");
  await dom.flush(100);
  const after = dom.requests().filter((r) => r.url === "/api/briefings/BR-0001").length;
  assert.ok(after > before);
  assert.strictEqual(elements["brief-open-id"].value, "BR-0001");
});

test("import button wires to the hidden file input without throwing", async () => {
  const { elements } = dom;
  let clicked = false;
  elements["brief-import-file"].click = () => { clicked = true; };
  elements["brief-import-btn"].dispatch("click");
  await dom.flush(20);
  assert.ok(clicked);
});
