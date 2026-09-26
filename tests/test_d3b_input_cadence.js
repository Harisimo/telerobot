const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

// Static guards: input-path shape after D3C step 2.
// The 16 ms throttleTick wrapper is GONE (manager coalescing owns the rate);
// the component takes the A-Frame frame token and threads it to the manager,
// sending immediately only on the legacy arg-less path.
const controllerAxesSource = fs.readFileSync(
  'src/telerobot/web_ui/js/components/controller-axes.js', 'utf8');
assert.equal(
  (controllerAxesSource.match(/throttleTick\(this\.tick, 16, this\)/g) || []).length,
  0,
  'controller-axes.js: the 16 ms throttle line must be GONE');
assert.ok(/tick:\s*function\s*\(\s*time\b/.test(controllerAxesSource),
  'controller-axes.js: tick takes the A-Frame frame token (time, delta)');
assert.ok(/updateControllerData\(\s*this\.hand,[\s\S]*?frameToken\s*\)/.test(controllerAxesSource),
  'controller-axes.js: updateControllerData receives the frame token as 7th arg');
assert.ok(/if\s*\(\s*frameToken\s*===\s*null\s*\)[\s\S]*?sendControllerData\(\)/.test(controllerAxesSource),
  'controller-axes.js: legacy fallback sends immediately only without a token');
assert.ok(!controllerAxesSource.includes('streak >= 5'),
  'controller-axes.js: grip debounce must not trip on a poll count');
assert.ok(!controllerAxesSource.includes('run.frames < 5'),
  'controller-axes.js: grip release must not trip on a frame count');
assert.ok(controllerAxesSource.includes('GRIP_RELEASE_MISMATCH_MS = 139'),
  'controller-axes.js: grip debounce preserves the 139 ms wall-clock window');
const managerSource = fs.readFileSync('src/telerobot/web_ui/js/websocket-manager.js', 'utf8');
for (const line of [
  'action: this.currentAction,',
  'sequence: this.controllerSequence,',
  'left: this.controllerData.left,',
  'right: this.controllerData.right',
]) {
  assert.ok(managerSource.includes(line), `FramePacket construction must keep "${line}"`);
}

let now = 1000;
const createdTimeouts = [];
const clearedTimeouts = [];
const createdIntervals = [];
const clearedIntervals = [];
const realSetTimeout = setTimeout;
const realSetInterval = setInterval;
const realClearTimeout = clearTimeout;
const realClearInterval = clearInterval;
let downloadedBlob = null;
const fetchCalls = [];
const fetchResults = [];
class CaptureBlob {
  constructor(parts, options) { this.parts = parts; this.type = options.type; downloadedBlob = this; }
}
class FakeSocket {
  constructor() { this.readyState = 1; this.sent = []; }
  send(value) { this.sent.push(JSON.parse(value)); }
}
const fakeAframe = {
  components: {},
  registered: {},
  registerComponent(name, definition) { this.registered[name] = definition; },
  utils: { throttleTick: (fn) => fn },
};
const window = {
  location: { origin: 'http://localhost' },
  addEventListener() {},
    telerobotConfig: { d1bDiagnosticsEnabled: true },
};
const context = {
  window,
  WebSocket: { OPEN: 1 },
  AFRAME: fakeAframe,
  URL,
  Blob: CaptureBlob,
  document: {
    querySelector() { return null; },
    createElement() { return { click() {} }; },
  },
  performance: { now: () => now },
  fetch: async (url, options) => {
    fetchCalls.push({ url, options });
    return fetchResults.shift();
  },
  console,
  setTimeout: (fn, ms, ...rest) => { const id = realSetTimeout(fn, ms, ...rest); createdTimeouts.push(id); return id; },
  clearTimeout: (id) => { clearedTimeouts.push(id); return realClearTimeout(id); },
  setInterval: (fn, ms, ...rest) => { const id = realSetInterval(fn, ms, ...rest); createdIntervals.push(id); return id; },
  clearInterval: (id) => { clearedIntervals.push(id); return realClearInterval(id); },
  Map,
  Set,
};
vm.runInNewContext(
  fs.readFileSync('src/telerobot/web_ui/js/components/d3-tick-probe.js', 'utf8'),
  context,
  { filename: 'd3-tick-probe.js' },
);
vm.runInNewContext(managerSource, context, { filename: 'websocket-manager.js' });

const manager = window.webSocketManager;
const socket = new FakeSocket();
manager.socket = socket;
manager.connectionStatus = 'connected';
// Component registration is lazy (attach on enable); register once, then
// freeze again so the no-op-unless-enabled check below is meaningful.
window.__telerobotD3.enable();
window.__telerobotD3.disable();
const tickDef = fakeAframe.registered['d3-tick-probe'];
assert.ok(tickDef && typeof tickDef.tick === 'function', 'raw probe component registers an unthrottled tick');

// Raw probe tick is a no-op unless enabled.
tickDef.tick(0); tickDef.tick(16); tickDef.tick(32);
assert.equal(window.__telerobotD3.currentFrameId(), 0, 'disabled raw probe must not advance');
assert.equal(window.__telerobotD3.snapshot().rawTimes.length, 0, 'disabled raw probe records nothing');

// Diagnostics disabled: no probe traffic and no counters.
manager.updateControllerData('left', [0.01, 0, 0], [0, 0, 0, 1], 0, true);
manager.updateControllerData('right', [0, 0, 0], [0, 0, 0, 1], 0, false);
manager.sendControllerData();
assert.deepEqual(Object.keys(socket.sent[0]).sort(), ['action', 'left', 'right', 'sequence']);
assert.equal(socket.sent[0].sequence, 0);
assert.equal(manager._d3Admitted.left.length, 0, 'disabled capture records no admitted samples');
assert.equal(manager._d3Admitted.right.length, 0);
assert.equal(manager._d3ProbeCount, 0);
assert.equal(manager._d3SendProbe(), false, 'disabled capture sends no probes');
assert.equal(socket.sent.length, 1, 'disabled probe attempt adds no socket traffic');

// Enabled capture: burst + upkeep schedule, admitted cadence, same-frame flags.
window.telerobotConfig.d1bDiagnosticsEnabled = true;
window.__telerobotD1B.start();
assert.equal(createdTimeouts.length, 8, 'capture start schedules an 8-probe burst');
assert.equal(createdIntervals.length, 1, 'capture start schedules one ~3 s upkeep timer');
assert.equal(manager._d3ProbeTimers.length, 9);
assert.equal(window.__telerobotD3.isEnabled(), true, 'capture start enables the raw probe');

tickDef.tick(0);
manager.updateControllerData('left', [0.01, 0, 0], [0, 0, 0, 1], 0, true);
manager.updateControllerData('right', [0, 0, 0], [0, 0, 0, 1], 0, false);
manager.sendControllerData();
manager.sendControllerData();
assert.deepEqual(socket.sent.slice(1, 3).map((packet) => packet.sequence), [1, 2]);
assert.deepEqual(Object.keys(socket.sent[1]).sort(), ['action', 'left', 'right', 'sequence']);
assert.equal(manager._d3Admitted.left.length, 1);
assert.equal(manager._d3Admitted.right.length, 1);
assert.equal(window.__telerobotD1B.snapshot()[0].d3_frame_id, 1, 'send records the raw frame id');
assert.equal(window.__telerobotD1B.snapshot()[0].d3_same_frame, true, 'both hands admitted on one raw frame');
assert.equal(window.__telerobotD1B.snapshot()[1].d3_same_frame, true);

// Same raw frame advances between hands -> not the same frame.
tickDef.tick(16);
manager.updateControllerData('left', [0.02, 0, 0], [0, 0, 0, 1], 0, true);
tickDef.tick(32);
manager.updateControllerData('right', [0, 0, 0], [0, 0, 0, 1], 0, false);
manager.sendControllerData();
const splitRecord = window.__telerobotD1B.snapshot().at(-1);
assert.equal(splitRecord.d3_same_frame, false, 'hands admitted on different raw frames');
assert.equal(splitRecord.d3_frame_id, 3);

// Rings stay bounded.
for (let index = 0; index < 5000; index += 1) {
  manager.updateControllerData('left', [0, 0, 0], [0, 0, 0, 1], 0, true);
  manager.updateControllerData('right', [0, 0, 0], [0, 0, 0, 1], 0, false);
}
assert.equal(manager._d3Admitted.left.length, 4096, 'admitted ring capped per hand');
assert.equal(manager._d3Admitted.right.length, 4096);
for (let index = 0; index < 31000; index += 1) tickDef.tick(index);
assert.equal(window.__telerobotD3.snapshot().rawTimes.length, 8192, 'raw ring capped');
assert.ok(window.__telerobotD3.snapshot().frameRates.length <= 512, 'frameRate samples capped');

// Probe sends bypass the controller sequence and stop at 256.
const sequenceBeforeProbes = manager.controllerSequence;
const socketBeforeProbes = socket.sent.length;
let sentProbes = 0;
for (let index = 0; index < 300; index += 1) {
  if (manager._d3SendProbe()) sentProbes += 1;
}
assert.equal(sentProbes, 256, 'probes bounded to 256 per capture');
assert.equal(manager._d3ProbeCount, 256);
assert.equal(manager._d3SendProbe(), false, 'probe 257 is refused');
assert.equal(manager.controllerSequence, sequenceBeforeProbes, 'probe sends never touch controllerSequence');
const probeMessages = socket.sent.slice(socketBeforeProbes).filter((m) => m.type === 'd3_probe');
assert.equal(probeMessages.length, 256, 'all probes travel as d3_probe, never FramePackets');
for (const message of probeMessages) {
  assert.deepEqual(Object.keys(message).sort(), ['probe_id', 't1_perf_ms', 'type']);
  assert.ok(message.probe_id.length >= 1 && message.probe_id.length <= 64);
  assert.ok(Number.isFinite(message.t1_perf_ms));
}
assert.ok('controllerSequence' in manager, 'sequence field still present');

// Clock math on a known sample: rtt=10 ms, offset=995 ms.
const pendingIds = Object.keys(manager._d3PendingProbes);
assert.ok(pendingIds.length > 0);
manager._d3PendingProbes[pendingIds[0]] = 1000;
now = 1020;
manager._d3HandlePong({ type: 'd3_pong', probe_id: pendingIds[0], t2_perf_ns: 2000000000, t3_perf_ns: 2010000000 });
assert.equal(manager._d3Probes.length, 1);
assert.equal(manager._d3Probes[0].rtt_ms, 10);
assert.equal(manager._d3Probes[0].offset_ms, 995);
assert.deepEqual(
  Object.keys(manager._d3Probes[0]).sort(),
  ['offset_ms', 'probe_id', 'rtt_ms', 't1_ms', 't2_ns', 't3_ns', 't4_ms']);

// Malformed and unknown pongs are ignored without throwing.
const probesBefore = manager._d3Probes.length;
for (const bad of [
  null, {}, { probe_id: 'nope', t2_perf_ns: 1, t3_perf_ns: 2 },
  { probe_id: pendingIds[1], t2_perf_ns: 'x', t3_perf_ns: 2 },
  { probe_id: pendingIds[1], t2_perf_ns: 1 },
  { probe_id: pendingIds[1], t2_perf_ns: NaN, t3_perf_ns: 2 },
  { probe_id: pendingIds[1], t2_perf_ns: 1, t3_perf_ns: Infinity },
]) {
  manager._d3HandlePong(bad);
}
assert.equal(manager._d3Probes.length, probesBefore, 'bad pongs dropped');
assert.ok(!(pendingIds[1] in manager._d3PendingProbes), 'a malformed reply still closes its exchange');

// Summary tolerates n=0 and outliers (median, not mean).
const heldProbes = manager._d3Probes.slice();
manager._d3Probes.length = 0;
const emptySummary = manager._d3ProbeSummary();
for (const key of ['n', 'rtt_min_ms', 'rtt_median_ms', 'rtt_p95_ms',
    'offset_median_ms', 'offset_min_ms', 'offset_max_ms']) {
  assert.equal(emptySummary[key], 0, `empty summary tolerates n=0 (${key})`);
}
manager._d3Probes.push(...heldProbes);
manager._d3Probes.push({
  probe_id: 'outlier', t1_ms: 0, t2_ns: 0, t3_ns: 0, t4_ms: 0,
  rtt_ms: 1e9, offset_ms: -1e9,
});
const summary = manager._d3ProbeSummary();
assert.equal(summary.n, 2);
assert.equal(summary.rtt_median_ms, (10 + 1e9) / 2, 'median of two keeps both samples honest');
assert.equal(summary.rtt_min_ms, 10, 'outlier does not move the minimum');
manager._d3Probes.pop();

// Hot-path micro-benchmark: steady-state raw tick bookkeeping.
window.__telerobotD3.reset();
window.__telerobotD3.enable();
const benchIterations = 100000;
const benchStart = Date.now();
for (let index = 0; index < benchIterations; index += 1) tickDef.tick(index);
const benchMs = Date.now() - benchStart;
console.log(`D3 raw tick bookkeeping: ${benchIterations} iterations in ${benchMs} ms ` +
  `(${(benchMs * 1000 / benchIterations).toFixed(3)} us/tick, ` +
  `raw ring ${window.__telerobotD3.snapshot().rawTimes.length}/8192, ` +
  `admitted rings ${manager._d3Admitted.left.length}/4096 each, ` +
  `probes ${manager._d3ProbeCount}/256)`);

// Stopping clears timers and silences probes.
const sentBeforeStop = socket.sent.length;
window.__telerobotD1B.stop();
assert.equal(manager._d3ProbeTimers.length, 0, 'stop clears probe timers');
assert.equal(manager._d3SendProbe(), false, 'no probes after stop');
assert.equal(socket.sent.length, sentBeforeStop, 'no traffic after stop');
assert.equal(window.__telerobotD3.isEnabled(), false, 'stop freezes the raw probe');

// ---- D3C step 2 (component production path): two hands ticking with the
// same finite frame token produce ONE FramePacket per frame with both fresh
// caches; legacy arg-less ticks keep the immediate one-packet-per-hand path.
{
  class V3 {
    constructor(x = 0, y = 0, z = 0) { this.x = x; this.y = y; this.z = z; }
    copy(v) { this.x = v.x; this.y = v.y; this.z = v.z; return this; }
    clone() { return new V3(this.x, this.y, this.z); }
  }
  class QT {
    constructor(x = 0, y = 0, z = 0, w = 1) { this.x = x; this.y = y; this.z = z; this.w = w; }
    copy(q) { this.x = q.x; this.y = q.y; this.z = q.z; this.w = q.w; return this; }
    clone() { return new QT(this.x, this.y, this.z, this.w); }
    invert() { this.x *= -1; this.y *= -1; this.z *= -1; return this; }
  }
  class EU {
    constructor(x = 0, y = 0, z = 0) { this.x = x; this.y = y; this.z = z; }
    copy(v) { this.x = v.x; this.y = v.y; this.z = v.z; return this; }
  }
  let now2 = 50000;
  const win2 = {
    location: { origin: 'http://localhost' },
    addEventListener() {},
    removeEventListener() {},
    telerobotConfig: { d1bDiagnosticsEnabled: true },
  };
  class FakeSocket2 {
    constructor() { this.readyState = 1; this.sent = []; }
    send(value) { this.sent.push(JSON.parse(value)); }
  }
  const compDefs = {};
  const ctx2 = vm.createContext({
    window: win2,
    WebSocket: { OPEN: 1 },
    performance: { now: () => now2 },
    setTimeout,
    clearTimeout,
    setInterval,
    clearInterval,
    queueMicrotask,
    URL,
    Blob,
    console,
    Map,
    Set,
    CustomEvent: class CustomEvent {
      constructor(type, init) { this.type = type; this.detail = init && init.detail; }
    },
    document: {
      querySelector() { return null; },
      createElement() { return { setAttribute() {}, appendChild() {} }; },
    },
    THREE: {
      Vector3: V3, Quaternion: QT, Euler: EU,
      MathUtils: { radToDeg: (v) => (v * 180) / Math.PI },
    },
    AFRAME: {
      utils: {},
      registerComponent(name, definition) { compDefs[name] = definition; },
    },
    fetch: async () => ({ ok: true, status: 200, json: async () => ({}) }),
  });
  vm.runInContext(
    fs.readFileSync('src/telerobot/web_ui/js/components/d3-tick-probe.js', 'utf8'),
    ctx2,
    { filename: 'd3-tick-probe.js' },
  );
  vm.runInContext(managerSource, ctx2, { filename: 'websocket-manager.js' });
  vm.runInContext(controllerAxesSource, ctx2, { filename: 'controller-axes.js' });
  const manager2 = win2.webSocketManager;
  assert.ok(manager2 && typeof manager2.updateControllerData === 'function',
    'component context installs the real manager');
  const compDef = compDefs['controller-axes'];
  assert.ok(compDef && typeof compDef.tick === 'function', 'real controller-axes registers');
  const sock2 = new FakeSocket2();
  manager2.socket = sock2;
  manager2.connectionStatus = 'connected';
  win2.__telerobotD1B.start();
  assert.equal(win2.__telerobotD3.isEnabled(), true, 'capture start enables the raw probe');
  // The raw probe attaches lazily on enable through the same AFRAME stub.
  const rawProbe = compDefs['d3-tick-probe'];
  assert.ok(rawProbe && typeof rawProbe.tick === 'function', 'raw probe registers in the component context');

  function makeHand(hand) {
    const el = {
      id: `${hand}-hand`,
      object3D: {
        visible: true,
        position: new V3(),
        quaternion: new QT(),
        rotation: new EU(),
        getWorldPosition(t) { return t.copy(this.position); },
        getWorldQuaternion(t) { return t.copy(this.quaternion); },
      },
      components: {},
      getAttribute: () => undefined,
      addEventListener() {},
      removeEventListener() {},
      appendChild() {},
    };
    const inst = Object.assign(Object.create(compDef), {
      el,
      hand,
      data: {
        arrowLength: 0.05, arrowRadius: 0.001, coneLength: 0.02, coneRadius: 0.008,
        offset: { x: 0, y: 0, z: 0 }, showPosition: true, showRotation: false,
      },
    });
    // Neutral live gamepad so the production poll path runs every tick.
    el.components['tracked-controls'] = {
      gamepad: {
        buttons: [0, 1, 2, 3, 4, 5].map(() => ({ pressed: false, touched: false, value: 0 })),
      },
    };
    compDef.init.call(inst);
    compDef.onControllerConnected.call(inst);
    return inst;
  }
  const leftHand = makeHand('left');
  const rightHand = makeHand('right');
  const framePackets2 = () => sock2.sent.filter((m) => m && 'sequence' in m && 'action' in m);

  // 72 simulated render frames, one shared finite token per frame.
  const FRAMES = 72;
  sock2.sent.length = 0;
  const seqBase = manager2.controllerSequence;
  for (let i = 0; i < FRAMES; i += 1) {
    const token = 100000 + i * 16;
    now2 = token;
    rawProbe.tick(token);
    compDef.tick.call(leftHand, token, 16);
    compDef.tick.call(rightHand, token, 16);
    assert.equal(manager2._pendingFrameSend, null, `frame ${i}: same-token hands complete synchronously`);
  }
  // Every frame completed synchronously with no pending frame, so the
  // queued microtask fallbacks are proven no-ops (identity-guarded); counts
  // below are exact without draining the microtask queue.
  const produced = framePackets2();
  assert.equal(produced.length, FRAMES, 'one FramePacket per render frame (no throttle, no split)');
  assert.equal(manager2.controllerSequence, seqBase + FRAMES, 'sequence +1 per emitted packet');
  for (const packet of produced) {
    assert.deepEqual(Object.keys(packet).sort(), ['action', 'left', 'right', 'sequence']);
    assert.deepEqual(packet.left.pos, [0, 0, 0], 'neutral left cache flows fresh each frame');
    assert.deepEqual(packet.right.pos, [0, 0, 0], 'neutral right cache flows fresh each frame');
    assert.equal(packet.left.enabled, false, 'neutral frames stay disabled');
    assert.equal(packet.right.enabled, false, 'neutral frames stay disabled');
  }
  assert.equal(manager2._d3Admitted.left.length, FRAMES, 'admitted ~72 left over 72 frames');
  assert.equal(manager2._d3Admitted.right.length, FRAMES, 'admitted ~72 right over 72 frames');
  const records2 = win2.__telerobotD1B.snapshot().slice(-FRAMES);
  assert.equal(records2.length, FRAMES, 'one D1 record per send');
  const sameFrame = records2.filter((r) => r.d3_same_frame === true).length;
  assert.equal(sameFrame, FRAMES, `d3_same_frame ~100% (${sameFrame}/${FRAMES})`);
  console.log(`D3C component coalescing: ${FRAMES} frames -> ${produced.length} FramePackets, ` +
    `admitted ${manager2._d3Admitted.left.length}/${manager2._d3Admitted.right.length}, ` +
    `d3_same_frame ${(100 * sameFrame / FRAMES).toFixed(1)}%`);

  // Legacy arg-less ticks (older harnesses, no token): immediate send per hand.
  sock2.sent.length = 0;
  const legacyBase = manager2.controllerSequence;
  compDef.tick.call(leftHand);
  assert.equal(framePackets2().length, 1, 'legacy left tick sends immediately');
  compDef.tick.call(rightHand);
  assert.equal(framePackets2().length, 2, 'legacy right tick sends immediately');
  assert.equal(manager2.controllerSequence, legacyBase + 2, 'legacy sequence still +1 per packet');
  assert.equal(manager2._pendingFrameSend, null, 'legacy path arms no pending frame');
  assert.equal(framePackets2().length, 2, 'no microtask duplicate on the legacy path');
  try { win2.__telerobotD1B.stop(); } catch (_) { /* teardown */ }
}

(async () => {
  fetchResults.push({ ok: true, status: 200, json: async () => ({ ok: true, filename: 'd3-server-name.json' }) });
  const saved = await window.__telerobotD1B.saveToPc();
  assert.equal(saved.filename, 'd3-server-name.json');
  const posted = JSON.parse(fetchCalls[0].options.body.parts.join(''));
  assert.deepEqual(Object.keys(posted).sort(), ['d3', 'records', 'schema', 'version']);
  assert.deepEqual(Object.keys(posted.d3).sort(),
    ['admitted', 'frame_rate', 'probe_summary', 'probes', 'raw', 'same_frame']);
  assert.ok(posted.d3.raw.count <= 8192 && posted.d3.raw.intervals_ms.length <= 8192);
  assert.ok(posted.d3.admitted.left.count <= 4096 && posted.d3.admitted.right.count <= 4096);
  assert.ok(posted.d3.frame_rate.length <= 512);
  assert.ok(posted.d3.probes.length <= 256);
  assert.equal(posted.d3.probe_summary.n, posted.d3.probes.length);
  assert.ok(posted.d3.same_frame.send_count >= 3, 'send census covers the D1 records');
  for (const record of posted.records) {
    assert.ok('d3_frame_id' in record && 'd3_same_frame' in record, 'records carry additive d3 fields');
  }
  console.log('D3B input cadence: raw/admitted/probe diagnostics bounded, math exact, wire shape preserved');
})().catch((error) => { console.error(error); process.exitCode = 1; });
