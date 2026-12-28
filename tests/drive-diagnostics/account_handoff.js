"use strict";
// Both views run the shipped app.js. Only the DOM, cross-tab delivery and
// the timing and loss of already-received HTTP replies are controlled here.
const assert = require("node:assert/strict");
const vm = require("node:vm");
const fs = require("node:fs");
const origin = "http://127.0.0.1:" + process.argv[2];
const {next, original} = JSON.parse(fs.readFileSync(0, "utf8"));
const mode = process.argv[3];
const fallback = mode === "focus" || mode === "restore";
const tick = () => new Promise(resolve => setImmediate(resolve));
function latch() {
  let signal;
  const ready = new Promise(resolve => { signal = resolve; });
  return {ready, signal};
}
const partial = latch(), received = latch(), deliver = latch(), checking = latch(), confirm = latch();
const stale = latch(), releaseStale = latch();
const channels = [];
let holdCheck = false, earlierPending = false, droppedResetCheck = false;
const resets = [];
class Channel {
  constructor(name) {
    assert.equal(name, "drive-tester-session");
    channels.push(this);
  }
  postMessage(data) {
    assert.equal(data, "signed-out");
    if (fallback) return;
    for (const receiver of channels) {
      if (receiver === this) continue;
      // Deliver the busy-reset notice after the terminal reply reaches the
      // tab. Its unchanged session must still be pending at the next notice.
      if (mode === "overlap" && resets.length === 1) {
        received.ready.then(() => receiver.onmessage({data}));
      } else receiver.onmessage({data});
    }
  }
}
function element() {
  return {
    value:"", defaultValue:"", textContent:"", children:[], dataset:{}, inert:true,
    addEventListener(name, fn) { this[name] = fn; },
    setAttribute() {}, removeAttribute(name) { delete this[name]; },
    add(item) { this.children.push(item); }, append(...items) { this.children.push(...items); },
    replaceChildren(...items) { this.children = items; this.value = ""; }
  };
}
async function tab(source, cookie, first) {
  const elements = new Map(), events = {};
  function el(id) {
    if (!elements.has(id)) elements.set(id, element());
    return elements.get(id);
  }
  const controls = ["clear-local-session", "connection", "browse", "iso-catalog", "iso-frame"].map(el);
  const ui = vm.createContext({
    document:{getElementById:el, createElement:element,
      querySelectorAll:s => s === "button, select" ? controls : []},
    Option:function(text, value) { this.text = text; this.value = value; },
    URL, AbortSignal, setTimeout, clearTimeout, BroadcastChannel:Channel,
    addEventListener(name, fn) { events[name] = fn; },
    async fetch(path, init) {
      assert.ok(["/session", "/action"].includes(path));
      const action = init.body && JSON.parse(init.body).action;
      const hold = first && path === "/session" && holdCheck;
      const earlier = mode === "overlap" && first && path === "/session" && !hold && resets.length === 1;
      const response = await fetch(origin + path, {...init, redirect:"error",
        headers:{...init.headers, Cookie:cookie, Origin:origin}});
      const body = await response.json();
      if (action === "clearLocalSession") resets.push([response.status, body.reasonCodes]);
      const committed = action === "clearLocalSession" && response.ok;
      if (committed && (mode === "lost-reply" || mode === "lost-both")) throw new Error("lost reset response");
      if (!first && path === "/session" && mode === "lost-both" && resets.length === 2 && !droppedResetCheck) {
        droppedResetCheck = true;
        throw new Error("lost reset check");
      }
      if (first && action === "verifiedReadProgress" && body.bytesRead > 0) partial.signal();
      return {ok:response.ok, status:response.status, headers:response.headers, async json() {
        if (committed && mode === "lost-body") throw new SyntaxError("missing reset body");
        if (earlier) {
          earlierPending = true;
          stale.signal();
          await releaseStale.ready;
          earlierPending = false;
        }
        if (hold) {
          checking.signal();
          await confirm.ready;
          if (mode === "unavailable") throw new Error("lost session reply");
        }
        if (first && action === "verifiedReadProgress" && body.state === "closed") {
          assert.equal(body.result.isSuccess, true);
          assert.equal(body.result.artifactId, "artifact-1");
          received.signal();
          await deliver.ready;
        }
        return body;
      }};
    }
  });
  const get = code => vm.runInContext(code, ui);
  get(source);
  while (el("tester").inert) await tick();
  return {el, get, ui, controls, events};
}
async function main() {
  const home = await fetch(origin + "/", {redirect:"error"});
  const cookie = home.headers.get("set-cookie").split(";")[0];
  await home.text();
  const source = await (await fetch(origin + "/app.js", {headers:{Cookie:cookie}, redirect:"error"})).text();
  const a = await tab(source, cookie, true);
  let b = await tab(source, cookie, false);
  const initial = a.get("csrf");
  assert.ok(initial && initial === b.get("csrf"));
  a.el("connection").value = "conn-1";
  a.ui.renderRetainedArtifact(original, "iso", "publicationRevision");
  a.el("graph-invocation-ref").value = "old-graph";
  a.get("selected = {assetId:'selection-1'}; continuationToken = 'old-page'; pageReceipt = 'old-receipt'");
  const reading = a.ui.run("verifiedRead", {
    connectionId:"conn-1", retainedArtifactId:"artifact-1", purpose:"diagnostic"
  });
  await partial.ready;
  await b.ui.clearLocalSession();
  assert.deepEqual(resets, [[409, ["engine_read_in_progress"]]]);
  assert.equal(b.get("csrf") === initial, true);
  assert.equal(b.el("clear-local-session").disabled, false);
  await received.ready;
  if (mode === "overlap") await stale.ready;
  assert.equal(a.get("csrf") === initial, true);
  holdCheck = true;
  await b.ui.clearLocalSession();
  assert.deepEqual(resets[1], [200, []]);
  if (mode === "lost-body" || mode === "lost-reply" || mode === "lost-both") {
    assert.equal(droppedResetCheck, mode === "lost-both");
    assert.match(b.el("status").textContent, /reload/i);
    assert.doesNotMatch(b.el("status").textContent, /signed out|retry sign-out/i);
    assert.ok(b.controls.every(control => control.disabled));
    assert.ok(b.get("sessionExpired && !csrf && !selected && !retainedArtifact"));
    await b.ui.clearLocalSession();
    assert.equal(resets.length, 2, "no stale sign-out replay");
    b = await tab(source, cookie, false);
  }
  assert.ok(b.get("csrf") && b.get("csrf") !== initial);
  if (mode === "focus") a.events.focus();
  if (mode === "restore") a.events.pageshow({persisted:true});
  await checking.ready;
  if (mode === "overlap") assert.ok(earlierPending, "first session check did not overlap");
  releaseStale.signal();
  await tick();
  assert.equal(earlierPending, false);
  // The old verified response arrives while the notice is still being
  // validated. A single repaint of the old verdict would leak its metadata.
  deliver.signal();
  await tick();
  assert.ok(!/verifiedBytesRead|contentSha256|artifact-1/.test(a.el("result").textContent), "old verdict rendered");
  assert.equal(a.el("iso-frame").disabled, true);
  confirm.signal();
  await reading;
  await tick();
  assert.match(a.el("status").textContent, /reload/i);
  assert.ok(a.controls.every(control => control.disabled));
  assert.ok(a.get("sessionExpired && !csrf && !selected && !activeRequest && !retainedArtifact && " +
    "!catalogBinding && !checkStoppedRead && !stopRead && !pageReceipt && !continuationToken && !preparedGraph"));
  for (const id of ["connection", "graph-invocation-ref", "artifact-id"]) assert.equal(a.el(id).value, "");
  await b.ui.run("start");
  await b.ui.run("status");
  assert.equal(b.el("connection").value, "conn-2");
  await b.ui.run("browse", {connectionId:"conn-2", locationKind:"shared_with_me"});
  const row = b.el("assets").children[0];
  row.children[0].children[0].change();
  assert.equal(b.get("selected.assetId"), next.selectionRef);
  b.el("artifact-id").value = next.artifactId;
  await b.ui.run("acquire", next);
  assert.equal(b.get("retainedArtifact"), "artifact-2");
  assert.equal(b.el("iso-frame").disabled, true);
  assert.equal(a.el("artifact-id").value, "");
  console.log("handoff complete");
}
const deadline = setTimeout(() => { throw new Error("account handoff exceeded test budget"); }, 10000);
main().then(() => clearTimeout(deadline)).catch(error => {
  clearTimeout(deadline);
  console.error(error);
  process.exitCode = 1;
});
