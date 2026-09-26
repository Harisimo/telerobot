const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

let now = 100;
let downloadedBlob = null;
let downloadedLink = null;
const fetchCalls = [];
const fetchResults = [];
class CaptureBlob {
  constructor(parts, options) { this.parts = parts; this.type = options.type; downloadedBlob = this; }
}
class CaptureURL extends URL {
  static createObjectURL() { return 'blob:d1b-test'; }
  static revokeObjectURL() {}
}
class FakeSocket {
  constructor() { this.readyState = 1; this.sent = []; }
  send(value) { this.sent.push(JSON.parse(value)); }
}
const window = {
  location: { origin: 'http://localhost' },
  addEventListener() {},
  telerobotConfig: { d1bDiagnosticsEnabled: true },
};
// Diagnostics ON schedules real probe timers; track them so the harness
// can silence them before asserting upload side effects and exiting.
const createdTimeouts = [];
const createdIntervals = [];
const context = {
  window,
  WebSocket: { OPEN: 1 },
  URL: CaptureURL,
  Blob: CaptureBlob,
  document: {
    createElement(tag) {
      assert.equal(tag, 'a');
      downloadedLink = { click() { this.clicked = true; } };
      return downloadedLink;
    },
  },
  performance: { now: () => now++ },
  fetch: async (url, options) => {
    fetchCalls.push({ url, options });
    return fetchResults.shift();
  },
  console,
  setTimeout: (fn, ms, ...rest) => { const id = setTimeout(fn, ms, ...rest); createdTimeouts.push(id); return id; },
  clearTimeout,
  setInterval: (fn, ms, ...rest) => { const id = setInterval(fn, ms, ...rest); createdIntervals.push(id); return id; },
  clearInterval,
  Map,
  Set,
};
vm.runInNewContext(
  fs.readFileSync('src/telerobot/web_ui/js/websocket-manager.js', 'utf8'),
  context,
  { filename: 'websocket-manager.js' },
);

const manager = window.webSocketManager;
const socket = new FakeSocket();
manager.socket = socket;
manager.connectionStatus = 'connected';
manager.updateControllerData('left', [0.01, 0.02, 0.03], [0, 0, 0, 1], 0, true);
manager.updateControllerData('right', [0, 0, 0], [0, 0, 0, 1], 0, false);
manager.sendControllerData();
assert.equal(window.__telerobotD1B.snapshot().length, 0, 'disabled capture must not accumulate');
assert.equal(window.__telerobotD1B.count(), 0, 'cheap count accessor reports empty ring');
assert.deepEqual(Object.keys(socket.sent[0]).sort(), ['action', 'left', 'right', 'sequence']);
assert.equal(socket.sent[0].sequence, 0);

window.__telerobotD1B.start();
manager.updateControllerData('left', [0.01, 0.02, 0.03], [0, 0, 0, 1], 0, true);
manager.updateControllerData('right', [0, 0, 0], [0, 0, 0, 1], 0, false);
manager.sendControllerData();
manager.sendControllerData();
assert.deepEqual(socket.sent.slice(1).map((packet) => packet.sequence), [1, 2]);
assert.deepEqual(Object.keys(socket.sent[1]).sort(), ['action', 'left', 'right', 'sequence']);
assert.equal(window.__telerobotD1B.snapshot().length, 2);
assert.equal(window.__telerobotD1B.count(), 2);
assert.equal(window.__telerobotD1B.snapshot()[0].sequence, 1);
const recordD1bSend = manager._recordD1bSend;
manager._recordD1bSend = () => { throw new Error('injected diagnostics failure'); };
manager.sendControllerData();
assert.equal(manager.controllerSequence, 4, 'diagnostic failure must not block sequence advancement after send');
assert.equal(socket.sent.at(-1).sequence, 3);
manager._recordD1bSend = recordD1bSend;
assert.equal(window.__telerobotD1B.stop(), 2);
assert.equal(window.__telerobotD1B.download(), 2);
assert.equal(downloadedBlob.type, 'application/json');
assert.match(downloadedLink.download, /^teleop_trace_browser_\d{8}T\d{6}Z\.json$/);
assert.equal(downloadedLink.clicked, true);
const downloadedJson = JSON.parse(downloadedBlob.parts.join(''));
assert.equal(downloadedJson.schema, 'teleop_d1b_browser');
assert.equal(downloadedJson.records.length, 2);
window.__telerobotD1B.start();
for (let index = 0; index < 16390; index += 1) manager._recordD1bSend(index + 3, now++);
assert.equal(window.__telerobotD1B.snapshot().length, 16384, 'capture ring must stay bounded');
assert.equal(window.__telerobotD1B.snapshot()[0].sequence, 9, 'bounded ring keeps newest records');
(async () => {
  const controlSends = () => socket.sent.filter((message) => !(message && message.type === 'd3_probe'));
  const websocketControlSendsBeforeUpload = controlSends().length;
  fetchResults.push({ ok: true, status: 200, json: async () => ({ ok: true, filename: 'server-name.json' }) });
  const saved = await window.__telerobotD1B.saveToPc();
  assert.equal(saved.filename, 'server-name.json');
  assert.equal(fetchCalls[0].url, '/api/d1b/capture');
  assert.equal(fetchCalls[0].options.method, 'POST');
  assert.equal(fetchCalls[0].options.headers['Content-Type'], 'application/json');
  assert.equal(fetchCalls[0].options.body.type, 'application/json');
  const posted = JSON.parse(fetchCalls[0].options.body.parts.join(''));
  assert.deepEqual(Object.keys(posted).sort(), ['d3', 'records', 'schema', 'version']);
  assert.deepEqual(Object.keys(posted.d3).sort(),
    ['admitted', 'frame_rate', 'probe_summary', 'probes', 'raw', 'same_frame']);
  assert.equal(posted.records.length, 16384);
  fetchResults.push({ ok: false, status: 413, json: async () => ({ ok: false, error: 'Capture too large' }) });
  await assert.rejects(window.__telerobotD1B.saveToPc(), /Capture too large/);
  assert.equal(controlSends().length, websocketControlSendsBeforeUpload,
    'diagnostic upload uses HTTP and does not add control WebSocket messages');
  window.__telerobotD1B.stop();
  for (const id of createdTimeouts) clearTimeout(id);
  for (const id of createdIntervals) clearInterval(id);
  console.log('D1B browser diagnostics: bounded, packet shape preserved, PC upload success/failure handled');
})().catch((error) => { console.error(error); process.exitCode = 1; });

// Debug OFF leaves the capture API absent: no rings, no capture requests.
{
  const offWindow = {
    location: { origin: 'http://localhost' },
    addEventListener() {},
    telerobotConfig: { d1bDiagnosticsEnabled: false },
  };
  const offContext = {
    window: offWindow,
    WebSocket: { OPEN: 1 },
    URL: CaptureURL,
    Blob: CaptureBlob,
    document: {
      createElement(tag) {
        assert.equal(tag, 'a');
        return { click() {} };
      },
    },
    performance: { now: () => now++ },
    fetch: async () => { throw new Error('no capture requests when disabled'); },
    console,
    setTimeout,
    clearTimeout,
    Map,
    Set,
  };
  vm.runInNewContext(
    fs.readFileSync('src/telerobot/web_ui/js/websocket-manager.js', 'utf8'),
    offContext,
    { filename: 'websocket-manager.js' },
  );
  assert.equal(offWindow.__telerobotD1B, undefined, 'disabled diagnostics must not install a capture API');
  assert.equal(offWindow.webSocketManager._d1bRecords.length, 0, 'disabled capture keeps no records');
  console.log('D1B browser gating: Debug OFF leaves the capture API absent');
}
