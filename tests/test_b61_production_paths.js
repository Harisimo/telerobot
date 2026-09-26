/* B6.1 production-path checks: index assets -> haptics -> manager -> controller-axes. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const index = fs.readFileSync('src/telerobot/web_ui/index.html', 'utf8');
const managerSource = fs.readFileSync('src/telerobot/web_ui/js/websocket-manager.js', 'utf8');
const panelSource = fs.readFileSync('src/telerobot/web_ui/js/components/websocket-panel.js', 'utf8');
for (const asset of [
  'js/haptics.js?v=8',
  'js/websocket-manager.js?v=12',
  'js/bindings.js?v=1',
  'js/components/controller-axes.js?v=10',
  'js/components/websocket-panel.js?v=12',
]) assert.match(index, new RegExp(`src="${asset.replace(/[.?]/g, '\\$&')}"`));
// bindings.js must load before controller-axes.js (the resolver global must
// exist before the component's init helper reads it).
assert.ok(index.indexOf('js/bindings.js?v=1') < index.indexOf('js/components/controller-axes.js?v=10'),
  'bindings.js loads before controller-axes.js');
// The legacy wrist-calibration flow is fully removed: neither the manager
// nor the panel may reference it anymore. The token is built from char
// codes so this file itself carries no legacy spelling.
const legacyToken = String.fromCharCode(112, 105, 118, 111, 116);
assert.ok(!managerSource.toLowerCase().includes(legacyToken),
  'manager has no legacy wrist-calibration API');
assert.ok(!panelSource.toLowerCase().includes(legacyToken),
  'panel has no legacy wrist-calibration UI');

const events = [];
const intervals = new Map();
const timeouts = new Map();
let nextTimer = 1;
let now = 1000;
const listeners = new Map();

class FakeNode {
  constructor() {
    this.children = [];
    this.parentNode = null;
    this.components = {};
    this.classList = { contains: () => true };
    this.object3D = { quaternion: new FakeQuaternion() };
  }
  setAttribute() {}
  appendChild(child) { child.parentNode = this; this.children.push(child); }
  removeChild(child) { this.children = this.children.filter((item) => item !== child); child.parentNode = null; }
  addEventListener(type, callback) {
    if (!listeners.has(type)) listeners.set(type, []);
    listeners.get(type).push(callback);
  }
  removeEventListener(type, callback) {
    listeners.set(type, (listeners.get(type) || []).filter((item) => item !== callback));
  }
}

class FakeVector3 {
  constructor(x = 0, y = 0, z = 0) { this.x = x; this.y = y; this.z = z; }
  copy(value) { this.x = value.x; this.y = value.y; this.z = value.z; return this; }
  clone() { return new FakeVector3(this.x, this.y, this.z); }
  applyQuaternion() { return this; }
}
class FakeQuaternion {
  constructor(x = 0, y = 0, z = 0, w = 1) { this.x = x; this.y = y; this.z = z; this.w = w; }
  copy(value) { this.x = value.x; this.y = value.y; this.z = value.z; this.w = value.w; return this; }
  clone() { return new FakeQuaternion(this.x, this.y, this.z, this.w); }
  invert() { return this; }
  multiply() { return this; }
  setFromAxisAngle() { return this; }
}
class FakeEuler {
  constructor(x = 0, y = 0, z = 0) { this.x = x; this.y = y; this.z = z; }
  copy(value) { this.x = value.x; this.y = value.y; this.z = value.z; return this; }
}

class Socket {
  constructor() { this.readyState = Socket.OPEN; this.sent = []; }
  send(value) { this.sent.push(JSON.parse(value)); }
}
Socket.OPEN = 1;

const scene = { renderer: { xr: { getSession: () => null, getReferenceSpace: () => ({}) } } };

const window = {
  location: { origin: 'https://localhost' },
  addEventListener: (type, callback) => { if (!listeners.has(`window:${type}`)) listeners.set(`window:${type}`, []); listeners.get(`window:${type}`).push(callback); },
  dispatchEvent: (event) => events.push(event),
};
const context = vm.createContext({
  window,
  WebSocket: Socket,
  performance: { now: () => now },
  setInterval: (callback) => { const id = nextTimer++; intervals.set(id, callback); return id; },
  clearInterval: (id) => intervals.delete(id),
  setTimeout: (callback, delay) => { const id = nextTimer++; timeouts.set(id, { callback, delay }); return id; },
  clearTimeout: (id) => timeouts.delete(id),
  CustomEvent: class CustomEvent { constructor(type, init) { this.type = type; this.detail = init?.detail; } },
  URL,
  console,
  document: { createElement: () => new FakeNode(), querySelector: () => null },
  THREE: {
    Vector3: FakeVector3,
    Quaternion: FakeQuaternion,
    Euler: FakeEuler,
    MathUtils: { radToDeg: (value) => value * 180 / Math.PI },
  },
  AFRAME: {
    utils: { throttleTick: (fn) => fn },
    registerComponent: (name, definition) => { context.componentDefinitions[name] = definition; },
  },
  componentDefinitions: {},
});

for (const asset of [
  'src/telerobot/web_ui/js/haptics.js',
  'src/telerobot/web_ui/js/websocket-manager.js',
  'src/telerobot/web_ui/js/components/controller-axes.js',
]) vm.runInContext(fs.readFileSync(asset, 'utf8'), context, { filename: asset });

const Manager = vm.runInContext('WebSocketManager', context);
const manager = new Manager();
manager.connectionStatus = Manager.STATUS_CONNECTED;
manager.socket = new Socket();
window.webSocketManager = manager;

const definition = context.componentDefinitions['controller-axes'];
const el = new FakeNode();
el.id = 'right-hand';
el.sceneEl = scene;
el.getAttribute = () => undefined;
el.object3D = {
  visible: true,
  position: new FakeVector3(0, 0, 0),
  quaternion: new FakeQuaternion(),
  rotation: new FakeEuler(),
  getWorldPosition: (target) => target.copy(el.object3D.position),
  getWorldQuaternion: (target) => target.copy(el.object3D.quaternion),
};
const instance = Object.assign(Object.create(definition), {
  el,
  data: { offset: { x: 0, y: 0, z: 0 }, showPosition: true, showRotation: false, arrowLength: 0.05, arrowRadius: 0.001, coneLength: 0.02, coneRadius: 0.008, textSize: 0.02 },
});
definition.init.call(instance);

// ---- Arc-era smoke: the manager exposes no legacy capture entry, and the
// REAL component tick forwards samples to updateControllerData. ----
const legacyMid = String.fromCharCode(80, 105, 118, 111, 116);
assert.equal(manager[`beginWrist${legacyMid}Capture`], undefined,
  'manager exposes no legacy capture entry');
assert.equal(manager[`cancelWrist${legacyMid}Capture`], undefined,
  'manager exposes no legacy capture cancel');
assert.equal(manager[`_wrist${legacyMid}Capture`], undefined,
  'manager keeps no legacy capture state');
assert.equal(typeof manager.updateControllerData, 'function',
  'manager exposes updateControllerData');
assert.equal(typeof manager.sendControllerData, 'function',
  'manager exposes sendControllerData');

const updates = [];
const nativeUpdate = manager.updateControllerData.bind(manager);
manager.updateControllerData = (hand, pos, rot, joystickX, enabled, extra, frameToken) => {
  updates.push({ hand, pos: pos.slice(), enabled, frameToken });
  return nativeUpdate(hand, pos, rot, joystickX, enabled, extra, frameToken);
};
// Neutral live gamepad so the production poll path runs every tick.
el.components['tracked-controls'] = {
  gamepad: {
    buttons: [0, 1, 2, 3, 4, 5].map(() => ({ pressed: false, touched: false, value: 0 })),
    axes: [0, 0, 0, 0],
  },
};
definition.onControllerConnected.call(instance);

// Token tick: the sample is forwarded with the frame token and coalesced
// (single-hand frame waits; no synchronous packet).
const token = 5000;
now = token;
definition.tick.call(instance, token, 16);
assert.equal(updates.length, 1, 'component tick forwards one sample to the manager');
assert.equal(updates[0].hand, 'right', 'sample carries the component hand');
assert.equal(updates[0].frameToken, token, 'tick threads the frame token through');
assert.deepStrictEqual(Array.from(updates[0].pos), [0, 0, 0], 'neutral cache flows fresh');
assert.equal(updates[0].enabled, false, 'neutral frame stays disabled');
assert.ok(manager._pendingFrameSend, 'single-hand token frame arms the coalescer');
manager._cancelPendingCoalescedSend();
assert.equal(manager._pendingFrameSend, null, 'pending coalesced send cancels cleanly');

// Legacy arg-less tick: the immediate one-packet path still works.
manager.socket.sent.length = 0;
updates.length = 0;
definition.tick.call(instance);
assert.equal(updates.length, 1, 'legacy tick still forwards one sample');
assert.equal(updates[0].frameToken, null, 'legacy tick carries no frame token');
const legacyPackets = manager.socket.sent.filter((m) => m && 'sequence' in m && 'action' in m);
assert.equal(legacyPackets.length, 1, 'legacy tick sends one FramePacket immediately');
assert.deepEqual(Object.keys(legacyPackets[0]).sort(), ['action', 'left', 'right', 'sequence']);
assert.equal(manager._pendingFrameSend, null, 'legacy path arms no pending frame');

// The X spelling is bound on the same production component (Quest left hand).
assert.ok(listeners.has('xbuttondown'), 'left primary X event is wired');
console.log('B6.1 production-path Arc-era checks passed');
