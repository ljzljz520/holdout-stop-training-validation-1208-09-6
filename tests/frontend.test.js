const test = require("node:test");
const assert = require("node:assert");
const dom = require("./dom_stub.js");

test("frontend bootstraps, runs a round and renders panels", async () => {
  await dom.flush();
  const { elements } = dom;
  assert.ok(elements["status"].innerHTML.includes("站点总数"));
  assert.ok(elements["rounds"].innerHTML.includes("K=4"));
  assert.ok(elements["metrics"].innerHTML.includes("MAE"));
});

test("rectangle selection marks stations and blind apply updates state", async () => {
  const { elements } = dom;
  const canvas = elements["map"];
  // drag a rectangle covering the top-left area
  canvas.dispatch("mousedown", {
    button: 0, shiftKey: false,
    clientX: 30, clientY: 30,
    preventDefault() {},
  });
  canvas.dispatch("mousemove", { clientX: 200, clientY: 200, preventDefault() {} });
  canvas.dispatch("mouseup", { clientX: 200, clientY: 200, preventDefault() {} });
  assert.ok(elements["status"].innerHTML.includes("圈选待处理"));
  elements["apply-blind-btn"].dispatch("click");
  await dom.flush();
  assert.ok(dom.getAlerts().some((m) => m.includes("隔离车次")));
  elements["clear-blind-btn"].dispatch("click");
  await dom.flush();
  assert.ok(elements["status"].innerHTML.includes("当前盲测站"));
});

test("clicking a blind station opens actual-vs-predicted drilldown", async () => {
  const { elements, stations, blind } = dom;
  const canvas = elements["map"];
  // mirror the app's projection for the first blind station (view ox=oy=30, scale=7.2)
  const sid = [...blind][0];
  const st = stations[sid];
  const px = 30 + st.lon * 7.2;
  const py = 30 + (100 - st.lat) * 7.2;
  const ev = { button: 0, shiftKey: false, clientX: px, clientY: py, preventDefault() {} };
  canvas.dispatch("mousedown", ev);
  canvas.dispatch("mousemove", ev);
  canvas.dispatch("mouseup", ev);
  await dom.flush();
  const detail = elements["detail"];
  assert.ok(detail.innerHTML.includes("T000001"));
  assert.ok(detail.innerHTML.includes("实测"));
  assert.ok(detail.innerHTML.includes("预测"));
});

test("manifest button reports identical leak-free manifests", async () => {
  const { elements } = dom;
  elements["manifest-btn"].dispatch("click");
  await dom.flush();
  assert.ok(dom.getAlerts().some((m) => m.includes("行集一致：true")));
  assert.ok(dom.getAlerts().some((m) => m.includes("泄漏行：0")));
});
