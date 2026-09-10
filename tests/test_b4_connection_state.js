/* Authoritative connection-signal tests: REAL websocket-manager.js + REAL websocket-panel.js.
 *
 * The Connect button / status dot / status label must reflect the AUTHORITATIVE
 * backend ownership signal ({type:'controller_state', owner}), not just the
 * raw socket transport state. Uses the same vm + fake-DOM pattern as
 * test_b4_ar_guard.js / test_b4_webxr_panel.js. No browser, no hardware.
 */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

/* ---------- fake transport ---------- */
class FakeSocket {
  constructor(url) {
    FakeSocket.instances.push(this);
    this.url = url;
    this.readyState = FakeSocket.OPEN;
    this.sent = [];
    this.closed = false;
    this.onopen = null;
    this.onclose = null;
    this.onerror = null;
    this.onmessage = null;
  }
  send(message) { this.sent.push(JSON.parse(message)); }
  close() { this.closed = true; }
}
FakeSocket.OPEN = 1;
FakeSocket.instances = [];
const lastSocket = () => FakeSocket.instances.at(-1);
const parsed = (socket) => socket.sent.map((message) => (
  typeof message === 'string' ? JSON.parse(message) : message));

/* ---------- fake window/document ---------- */
const windowListeners = new Map();
const window = {
  location: { origin: 'http://localhost' },
  panelsLocked: true,
  _panelElements: [],
  addEventListener: (name, callback) => {
    const callbacks = windowListeners.get(name) || [];
    callbacks.push(callback);
    windowListeners.set(name, callbacks);
  },
  removeEventListener: (name, callback) => {
    const callbacks = windowListeners.get(name) || [];
    windowListeners.set(name, callbacks.filter((item) => item !== callback));
  },
  dispatchEvent: (event) => {
    for (const callback of windowListeners.get(event.type) || []) callback(event);
    return true;
  },
  localStorage: { getItem: () => null, setItem: () => {} },
  CustomEvent: class CustomEvent {
    constructor(type, options = {}) { this.type = type; this.detail = options.detail; }
  },
};

class Element {
  constructor(tag) {
    this.tagName = tag;
    this.children = [];
    this.parentNode = null;
    this.attributes = {};
    this.components = {};
    this.listeners = new Map();
  }
  setAttribute(name, value, maybeValue) {
    if (arguments.length === 3) value = maybeValue;
    this.attributes[name] = value;
    if (name === 'vr-button') {
      this.components['vr-button'] = {
        setText: (text) => { this.attributes['buttonText'] = text; },
        setColor: (color) => { this.attributes['buttonColor'] = color; },
        setDisabled: (disabled) => { this.attributes['buttonDisabled'] = disabled; },
      };
    }
  }
  getAttribute(name) { return this.attributes[name]; }
  appendChild(child) { child.parentNode = this; this.children.push(child); return child; }
  removeChild(child) {
    this.children = this.children.filter((item) => item !== child);
    child.parentNode = null;
  }
  addEventListener(name, callback) {
    const callbacks = this.listeners.get(name) || [];
    callbacks.push(callback);
    this.listeners.set(name, callbacks);
  }
  removeEventListener(name, callback) {
    const callbacks = this.listeners.get(name) || [];
    this.listeners.set(name, callbacks.filter((item) => item !== callback));
  }
  emit(name, detail = {}) {
    for (const callback of this.listeners.get(name) || []) callback.call(this, { type: name, detail });
  }
}

const document = {
  createElement: (tag) => new Element(tag),
  querySelector: () => new Element('a-entity'),
  querySelectorAll: () => [],
};

/* Controllable timers: the panel restore timer must be advanced explicitly. */
const pendingTimers = new Map();
let nextTimerId = 1;

const componentDefinitions = {};
const context = vm.createContext({
  AFRAME: { registerComponent: (name, definition) => { componentDefinitions[name] = definition; } },
  window,
  document,
  URL,
  WebSocket: FakeSocket,
  console,
  setTimeout: (fn) => { const id = nextTimerId++; pendingTimers.set(id, fn); return id; },
  clearTimeout: (id) => { pendingTimers.delete(id); },
  setInterval: () => 0,
  clearInterval: () => {},
});
function fireTimers() {
  for (const [id, fn] of [...pendingTimers]) {
    pendingTimers.delete(id);
    fn();
  }
}

vm.runInContext(fs.readFileSync('src/telerobot/web_ui/js/websocket-manager.js', 'utf8'), context);
vm.runInContext(fs.readFileSync('src/telerobot/web_ui/js/components/websocket-panel.js', 'utf8'), context);

const manager = window.webSocketManager;
assert.ok(manager, 'real manager singleton is installed');
const seen = [];
manager.addConnectionChangeListener((status) => seen.push(status));
const resetSeen = () => { seen.length = 0; };

async function main() {
  /* t1: connect() fires onopen -> 'connecting' then 'connected' in order. */
  resetSeen();
  const p1 = manager.connect();
  assert.deepEqual(seen, ['connecting'], 'connect() announces connecting first');
  assert.equal(manager.isConnected, false);
  lastSocket().onopen();
  assert.equal(await p1, true);
  assert.deepEqual(seen, ['connecting', 'connected'], 'onopen announces connected');
  assert.equal(manager.isConnected, true);

  /* t2: disconnect() sends the lifecycle marker, then announces. */
  resetSeen();
  manager.disconnect();
  assert.ok(parsed(lastSocket()).some((m) => m.type === 'disconnect'),
    'disconnect() sends the intentional-disconnect marker');
  assert.deepEqual(seen, ['disconnected']);
  assert.equal(manager.isConnected, false);

  /* t3: reconnect without a page refresh announces 'connected' again. */
  resetSeen();
  const p3 = manager.connect();
  lastSocket().onopen();
  assert.equal(await p3, true);
  assert.deepEqual(seen, ['connecting', 'connected']);
  assert.equal(manager.isConnected, true);

  /* t4 (authoritative): controller_state alone drives the status funnel,
   * even when the transport onopen was missed. */
  resetSeen();
  manager.disconnect();
  resetSeen();
  const p4 = manager.connect();
  const sock4 = lastSocket();
  assert.deepEqual(seen, ['connecting']);
  // Transport onopen never fires here; the backend grant still connects us.
  sock4.onmessage({ data: JSON.stringify({ type: 'controller_state', owner: true }) });
  assert.ok(seen.includes('connected'), 'owner:true announces connected without onopen');
  assert.equal(manager.isConnected, true);
  // Late transport open keeps us connected (idempotent, still connected).
  sock4.onopen();
  await p4;
  assert.equal(manager.isConnected, true);
  resetSeen();
  // The socket is still open; an ownership loss must disconnect the UI.
  sock4.onmessage({ data: JSON.stringify({ type: 'controller_state', owner: false }) });
  assert.deepEqual(seen, ['disconnected'], 'owner:false announces disconnected');
  assert.equal(manager.isConnected, false);

  /* t5: connect() while ALREADY connected still emits current status so a
   * stale panel resyncs instead of staying frozen on a missed transition. */
  resetSeen();
  const p5setup = manager.connect();
  lastSocket().onopen();
  assert.equal(await p5setup, true);
  resetSeen();
  assert.equal(await manager.connect(), true);
  assert.deepEqual(seen, ['connected'], 'already-connected connect() re-emits status');

  /* ---- rendering: the REAL panel against this REAL manager ---- */
  const definition = componentDefinitions['websocket-panel'];
  assert.ok(definition, 'real panel component is registered');
  const root = new Element('a-entity');
  const panel = Object.assign(Object.create(definition), {
    el: root,
    data: { width: 0.86, height: 0.92, position: { x: -1.35, y: 1.5, z: -1.5 } },
  });
  // Manager is connected here: initial sync must render Connected at once.
  definition.init.call(panel);
  fireTimers();
  assert.equal(panel.statusIndicator.getAttribute('color'), '#44ff44');
  assert.equal(panel.statusText.getAttribute('value'), 'Connected');
  assert.equal(panel.connectButton.getAttribute('buttonText'), 'Disconnect');
  assert.equal(panel.connectButton.getAttribute('buttonColor'), '#f44336');
  assert.equal(panel.connectButton.getAttribute('buttonDisabled'), false);

  // Connecting renders amber + disabled '...'.
  manager.disconnect();
  resetSeen();
  const pc = manager.connect();
  assert.equal(panel.statusIndicator.getAttribute('color'), '#ffaa00');
  assert.equal(panel.statusText.getAttribute('value'), 'Connecting...');
  assert.equal(panel.connectButton.getAttribute('buttonText'), '...');
  assert.equal(panel.connectButton.getAttribute('buttonDisabled'), true);
  lastSocket().onopen();
  await pc;
  assert.equal(panel.statusText.getAttribute('value'), 'Connected');

  // Disconnect renders red + green Connect.
  manager.disconnect();
  assert.equal(panel.statusIndicator.getAttribute('color'), '#ff4444');
  assert.equal(panel.statusText.getAttribute('value'), 'Disconnected');
  assert.equal(panel.connectButton.getAttribute('buttonText'), 'Connect');
  assert.equal(panel.connectButton.getAttribute('buttonColor'), '#4CAF50');
  assert.equal(panel.connectButton.getAttribute('buttonDisabled'), false);

  // Reconnect for the ack test.
  resetSeen();
  const pr = manager.connect();
  lastSocket().onopen();
  await pr;
  assert.equal(panel.statusText.getAttribute('value'), 'Connected');

  // Reject-ack is transient: it shows, then restores the CURRENT label.
  window.dispatchEvent(new window.CustomEvent('telerobot-runtime-settings-ack', {
    detail: {
      accepted: false,
      revision: 1,
      reason: 'runtime_settings_rejected',
      workspace_scale: '1:1 (Normal)',
      gripper_trigger_mode: 'Press Trigger to Open',
      motion_smoothing: 'Balanced',
    },
  }));
  assert.equal(panel.statusText.getAttribute('value'), 'Runtime settings rejected');
  fireTimers();
  assert.equal(panel.statusText.getAttribute('value'), 'Connected',
    'reject-ack restores the live connection label');

  // Authoritative ownership loss while the socket is open renders Disconnect.
  lastSocket().onmessage({ data: JSON.stringify({ type: 'controller_state', owner: false }) });
  assert.equal(panel.statusIndicator.getAttribute('color'), '#ff4444');
  assert.equal(panel.statusText.getAttribute('value'), 'Disconnected');
  assert.equal(panel.connectButton.getAttribute('buttonText'), 'Connect');

  panel.remove();
  console.log('B4 authoritative connection-state check passed');
}

main().then(
  () => {},
  (error) => { console.error(error); process.exit(1); },
);
