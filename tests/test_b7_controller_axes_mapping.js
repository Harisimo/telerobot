/* B7 Phase A integration: controller-axes mapping driven through the REAL
 * component + REAL bindings resolver + REAL websocket-manager.
 *
 * Plain node test (same style as tests/test_b7_standard_parity.js): loads the
 * real src/telerobot/web_ui/js/websocket-manager.js, js/bindings.js and
 * js/components/controller-axes.js in a Node vm with THREE/A-Frame stubs,
 * instantiates the component via its REAL init (so the runtime-settings event
 * wiring and the connection-status listener are production code), and drives
 * deterministic mapping scenarios for BOTH hands.
 *
 * Covers:
 *  1. Alternative scheme via the runtime-settings event (grip engage, 0.5
 *     hold-neutral, A/B digital gripper both trigger modes, thumbstick X
 *     passthrough, left-hand mirror).
 *  2. Trigger-as-clutch Custom map (engage on trigger, neutral gripper,
 *     neutral frame after release, thumbstick-click reset still fires).
 *  3. Mapping change while engaged, both directions (exactly one falling
 *     edge, fresh-engage latch, zero-delta re-latch, no motion from the
 *     change itself).
 *  4. Continuity with a scheme engaged (connection loss, controller
 *     disconnect, calibration deactivation): universal forced release for
 *     every effective scheme including Standard — a held grip requires a
 *     fresh press (re-latched at the current pose) before enabled=true again.
 *  5. Calibration precedence (neutral packets, A/X still reach the
 *     calibration handlers, forced release of non-Standard on deactivation).
 *  6. Invalid Custom map => Standard fallback + warn-once logging.
 *  7. UI interaction precedence under Alternative (trigger forced 0.5).
 *  8. Unknown/missing scheme or bindings => Standard, no crash.
 *  9. No accidental A/B base behavior (source + behavioral assertions).
 *
 * Run: node tests/test_b7_controller_axes_mapping.js
 */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

// ---- Accurate minimal THREE stubs (same convention as test_b7_standard_parity.js) ----
class V {
  constructor(x = 0, y = 0, z = 0) { this.x = x; this.y = y; this.z = z; }
  copy(v) { this.x = v.x; this.y = v.y; this.z = v.z; return this; }
  clone() { return new V(this.x, this.y, this.z); }
  add(v) { this.x += v.x; this.y += v.y; this.z += v.z; return this; }
  sub(v) { this.x -= v.x; this.y -= v.y; this.z -= v.z; return this; }
  applyQuaternion(q) {
    const { x, y, z } = this;
    const qx = q.x, qy = q.y, qz = q.z, qw = q.w;
    const tx = 2 * (qy * z - qz * y);
    const ty = 2 * (qy * x - qx * z);
    const tz = 2 * (qx * y - qy * x);
    // NOTE: kept identical to the parity harness (tx/ty/tz cross-product
    // expansion); exact rotation math is not under test here.
    this.x = x + qw * tx + (qy * tz - qz * ty);
    this.y = y + qw * ty + (qz * tx - qx * tz);
    this.z = z + qw * tz + (qx * ty - qy * tx);
    return this;
  }
}
class Q {
  constructor(x = 0, y = 0, z = 0, w = 1) { this.x = x; this.y = y; this.z = z; this.w = w; }
  copy(q) { this.x = q.x; this.y = q.y; this.z = q.z; this.w = q.w; return this; }
  clone() { return new Q(this.x, this.y, this.z, this.w); }
  invert() { this.x *= -1; this.y *= -1; this.z *= -1; return this; }
  multiply(q) {
    const ax = this.x, ay = this.y, az = this.z, aw = this.w;
    const bx = q.x, by = q.y, bz = q.z, bw = q.w;
    this.x = aw * bx + ax * bw + ay * bz - az * by;
    this.y = aw * by - ax * bz + ay * bw + az * bx;
    this.z = aw * bz + ax * by - ay * bx + az * bw;
    this.w = aw * bw - ax * bx - ay * by - az * bz;
    return this;
  }
  setFromAxisAngle(axis, angle) {
    const s = Math.sin(angle / 2);
    this.x = axis.x * s; this.y = axis.y * s; this.z = axis.z * s;
    this.w = Math.cos(angle / 2);
    return this;
  }
}
class E {
  constructor(x = 0, y = 0, z = 0) { this.x = x; this.y = y; this.z = z; }
  copy(v) { this.x = v.x; this.y = v.y; this.z = v.z; return this; }
}
const Y_AXIS = new V(0, 1, 0);
const yQuat = (deg) => new Q().setFromAxisAngle(Y_AXIS, (deg * Math.PI) / 180);

// ---- Deterministic time: stubbed performance.now + controllable timers ----
let nowMs = 100000;
const pendingTimers = new Map();
let nextTimerId = 1;

// ---- Fake transport ----
const bus = [];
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
  send(message) {
    const parsed = JSON.parse(message);
    this.sent.push(parsed);
    bus.push(parsed);
  }
  close() { this.closed = true; }
}
FakeSocket.OPEN = 1;
FakeSocket.instances = [];
const lastSocket = () => FakeSocket.instances.at(-1);

// ---- Fake window/document ----
const windowListeners = new Map();
const window = {
  location: { origin: 'http://localhost' },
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
const document = {
  createElement: () => ({ setAttribute: () => {}, appendChild: () => {} }),
  querySelector: () => null,
  querySelectorAll: () => [],
};

const componentDefinitions = {};
const context = vm.createContext({
  AFRAME: {
    utils: { throttleTick: (fn) => fn },
    registerComponent: (name, definition) => { componentDefinitions[name] = definition; },
  },
  window,
  document,
  URL,
  WebSocket: FakeSocket,
  performance: { now: () => nowMs },
  THREE: {
    Vector3: V, Quaternion: Q, Euler: E,
    MathUtils: { radToDeg: (v) => (v * 180) / Math.PI },
  },
  console,
  setTimeout: (fn) => { const id = nextTimerId++; pendingTimers.set(id, fn); return id; },
  clearTimeout: (id) => { pendingTimers.delete(id); },
  setInterval: () => 0,
  clearInterval: () => {},
  CustomEvent: class CustomEvent {
    constructor(type, options = {}) { this.type = type; this.detail = options.detail; }
  },
});
function fireTimers() {
  for (const [id, fn] of [...pendingTimers]) {
    pendingTimers.delete(id);
    fn();
  }
}

// Load order matches index.html: manager, then bindings, then the component.
vm.runInContext(fs.readFileSync('src/telerobot/web_ui/js/websocket-manager.js', 'utf8'), context,
  { filename: 'websocket-manager.js' });
vm.runInContext(fs.readFileSync('src/telerobot/web_ui/js/bindings.js', 'utf8'), context,
  { filename: 'bindings.js' });
vm.runInContext(fs.readFileSync('src/telerobot/web_ui/js/components/controller-axes.js', 'utf8'), context,
  { filename: 'controller-axes.js' });

const manager = window.webSocketManager;
assert.ok(manager && typeof manager.updateControllerData === 'function',
  'real manager singleton is installed');
const definition = componentDefinitions['controller-axes'];
assert.ok(definition, 'controller-axes registers');
const TelerobotBindings = vm.runInContext('globalThis.TelerobotBindings', context);
assert.ok(TelerobotBindings && typeof TelerobotBindings.createResolver === 'function',
  'real bindings module is installed');

// ---- Capture wrappers ----
const updateLog = [];
const nativeUpdate = manager.updateControllerData.bind(manager);
manager.updateControllerData = (hand, pos, rot, joystickX, enabled, extra) => {
  updateLog.push({
    hand, pos: pos.slice(), rot: rot.slice(), joystickX, enabled,
    extra: {
      trigger: extra ? extra.trigger : undefined,
      buttonA: extra ? extra.buttonA : undefined,
      buttonB: extra ? extra.buttonB : undefined,
    },
  });
  return nativeUpdate(hand, pos, rot, joystickX, enabled, extra);
};
const triggerCalls = [];
const nativeTrigger = manager.triggerAction.bind(manager);
manager.triggerAction = (action, durationMs) => {
  triggerCalls.push({ action, durationMs });
  const promise = nativeTrigger(action, durationMs);
  promise.catch(() => {});
  return promise;
};
// Fallback-log counter: only the bindings invalid-map warning counts.
const origWarn = console.warn;
let fallbackWarns = 0;
console.warn = (...args) => {
  try {
    if (args.some((a) => typeof a === 'string' && /invalid control bindings/i.test(a))) {
      fallbackWarns += 1;
    }
  } catch (_) { /* counting must never break logging */ }
  return origWarn(...args);
};

// ---- Component instances via the REAL init (production event wiring) ----
function makeInstance(hand) {
  const listeners = new Map();
  const el = {
    id: hand === 'right' ? 'right-hand' : 'left-hand',
    object3D: {
      visible: true,
      position: new V(),
      quaternion: new Q(),
      rotation: new E(),
      getWorldPosition(t) { return t.copy(this.position); },
      getWorldQuaternion(t) { return t.copy(this.quaternion); },
    },
    components: {},
    getAttribute: () => undefined,
    addEventListener: (name, callback) => {
      const callbacks = listeners.get(name) || [];
      callbacks.push(callback);
      listeners.set(name, callbacks);
    },
    removeEventListener: (name, callback) => {
      const callbacks = listeners.get(name) || [];
      listeners.set(name, callbacks.filter((item) => item !== callback));
    },
    appendChild: () => {},
    removeEventListenerAll: () => listeners.clear(),
  };
  const inst = Object.assign(Object.create(definition), {
    el,
    data: {
      arrowLength: 0.05, arrowRadius: 0.001, coneLength: 0.02, coneRadius: 0.008,
      offset: { x: 0, y: 0, z: 0 }, showPosition: true, showRotation: false,
    },
  });
  // FIX1 harness support: expose a fake WebXR gamepad that mirrors the
  // event-driven fields, so per-tick pollGamepadInputs() reads back the same
  // values production polling would (instead of seeing a missing gamepad and
  // resetting to neutral on every tick). Setting __gamepadAvailable=false
  // simulates controller loss for the stale-input tests. Button 1 (the
  // documented grip/squeeze button) mirrors the physical squeeze state like
  // real hardware: setting __forceGripPollPressed to a boolean overrides the
  // polled grip read (used to simulate a dropped gripup where the event is
  // lost but the live poll reports released).
  inst.__gamepadAvailable = true;
  inst.__forceGripPollPressed = undefined;
  const gamepadButtons = () => {
    const btn = (pressed, value) => ({ pressed: !!pressed, touched: false, value });
    const gripPoll = (typeof inst.__forceGripPollPressed === 'boolean')
      ? inst.__forceGripPollPressed : inst.gripPressed;
    return [
      btn(inst.triggerValue > 0, inst.triggerValue),
      btn(gripPoll, gripPoll ? 1 : 0),
      btn(false, 0),
      btn(inst.thumbstickButtonPressed, inst.thumbstickButtonPressed ? 1 : 0),
      btn(inst.buttonA, inst.buttonA ? 1 : 0),
      btn(inst.buttonB, inst.buttonB ? 1 : 0),
    ];
  };
  el.components['tracked-controls'] = {
    get gamepad() {
      return inst.__gamepadAvailable ? { buttons: gamepadButtons() } : null;
    },
  };
  definition.init.call(inst);
  // Mark the controller tracked (as a real controllerconnected event would).
  definition.onControllerConnected.call(inst);
  // Per-instance engage-edge counters over the production handlers.
  const counts = { rising: 0, falling: 0 };
  const protoRising = definition._onEngageRising;
  const protoFalling = definition._onEngageFalling;
  inst._onEngageRising = function edgeCountedRising() {
    counts.rising += 1;
    return protoRising.call(this);
  };
  inst._onEngageFalling = function edgeCountedFalling() {
    counts.falling += 1;
    return protoFalling.call(this);
  };
  inst.__edgeCounts = counts;
  return inst;
}

function setPose(inst, p, q) {
  inst.el.object3D.position.copy(new V(p[0], p[1], p[2]));
  inst.el.object3D.quaternion.copy(new Q(q.x, q.y, q.z, q.w));
}

let right;
let left;
function tickBoth() {
  nowMs += 16;
  definition.tick.call(right);
  definition.tick.call(left);
}
const gripDown = (inst) => definition.onGripDown.call(inst);
const gripUp = (inst) => definition.onGripUp.call(inst);
const triggerOn = (inst, value) => definition.onTriggerChanged.call(inst, { detail: { value } });
const stickOn = (inst, x) => definition.onThumbstickMoved.call(inst, { detail: { x } });
const aDown = (inst) => definition.onAButtonDown.call(inst);
const aUp = (inst) => definition.onAButtonUp.call(inst);
const bDown = (inst) => definition.onBButtonDown.call(inst);
const bUp = (inst) => definition.onBButtonUp.call(inst);

const P0R = [0.30, 1.20, -0.40];
const P0L = [0.28, 1.18, -0.38];

/** Deliver authoritative runtime settings exactly as the backend would:
 * a socket message handled by the REAL manager, which stores the state and
 * re-broadcasts the window event the REAL component listens for. */
function sendSettingsState(detail) {
  lastSocket().onmessage({ data: JSON.stringify({ type: 'runtime_settings_state', ...detail }) });
}
function sendSettingsAck(detail) {
  lastSocket().onmessage({ data: JSON.stringify({ type: 'runtime_settings_ack', ...detail }) });
}
const PIVOT_BASE = { wrist_pivot_compensation: 'Off', natural_wrist_arc: 'Off' };

function lastUpdateFor(hand) {
  for (let i = updateLog.length - 1; i >= 0; i -= 1) {
    if (updateLog[i].hand === hand) return updateLog[i];
  }
  return null;
}
function stored(hand) { return manager.controllerData[hand]; }
// Values produced inside the vm context carry that realm's Array prototype,
// which assert/strict deepEqual rejects against outer literals (the parity
// harness handles this with JSON cloning). Cross the boundary explicitly.
function plain(value) { return JSON.parse(JSON.stringify(value)); }

function releaseAll() {
  gripUp(right); gripUp(left);
  aUp(right); aUp(left);
  bUp(right); bUp(left);
  triggerOn(right, 0); triggerOn(left, 0);
  stickOn(right, 0); stickOn(left, 0);
  right.thumbstickButtonPressed = false;
  left.thumbstickButtonPressed = false;
  tickBoth();
  tickBoth();
}

function assertNeutralStored(hand, note) {
  const data = stored(hand);
  assert.deepEqual(plain(data.pos), [0, 0, 0], `${note}: stored pos neutral`);
  assert.equal(data.trigger, 0.5, `${note}: stored trigger neutral 0.5`);
  assert.equal(data.joystickX, 0, `${note}: stored joystickX neutral`);
  assert.equal(data.enabled, false, `${note}: stored enabled false`);
}

async function main() {
  // ---- Setup: connect with pivot Off / arc Off ----
  manager.runtimeSettings = { ...PIVOT_BASE };
  manager.wristPivotCalibrations = {};
  const connected = manager.connect();
  lastSocket().onopen();
  assert.equal(await connected, true, 'setup connect succeeds');
  right = makeInstance('right');
  left = makeInstance('left');
  assert.ok(right.controlResolver && left.controlResolver,
    'REAL init wires a binding resolver per component');
  updateLog.length = 0;
  bus.length = 0;
  triggerCalls.length = 0;
  setPose(right, P0R, yQuat(0));
  setPose(left, P0L, yQuat(0));

  // ================= Scenario 1: Alternative via runtime-settings event =================
  sendSettingsState({
    ...PIVOT_BASE,
    control_scheme: 'Alternative',
    gripper_trigger_mode: 'Press Trigger to Open',
  });
  assert.equal(right.controlResolver.getEffectiveConfig().scheme, 'Alternative',
    's1: settings event switches the real resolver to Alternative');
  // Fresh-engage latch: the resolver requires one sample at/below the release
  // threshold before the first engage (stale held inputs can never engage).
  // Tick once with released inputs to clear it, exactly as live frames would.
  tickBoth();
  gripDown(right);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's1: grip engages under Alternative');
  assert.equal(stored('right').enabled, true, 's1: stored enabled true');
  assert.equal(stored('right').trigger, 0.5, 's1: analog absent => trigger exactly 0.5');
  assert.equal(lastUpdateFor('right').enabled, true, 's1: update args carry enabled true');
  assert.equal(lastUpdateFor('right').extra.trigger, 0.5, 's1: update args carry trigger 0.5');
  // Physical trigger must not leak through while it maps to nothing.
  triggerOn(right, 0.9);
  tickBoth();
  assert.equal(stored('right').trigger, 0.5, 's1: raw trigger 0.9 still transmits 0.5');
  assert.equal(right.isGrabbing, true, 's1: still engaged');
  // A (close) press => 0.0, release => 0.5; B (open) press => 1.0 (mode Open).
  aDown(right);
  tickBoth();
  assert.equal(stored('right').trigger, 0.0, 's1: A press closes => trigger 0.0 (mode Open)');
  aUp(right);
  tickBoth();
  assert.equal(stored('right').trigger, 0.5, 's1: A release returns to 0.5');
  bDown(right);
  tickBoth();
  assert.equal(stored('right').trigger, 1.0, 's1: B press opens => trigger 1.0 (mode Open)');
  bUp(right);
  tickBoth();
  assert.equal(stored('right').trigger, 0.5, 's1: B release returns to 0.5');
  // Flip the trigger mode: logical actions keep meaning, values invert.
  const fallingBeforeFlip = right.__edgeCounts.falling;
  sendSettingsState({
    ...PIVOT_BASE,
    control_scheme: 'Alternative',
    gripper_trigger_mode: 'Press Trigger to Close',
  });
  tickBoth();
  assert.equal(right.isGrabbing, true, 's1: mode flip alone does not disengage');
  assert.equal(right.__edgeCounts.falling, fallingBeforeFlip, 's1: mode flip fires no edge');
  aDown(right);
  tickBoth();
  assert.equal(stored('right').trigger, 1.0, 's1: A still closes => trigger 1.0 (mode Close)');
  aUp(right);
  tickBoth();
  bDown(right);
  tickBoth();
  assert.equal(stored('right').trigger, 0.0, 's1: B still opens => trigger 0.0 (mode Close)');
  bUp(right);
  tickBoth();
  // Thumbstick X still passes through while engaged.
  stickOn(right, 0.7);
  tickBoth();
  assert.equal(stored('right').joystickX, 0.7, 's1: thumbstick X passes through engaged');
  assert.equal(lastUpdateFor('right').joystickX, 0.7, 's1: update args carry joystickX');
  stickOn(right, -0.4);
  tickBoth();
  assert.equal(stored('right').joystickX, -0.4, 's1: negative thumbstick X passes through');
  stickOn(right, 0);
  tickBoth();
  // Left hand uses the same mapping (mode Close now active).
  gripDown(left);
  tickBoth();
  assert.equal(left.isGrabbing, true, 's1: left grip engages under Alternative');
  assert.equal(stored('left').trigger, 0.5, 's1: left trigger neutral 0.5');
  aDown(left);
  tickBoth();
  assert.equal(stored('left').trigger, 1.0, 's1: left A closes => 1.0 (mode Close)');
  aUp(left);
  tickBoth();
  bDown(left);
  tickBoth();
  assert.equal(stored('left').trigger, 0.0, 's1: left B opens => 0.0 (mode Close)');
  bUp(left);
  tickBoth();
  stickOn(left, 0.5);
  tickBoth();
  assert.equal(stored('left').joystickX, 0.5, 's1: left thumbstick X passes through');
  stickOn(left, 0);
  tickBoth();
  releaseAll();
  assert.equal(right.isGrabbing, false, 's1: cleanup releases right');
  assert.equal(left.isGrabbing, false, 's1: cleanup releases left');
  console.log('ok 1 - Alternative scheme via runtime-settings event');

  // ================= Scenario 2: trigger-as-clutch Custom map =================
  const clutchMap = {
    grip: 'none',
    trigger: 'engage',
    face_primary: 'none',
    face_secondary: 'none',
    thumbstick_x: 'wrist_roll_analog',
    thumbstick_left: 'none',
    thumbstick_right: 'none',
    thumbstick_up: 'none',
    thumbstick_down: 'none',
  };
  sendSettingsState({ ...PIVOT_BASE, control_scheme: 'Custom', control_bindings: clutchMap });
  assert.equal(right.controlResolver.getEffectiveConfig().scheme, 'Custom',
    's2: custom clutch map takes effect');
  // FIX4: the effective mapping change armed the fresh-engage latch, so the
  // first sample must read <= 0.4 before any press can engage.
  triggerOn(right, 0);
  tickBoth();
  assert.equal(right.isGrabbing, false, 's2: release re-arms after the mapping change');
  triggerOn(right, 0.5);
  tickBoth();
  assert.equal(right.isGrabbing, false, 's2: trigger 0.5 is below the engage threshold');
  triggerOn(right, 0.65);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's2: trigger 0.65 engages');
  assert.equal(stored('right').enabled, true, 's2: stored enabled true');
  assert.equal(stored('right').trigger, 0.5,
    's2: transmitted trigger stays exactly 0.5 while trigger is the clutch');
  assert.equal(lastUpdateFor('right').extra.trigger, 0.5, 's2: update args carry trigger 0.5');
  triggerOn(right, 0.35);
  tickBoth();
  assert.equal(right.isGrabbing, false, 's2: trigger 0.35 releases');
  assert.equal(stored('right').enabled, false, 's2: stored enabled false after release');
  // A neutral frame is producible after release.
  triggerOn(right, 0);
  stickOn(right, 0);
  tickBoth();
  assertNeutralStored('right', 's2: neutral frame after release');
  const neutralUpdate = lastUpdateFor('right');
  assert.equal(neutralUpdate.enabled, false, 's2: neutral update enabled false');
  assert.equal(neutralUpdate.extra.trigger, 0.5, 's2: neutral update trigger 0.5');
  assert.equal(neutralUpdate.joystickX, 0, 's2: neutral update joystickX 0');
  // Thumbstick-click reset still fires under this scheme.
  const resetBefore = triggerCalls.length;
  right.thumbstickButtonPressed = true;
  for (let i = 0; i < 75; i += 1) tickBoth();
  const resets = triggerCalls.slice(resetBefore);
  assert.equal(resets.length, 1, 's2: exactly one reset action fires during the hold');
  assert.deepEqual(
    resets.map((c) => ({ action: c.action, durationMs: c.durationMs })),
    [{ action: 'reset', durationMs: 500 }],
    "s2: reset calls triggerAction('reset', 500)");
  right.thumbstickButtonPressed = false;
  tickBoth();
  fireTimers();
  tickBoth();
  releaseAll();
  console.log('ok 2 - trigger-as-clutch custom map');

  // ================= Scenario 3: mapping change while engaged =================
  async function mappingChangeDirection(from, to, useAck) {
    releaseAll();
    sendSettingsState({ ...PIVOT_BASE, control_scheme: from });
    tickBoth();
    const inst = right;
    const before = { ...inst.__edgeCounts };
    setPose(inst, P0R, yQuat(0));
    gripDown(inst);
    tickBoth();
    assert.equal(inst.isGrabbing, true, `s3 ${from}->${to}: engaged before change`);
    setPose(inst, [P0R[0] + 0.02, P0R[1], P0R[2]], yQuat(10));
    tickBoth();
    const moving = stored('right');
    assert.ok(moving.pos.some((v) => v !== 0), `s3 ${from}->${to}: moving frame is nonzero`);
    // Change the mapping while the grip is still physically held.
    if (useAck) {
      sendSettingsAck({ ...PIVOT_BASE, control_scheme: to });
    } else {
      sendSettingsState({ ...PIVOT_BASE, control_scheme: to });
    }
    tickBoth();
    assert.equal(inst.__edgeCounts.falling, before.falling + 1,
      `s3 ${from}->${to}: exactly one falling edge from the change`);
    assert.equal(inst.__edgeCounts.rising, before.rising + 1,
      `s3 ${from}->${to}: no new rising edge yet`);
    assert.equal(inst.isGrabbing, false, `s3 ${from}->${to}: disengaged after change`);
    // No motion command results from the change itself: pose zeroed and
    // disabled. FIX5 gripper continuity: the change itself also never steps
    // the gripper — the pre-change value is held until a gripper input
    // moves (Alternative rest 0.5 / Standard raw 0 at trigger rest).
    assert.deepEqual(plain(stored('right').pos), [0, 0, 0],
      `s3 ${from}->${to}: change itself commands no motion`);
    assert.equal(stored('right').enabled, false, `s3 ${from}->${to}: disabled after change`);
    assert.equal(stored('right').trigger, from === 'Alternative' ? 0.5 : 0.0,
      `s3 ${from}->${to}: change itself holds the pre-change gripper value`);
    triggerOn(inst, 0.3);
    tickBoth();
    assert.equal(stored('right').trigger, to === 'Standard' ? 0.3 : 0.5,
      `s3 ${from}->${to}: trigger movement resumes the new mapping`);
    triggerOn(inst, 0);
    tickBoth();
    // Input still held: no re-engage across several ticks.
    tickBoth();
    tickBoth();
    tickBoth();
    assert.equal(inst.isGrabbing, false, `s3 ${from}->${to}: no rise while still held`);
    assert.equal(inst.__edgeCounts.rising, before.rising + 1,
      `s3 ${from}->${to}: still exactly one rising total`);
    // Real release clears the fresh-engage latch; move elsewhere first so the
    // re-latch reference proves it came from the CURRENT pose.
    gripUp(inst);
    tickBoth();
    const P1 = [P0R[0] + 0.05, P0R[1] + 0.01, P0R[2] - 0.03];
    setPose(inst, P1, yQuat(-8));
    gripDown(inst);
    tickBoth();
    assert.equal(inst.isGrabbing, true, `s3 ${from}->${to}: fresh engage works after release`);
    assert.equal(inst.__edgeCounts.rising, before.rising + 2,
      `s3 ${from}->${to}: exactly one fresh rising edge`);
    assert.deepEqual(plain(stored('right').pos), [0, 0, 0],
      `s3 ${from}->${to}: first fresh-engage frame has zero pos delta`);
    setPose(inst, [P1[0] + 0.01, P1[1], P1[2]], yQuat(-8));
    tickBoth();
    assert.ok(stored('right').pos.some((v) => v !== 0),
      `s3 ${from}->${to}: motion resumes relative to the fresh latch`);
    gripUp(inst);
    tickBoth();
  }
  await mappingChangeDirection('Alternative', 'Standard', false);
  await mappingChangeDirection('Standard', 'Alternative', true);
  releaseAll();
  console.log('ok 3 - mapping change while engaged (both directions)');

  // ================= Scenario 4: continuity while engaged (universal release) =================
  sendSettingsState({ ...PIVOT_BASE, control_scheme: 'Alternative' });
  tickBoth();
  // 4a: connection loss / reconnect.
  releaseAll();
  setPose(right, P0R, yQuat(0));
  gripDown(right);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's4a: engaged before connection loss');
  const s4aFalling = right.__edgeCounts.falling;
  const s4aRising = right.__edgeCounts.rising;
  manager._setConnectionStatus('disconnected');
  assert.equal(right.isGrabbing, false, 's4a: connection loss forces release (non-Standard)');
  assert.equal(right.__edgeCounts.falling, s4aFalling + 1, 's4a: exactly one falling edge');
  tickBoth();
  tickBoth();
  assert.equal(right.isGrabbing, false, 's4a: no re-engage while still held');
  assert.equal(right.__edgeCounts.rising, s4aRising, 's4a: no rising while held');
  manager._setConnectionStatus('connected');
  tickBoth();
  assert.equal(right.isGrabbing, false, 's4a: reconnect alone does not re-engage');
  gripUp(right);
  tickBoth();
  gripDown(right);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's4a: fresh engage works after release/repress');
  gripUp(right);
  tickBoth();
  // 4b: controller disconnect.
  setPose(right, P0R, yQuat(0));
  gripDown(right);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's4b: engaged before controller disconnect');
  const s4bFalling = right.__edgeCounts.falling;
  const s4bRising = right.__edgeCounts.rising;
  definition.onControllerDisconnected.call(right);
  assert.equal(right.isGrabbing, false, 's4b: disconnect forces release (non-Standard)');
  assert.equal(right.__edgeCounts.falling, s4bFalling + 1, 's4b: exactly one falling edge');
  tickBoth();
  tickBoth();
  assert.equal(right.isGrabbing, false, 's4b: no re-engage while still held');
  assert.equal(right.__edgeCounts.rising, s4bRising, 's4b: no rising while held');
  definition.onControllerConnected.call(right);
  gripUp(right);
  tickBoth();
  gripDown(right);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's4b: fresh engage works after release/repress');
  gripUp(right);
  tickBoth();
  // 4c: calibration deactivation.
  setPose(right, P0R, yQuat(0));
  gripDown(right);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's4c: engaged before calibration');
  const s4cFalling = right.__edgeCounts.falling;
  const s4cRising = right.__edgeCounts.rising;
  manager.setWristPivotCalibrationActive(true);
  tickBoth();
  tickBoth();
  manager.setWristPivotCalibrationActive(false);
  tickBoth();
  assert.equal(right.isGrabbing, false, 's4c: calibration deactivation forces release');
  assert.equal(right.__edgeCounts.falling, s4cFalling + 1, 's4c: exactly one falling edge');
  tickBoth();
  assert.equal(right.isGrabbing, false, 's4c: no re-engage while still held');
  assert.equal(right.__edgeCounts.rising, s4cRising, 's4c: no rising while held');
  gripUp(right);
  tickBoth();
  gripDown(right);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's4c: fresh engage works after release/repress');
  gripUp(right);
  tickBoth();
  // 4d: Standard releases on the continuity hooks exactly like remapped
  // schemes (universal release). A grip held through connection loss,
  // controller disconnect, or calibration deactivation requires a fresh
  // press before enabled=true again, and the fresh engage re-latches at the
  // current pose (no stale-reference jump).
  sendSettingsState({ ...PIVOT_BASE, control_scheme: 'Standard' });
  tickBoth();
  releaseAll();
  const P1R = [0.34, 1.22, -0.42];
  setPose(right, P0R, yQuat(0));
  gripDown(right);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's4d: Standard engaged');
  const s4d = { ...right.__edgeCounts };
  manager._setConnectionStatus('disconnected');
  assert.equal(right.isGrabbing, false, 's4d: connection loss releases Standard');
  assert.equal(right.__edgeCounts.falling, s4d.falling + 1, 's4d: exactly one falling edge');
  tickBoth();
  tickBoth();
  assert.equal(right.isGrabbing, false, 's4d: no re-engage while still held');
  assert.equal(right.__edgeCounts.rising, s4d.rising, 's4d: no rising while held');
  manager._setConnectionStatus('connected');
  tickBoth();
  assert.equal(right.isGrabbing, false, 's4d: reconnect alone does not re-engage');
  assert.equal(stored('right').enabled, false, 's4d: first post-reconnect frame is disengaged');
  // A fresh press after moving re-latches at the CURRENT pose.
  setPose(right, P1R, yQuat(10));
  gripUp(right);
  tickBoth();
  gripDown(right);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's4d: a fresh press re-engages Standard');
  assert.deepEqual(
    plain([right.grabStartPosition.x, right.grabStartPosition.y, right.grabStartPosition.z]),
    P1R,
    's4d: fresh engage latches the current reference, not the pre-loss one');
  gripUp(right);
  tickBoth();
  // Controller disconnect releases Standard immediately too.
  setPose(right, P0R, yQuat(0));
  gripDown(right);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's4d: Standard engaged before disconnect');
  const s4dDisc = { ...right.__edgeCounts };
  definition.onControllerDisconnected.call(right);
  assert.equal(right.isGrabbing, false, 's4d: disconnect releases Standard');
  assert.equal(right.__edgeCounts.falling, s4dDisc.falling + 1, 's4d: exactly one falling edge');
  definition.onControllerConnected.call(right);
  tickBoth();
  assert.equal(right.isGrabbing, false, 's4d: no re-engage without a new press');
  assert.deepEqual(right.__edgeCounts, { rising: s4dDisc.rising, falling: s4dDisc.falling + 1 },
    's4d: no further edges');
  gripUp(right);
  tickBoth();
  gripDown(right);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's4d: a fresh press re-engages Standard after disconnect');
  gripUp(right);
  tickBoth();
  // Calibration deactivation releases Standard while engaged.
  gripDown(right);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's4d: Standard engaged for the calibration check');
  const s4dCal = { ...right.__edgeCounts };
  manager.setWristPivotCalibrationActive(true);
  tickBoth();
  tickBoth();
  manager.setWristPivotCalibrationActive(false);
  tickBoth();
  assert.equal(right.isGrabbing, false, 's4d: calibration deactivation releases Standard');
  assert.equal(right.__edgeCounts.falling, s4dCal.falling + 1, 's4d: exactly one falling edge');
  tickBoth();
  assert.equal(right.isGrabbing, false, 's4d: no re-engage while still held');
  assert.equal(right.__edgeCounts.rising, s4dCal.rising, 's4d: no rising while held');
  gripUp(right);
  tickBoth();
  gripDown(right);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's4d: fresh engage works after calibration release');
  gripUp(right);
  tickBoth();
  console.log('ok 4 - continuity hooks (universal release incl. Standard)');

  // ================= Scenario 5: calibration precedence =================
  sendSettingsState({
    ...PIVOT_BASE, control_scheme: 'Alternative', gripper_trigger_mode: 'Press Trigger to Open',
  });
  tickBoth();
  releaseAll();
  setPose(right, P0R, yQuat(0));
  gripDown(right);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's5: engaged before calibration');
  const s5Edges = { ...right.__edgeCounts };
  let primaryCalls = 0;
  let primaryStateCalls = 0;
  const nativePrimary = manager.handleWristPivotPrimaryButton.bind(manager);
  const nativePrimaryState = manager.setWristPivotPrimaryButtonState.bind(manager);
  manager.handleWristPivotPrimaryButton = (...args) => { primaryCalls += 1; return nativePrimary(...args); };
  manager.setWristPivotPrimaryButtonState = (...args) => {
    primaryStateCalls += 1; return nativePrimaryState(...args);
  };
  try {
    manager.setWristPivotCalibrationActive(true);
    const busAfterActivation = bus.length;
    tickBoth();
    assertNeutralStored('right', 's5: packets neutral while calibrating');
    // A/X presses reach the calibration handlers but change no teleop state.
    aDown(right);
    tickBoth();
    tickBoth();
    assertNeutralStored('right', 's5: still neutral with A held during calibration');
    assert.ok(primaryCalls >= 1, 's5: handleWristPivotPrimaryButton received the A press');
    assert.ok(primaryStateCalls >= 1, 's5: setWristPivotPrimaryButtonState received the A press');
    assert.equal(right.isGrabbing, true, 's5: A does not alter the resolver engage state');
    aUp(right);
    tickBoth();
    bDown(right);
    tickBoth();
    assertNeutralStored('right', 's5: still neutral with B held during calibration');
    bUp(right);
    tickBoth();
    assert.deepEqual(right.__edgeCounts, s5Edges, 's5: no engage edges from A/B during calibration');
    assert.deepEqual(
      bus.slice(busAfterActivation).filter((m) => typeof m.sequence === 'number'), [],
      's5: no controller frames emitted while suspended');
  } finally {
    manager.handleWristPivotPrimaryButton = nativePrimary;
    manager.setWristPivotPrimaryButtonState = nativePrimaryState;
  }
  // Grip is still physically held: deactivation must force-release.
  bus.length = 0;
  manager.setWristPivotCalibrationActive(false);
  tickBoth();
  assert.equal(right.isGrabbing, false, 's5: deactivation forces release (non-Standard engaged)');
  assert.equal(right.__edgeCounts.falling, s5Edges.falling + 1, 's5: exactly one falling edge');
  tickBoth();
  assert.equal(right.isGrabbing, false, 's5: no re-engage while still held');
  gripUp(right);
  tickBoth();
  assertNeutralStored('right', 's5: neutral after release');
  console.log('ok 5 - calibration precedence');

  // ================= Scenario 6: invalid Custom map => Standard fallback, warn once =================
  releaseAll();
  const invalidMap = {
    grip: 'engage',
    trigger: 'engage', // second engage: invalid (exactly one engage required)
    face_primary: 'none',
    face_secondary: 'none',
    thumbstick_x: 'wrist_roll_analog',
    thumbstick_left: 'none',
    thumbstick_right: 'none',
    thumbstick_up: 'none',
    thumbstick_down: 'none',
  };
  const warnsBefore = fallbackWarns;
  sendSettingsState({ ...PIVOT_BASE, control_scheme: 'Custom', control_bindings: invalidMap });
  tickBoth();
  sendSettingsState({ ...PIVOT_BASE, control_scheme: 'Custom', control_bindings: invalidMap });
  tickBoth();
  assert.equal(fallbackWarns - warnsBefore, 1, 's6: fallback warning logged exactly once');
  const effective = right.controlResolver.getEffectiveConfig();
  assert.equal(effective.scheme, 'Standard', 's6: invalid Custom falls back to Standard');
  assert.equal(right.controlResolver.isFallbackActive(), true, 's6: fallback is active');
  // Effective Standard behavior: grip engage + raw trigger + raw thumbstick X.
  setPose(right, P0R, yQuat(0));
  gripDown(right);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's6: grip engages under fallback Standard');
  triggerOn(right, 0.73);
  tickBoth();
  assert.equal(stored('right').trigger, 0.73, 's6: raw trigger passes through');
  stickOn(right, -0.6);
  tickBoth();
  assert.equal(stored('right').joystickX, -0.6, 's6: raw thumbstick X passes through');
  aDown(right);
  tickBoth();
  assert.equal(stored('right').trigger, 0.73, 's6: A does not affect the gripper output');
  aUp(right);
  tickBoth();
  releaseAll();
  console.log('ok 6 - invalid Custom map falls back to Standard with warn-once');

  // ================= Scenario 7: UI interaction precedence under Alternative =================
  sendSettingsState({
    ...PIVOT_BASE, control_scheme: 'Alternative', gripper_trigger_mode: 'Press Trigger to Open',
  });
  tickBoth();
  releaseAll();
  setPose(right, P0R, yQuat(0));
  gripDown(right);
  bDown(right);
  tickBoth();
  assert.equal(stored('right').trigger, 1.0, 's7: B press opens => 1.0 before UI interaction');
  const uiButton = { id: 'ui-test-button' };
  manager.beginUiButtonInteraction(uiButton);
  tickBoth();
  assert.equal(stored('right').trigger, 0.5,
    's7: UI interaction forces stored/transmitted trigger to 0.5 while B held');
  // Layering pin: the component still resolves B=>1.0 in its update args;
  // the manager neutralizes to 0.5 in stored state and on the wire.
  assert.equal(lastUpdateFor('right').extra.trigger, 1.0,
    's7: update args still carry the resolved 1.0 pre-neutralization');
  let lastFrame = null;
  for (let i = bus.length - 1; i >= 0; i -= 1) {
    if (bus[i] && typeof bus[i].sequence === 'number') { lastFrame = bus[i]; break; }
  }
  assert.ok(lastFrame, 's7: a wire frame was emitted');
  assert.equal(lastFrame.right.trigger, 0.5, 's7: wire frame carries trigger 0.5');
  manager.endUiButtonInteraction(uiButton);
  tickBoth();
  assert.equal(stored('right').trigger, 1.0, 's7: end restores normal mapping (B still held)');
  bUp(right);
  tickBoth();
  assert.equal(stored('right').trigger, 0.5, 's7: B release returns to 0.5');
  gripUp(right);
  tickBoth();
  console.log('ok 7 - UI interaction precedence under Alternative');

  // ================= Scenario 8: unknown/missing scheme or bindings =================
  releaseAll();
  assert.doesNotThrow(() => {
    sendSettingsState({ ...PIVOT_BASE, control_scheme: 'BogusScheme' });
    tickBoth();
  }, 's8: unknown scheme does not crash');
  assert.equal(right.controlResolver.getEffectiveConfig().scheme, 'Standard',
    's8: unknown scheme behaves as Standard');
  assert.doesNotThrow(() => {
    sendSettingsState({ ...PIVOT_BASE });
    tickBoth();
  }, 's8: missing scheme does not crash');
  assert.equal(right.controlResolver.getEffectiveConfig().scheme, 'Standard',
    's8: missing scheme behaves as Standard');
  assert.doesNotThrow(() => {
    sendSettingsState({ ...PIVOT_BASE, control_scheme: 'Custom' });
    tickBoth();
  }, 's8: missing bindings do not crash');
  assert.equal(right.controlResolver.getEffectiveConfig().scheme, 'Standard',
    's8: missing bindings behave as Standard');
  // Standard behavior spot-check after the unknown inputs.
  setPose(right, P0R, yQuat(0));
  gripDown(right);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's8: grip engages');
  triggerOn(right, 0.42);
  tickBoth();
  assert.equal(stored('right').trigger, 0.42, 's8: raw trigger passes through');
  stickOn(right, 0.33);
  tickBoth();
  assert.equal(stored('right').joystickX, 0.33, 's8: raw thumbstick X passes through');
  releaseAll();
  console.log('ok 8 - unknown/missing scheme or bindings fall back safely');

  // ================= Scenario 9: no accidental A/B base behavior =================
  const axesSource = fs.readFileSync(
    'src/telerobot/web_ui/js/components/controller-axes.js', 'utf8');
  const managerSource = fs.readFileSync(
    'src/telerobot/web_ui/js/websocket-manager.js', 'utf8');
  for (const [name, source] of [['controller-axes.js', axesSource], ['websocket-manager.js', managerSource]]) {
    assert.ok(!/_apply_base_button_control/i.test(source),
      `s9: ${name} has no _apply_base_button_control-style call`);
    assert.ok(!/applyBaseButton/i.test(source), `s9: ${name} has no applyBaseButton call`);
    assert.ok(!/base_button_control/i.test(source), `s9: ${name} has no base_button_control`);
    assert.ok(!/rotateBase|baseRotation|base_rotation/i.test(source),
      `s9: ${name} has no base-rotation control path`);
  }
  // Behavioral: A/B only affect resolver outputs (trigger), never pose/enable,
  // and never fire robot actions.
  sendSettingsState({
    ...PIVOT_BASE, control_scheme: 'Alternative', gripper_trigger_mode: 'Press Trigger to Open',
  });
  tickBoth();
  releaseAll();
  const actionsBefore = triggerCalls.length;
  setPose(right, P0R, yQuat(0));
  tickBoth();
  const idlePos = plain(stored('right').pos);
  aDown(right);
  tickBoth();
  assert.equal(right.isGrabbing, false, 's9: A alone never engages');
  assert.deepEqual(plain(stored('right').pos), idlePos, 's9: A never moves the pose command');
  assert.equal(stored('right').enabled, false, 's9: A never enables motion');
  bDown(right);
  tickBoth();
  assert.deepEqual(plain(stored('right').pos), idlePos, 's9: A+B never move the pose command');
  aUp(right);
  bUp(right);
  tickBoth();
  gripDown(right);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's9: grip still engages');
  const engagedPosBeforeAB = plain(stored('right').pos);
  aDown(right);
  tickBoth();
  assert.deepEqual(plain(stored('right').pos), engagedPosBeforeAB,
    's9: A while engaged only affects the trigger output, not pose');
  assert.equal(stored('right').enabled, true, 's9: A while engaged keeps motion enabled');
  aUp(right);
  bUp(right);
  tickBoth();
  gripUp(right);
  tickBoth();
  assert.equal(triggerCalls.length, actionsBefore, 's9: A/B never fire robot actions');
  console.log('ok 9 - no accidental A/B base behavior');

  // ================= Scenario 10: trigger clutch is inert during UI clicks =================
  // A Custom map with trigger = engage must not engage while a Quest UI
  // button interaction is active (UI buttons are clicked with the trigger).
  sendSettingsState({ ...PIVOT_BASE, control_scheme: 'Custom', control_bindings: clutchMap });
  tickBoth();
  releaseAll();
  setPose(right, P0R, yQuat(0));
  const uiClutchButton = { id: 'ui-clutch-button' };
  // 10a: engaged clutch + interaction starts mid-hold => forced release.
  triggerOn(right, 0.9);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's10a: trigger 0.9 engages outside UI interaction');
  assert.equal(stored('right').enabled, true, 's10a: enabled true before the interaction');
  const s10aFalling = right.__edgeCounts.falling;
  const s10aRising = right.__edgeCounts.rising;
  manager.beginUiButtonInteraction(uiClutchButton);
  tickBoth();
  assert.equal(right.isGrabbing, false, 's10a: mid-hold interaction forces release');
  assert.equal(right.__edgeCounts.falling, s10aFalling + 1, 's10a: exactly one falling edge');
  assert.equal(right.__edgeCounts.rising, s10aRising, 's10a: no rising edge from the interaction');
  assert.equal(stored('right').enabled, false, 's10a: enabled false after forced release');
  assert.equal(stored('right').trigger, 0.5, 's10a: transmitted trigger exactly 0.5');
  assert.deepEqual(plain(stored('right').pos), [0, 0, 0], 's10a: forced release commands no motion');
  // Still held across ticks: nothing re-engages, no edges at all.
  tickBoth();
  tickBoth();
  assert.equal(right.isGrabbing, false, 's10a: no re-engage while held + interaction active');
  assert.equal(right.__edgeCounts.falling, s10aFalling + 1, 's10a: still exactly one falling edge');
  assert.equal(right.__edgeCounts.rising, s10aRising, 's10a: still no rising edge');
  // 10b: fresh press entirely inside the interaction never engages.
  manager.endUiButtonInteraction(uiClutchButton);
  triggerOn(right, 0);
  tickBoth();
  tickBoth();
  manager.beginUiButtonInteraction(uiClutchButton);
  const s10bEdges = { ...right.__edgeCounts };
  triggerOn(right, 0.9);
  tickBoth();
  tickBoth();
  assert.equal(right.isGrabbing, false, 's10b: press inside the interaction never engages');
  assert.equal(right.__edgeCounts.rising, s10bEdges.rising, 's10b: no rising edge applied');
  assert.equal(stored('right').enabled, false, 's10b: enabled never true');
  assert.equal(lastUpdateFor('right').enabled, false, 's10b: update args carry enabled false');
  assert.equal(stored('right').trigger, 0.5, 's10b: transmitted trigger exactly 0.5');
  assert.equal(lastUpdateFor('right').extra.trigger, 0.5, 's10b: update args carry trigger 0.5');
  assert.deepEqual(plain(stored('right').pos), [0, 0, 0], 's10b: no motion frames during UI click');
  // 10c: ending the interaction while held does not auto-engage (fresh
  // engage required); release + press again engages normally.
  manager.endUiButtonInteraction(uiClutchButton);
  tickBoth();
  tickBoth();
  assert.equal(right.isGrabbing, false, 's10c: ending the interaction does not auto-engage');
  assert.equal(right.__edgeCounts.rising, s10bEdges.rising, 's10c: still no rising edge while held');
  triggerOn(right, 0);
  tickBoth();
  triggerOn(right, 0.9);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's10c: fresh press after release engages normally');
  assert.equal(stored('right').enabled, true, 's10c: enabled true after fresh engage');
  assert.equal(stored('right').trigger, 0.5, 's10c: clutch trigger still transmits 0.5');
  triggerOn(right, 0);
  tickBoth();
  releaseAll();
  // 10d: Standard (grip engage) is unaffected: grip-engaged motion still
  // flows exactly as before (B6.3) while a UI interaction is active.
  sendSettingsState({ ...PIVOT_BASE, control_scheme: 'Standard' });
  tickBoth();
  releaseAll();
  setPose(right, P0R, yQuat(0));
  gripDown(right);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's10d: Standard grip engages');
  const s10dEdges = { ...right.__edgeCounts };
  manager.beginUiButtonInteraction(uiClutchButton);
  setPose(right, [P0R[0] + 0.02, P0R[1], P0R[2]], yQuat(10));
  tickBoth();
  assert.equal(right.isGrabbing, true, 's10d: Standard stays engaged during UI interaction');
  assert.equal(stored('right').enabled, true, 's10d: Standard enabled still flows');
  assert.ok(stored('right').pos.some((v) => v !== 0), 's10d: Standard motion frames still flow');
  assert.equal(lastUpdateFor('right').enabled, true, 's10d: update args carry enabled true');
  assert.equal(stored('right').trigger, 0.5, 's10d: Standard trigger still neutralized to 0.5');
  assert.deepEqual(right.__edgeCounts, s10dEdges, 's10d: no edges from the interaction under Standard');
  manager.endUiButtonInteraction(uiClutchButton);
  gripUp(right);
  tickBoth();
  releaseAll();
  console.log('ok 10 - trigger clutch inert during UI clicks, Standard unaffected');

  // ================= Scenario 11: disconnect clears a latched UI interaction =================
  // Trigger-clutch suppressed during an active UI interaction; a lost
  // controller mid-press clears the suppression so it cannot stay latched
  // while the socket stays alive; a fresh engage works after release+press.
  sendSettingsState({ ...PIVOT_BASE, control_scheme: 'Custom', control_bindings: clutchMap });
  tickBoth();
  releaseAll();
  setPose(right, P0R, yQuat(0));
  const uiLatchButton = { id: 'ui-latch-button' };
  manager.beginUiButtonInteraction(uiLatchButton);
  triggerOn(right, 0.9);
  tickBoth();
  assert.equal(right.isGrabbing, false, 's11: trigger press suppressed during the UI interaction');
  assert.equal(stored('right').enabled, false, 's11: enabled false while suppressed');
  assert.equal(stored('right').trigger, 0.5, 's11: transmitted trigger exactly 0.5 while suppressed');
  assert.equal(manager.hasActiveUiButtonInteraction(), true, 's11: interaction active before disconnect');
  // Lose the controller mid-press (trigger still physically held).
  definition.onControllerDisconnected.call(right);
  assert.equal(manager.hasActiveUiButtonInteraction(), false,
    's11: disconnect clears the UI-interaction suppression');
  assert.equal(right.isGrabbing, false, 's11: still disengaged right after disconnect');
  // Tracking is back; FIX1 cleared the physical press on disconnect, so no
  // stale held value can re-engage.
  definition.onControllerConnected.call(right);
  tickBoth();
  tickBoth();
  assert.equal(right.isGrabbing, false, 's11: cleared press does not auto-engage after reconnect');
  // Release + press again: fresh engage works normally.
  triggerOn(right, 0);
  tickBoth();
  triggerOn(right, 0.9);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's11: fresh engage works after release+press');
  assert.equal(stored('right').enabled, true, 's11: enabled true after fresh engage');
  assert.equal(stored('right').trigger, 0.5, 's11: clutch trigger still transmits 0.5');
  triggerOn(right, 0);
  tickBoth();
  releaseAll();
  manager.endUiButtonInteraction(uiLatchButton); // safe no-op after the clear
  console.log('ok 11 - disconnect clears latched UI interaction, fresh engage works');

  // ================= Scenario 12: stale physical inputs reset (FIX1) =================
  // 12a: Standard grip engaged -> controller disconnect -> subsequent samples
  // transmit enabled=false with no re-engage; a fresh press re-engages.
  sendSettingsState({ ...PIVOT_BASE, control_scheme: 'Standard' });
  tickBoth();
  releaseAll();
  setPose(right, P0R, yQuat(0));
  gripDown(right);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's12a: Standard grip engaged');
  assert.equal(stored('right').enabled, true, 's12a: enabled true while engaged');
  const s12a = { ...right.__edgeCounts };
  definition.onControllerDisconnected.call(right);
  assert.equal(right.gripPressed, false, 's12a: disconnect clears the event-only grip state');
  assert.equal(right.triggerValue, 0, 's12a: disconnect clears the trigger state');
  assert.equal(right.buttonA, false, 's12a: disconnect clears the face-button state');
  assert.equal(right.joystickX, 0, 's12a: disconnect clears the stick axes');
  tickBoth();
  assert.equal(right.isGrabbing, false, 's12a: the next sample emits the falling edge');
  assert.equal(right.__edgeCounts.falling, s12a.falling + 1, 's12a: exactly one falling edge');
  assert.equal(stored('right').enabled, false, 's12a: transmits enabled=false');
  tickBoth();
  tickBoth();
  assert.equal(right.isGrabbing, false, 's12a: no re-engage without a new press');
  assert.equal(right.__edgeCounts.rising, s12a.rising, 's12a: no rising edge');
  definition.onControllerConnected.call(right);
  gripDown(right);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's12a: a fresh press re-engages');
  gripUp(right);
  tickBoth();
  console.log('ok 12a - Standard grip stuck-engage cleared by disconnect');
  // 12b: trigger-clutch engaged -> missing gamepad -> falling edge plus a
  // neutral packet (enabled false, trigger 0.5, joystickX 0).
  sendSettingsState({ ...PIVOT_BASE, control_scheme: 'Custom', control_bindings: clutchMap });
  tickBoth();
  releaseAll();
  triggerOn(right, 0);
  tickBoth();
  triggerOn(right, 0.9);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's12b: clutch engaged');
  const s12b = { ...right.__edgeCounts };
  right.__gamepadAvailable = false; // simulate controller loss: polls see no gamepad
  tickBoth();
  assert.equal(right.triggerValue, 0, 's12b: missing gamepad resets the polled trigger');
  assert.equal(right.isGrabbing, false, 's12b: the next sample emits the falling edge');
  assert.equal(right.__edgeCounts.falling, s12b.falling + 1, 's12b: exactly one falling edge');
  assert.equal(stored('right').enabled, false, 's12b: transmits enabled=false');
  assert.equal(stored('right').trigger, 0.5, 's12b: transmits trigger 0.5');
  assert.equal(stored('right').joystickX, 0, 's12b: transmits joystickX 0');
  const neutral12 = lastUpdateFor('right');
  assert.equal(neutral12.enabled, false, 's12b: neutral update enabled false');
  assert.equal(neutral12.extra.trigger, 0.5, 's12b: neutral update trigger 0.5');
  assert.equal(neutral12.joystickX, 0, 's12b: neutral update joystickX 0');
  tickBoth();
  assert.equal(right.isGrabbing, false, 's12b: no re-engage without a new press');
  right.__gamepadAvailable = true;
  triggerOn(right, 0);
  tickBoth();
  triggerOn(right, 0.9);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's12b: a fresh press re-engages after gamepad return');
  triggerOn(right, 0);
  tickBoth();
  releaseAll();
  console.log('ok 12b - trigger-clutch stuck-engage cleared by missing gamepad');
  // 12c: thumbstick-direction engage -> missing gamepad -> falling edge.
  const stickEngageMap = {
    grip: 'none', trigger: 'none', face_primary: 'none', face_secondary: 'none',
    thumbstick_x: 'none', thumbstick_left: 'none', thumbstick_right: 'engage',
    thumbstick_up: 'none', thumbstick_down: 'none',
  };
  sendSettingsState({ ...PIVOT_BASE, control_scheme: 'Custom', control_bindings: stickEngageMap });
  tickBoth();
  releaseAll();
  stickOn(right, 0);
  tickBoth();
  stickOn(right, 0.9);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's12c: stick-right engaged');
  const s12c = { ...right.__edgeCounts };
  right.__gamepadAvailable = false;
  tickBoth();
  assert.equal(right.joystickX, 0, 's12c: missing gamepad resets the stick axes');
  assert.equal(right.isGrabbing, false, 's12c: the next sample emits the falling edge');
  assert.equal(right.__edgeCounts.falling, s12c.falling + 1, 's12c: exactly one falling edge');
  assert.equal(stored('right').enabled, false, 's12c: transmits enabled=false');
  right.__gamepadAvailable = true;
  stickOn(right, 0);
  tickBoth();
  stickOn(right, 0.9);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's12c: a fresh deflect re-engages');
  releaseAll();
  console.log('ok 12c - thumbstick-direction stuck-engage cleared by missing gamepad');

  // ================= Scenario 13: object3D loss mid-engage (FIX2) =================
  // Without a pose the tick cannot sample; the engaged latch must release
  // for ALL schemes (Standard included) so no latch persists and the first
  // frame after recovery sends no jump.
  sendSettingsState({ ...PIVOT_BASE, control_scheme: 'Standard' });
  tickBoth();
  releaseAll();
  setPose(right, P0R, yQuat(0));
  gripDown(right);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's13: engaged before object3D loss');
  const s13 = { ...right.__edgeCounts };
  const savedObject3D = right.el.object3D;
  right.el.object3D = null;
  tickBoth();
  assert.equal(right.isGrabbing, false, 's13: object3D loss forces release (Standard included)');
  assert.equal(right.__edgeCounts.falling, s13.falling + 1, 's13: exactly one falling edge');
  tickBoth();
  assert.equal(right.__edgeCounts.falling, s13.falling + 1, 's13: the release is idempotent');
  assert.equal(right.isGrabbing, false, 's13: stays released while object3D is missing');
  right.el.object3D = savedObject3D;
  setPose(right, [P0R[0] + 0.5, P0R[1], P0R[2]], yQuat(45));
  tickBoth();
  assert.equal(right.isGrabbing, false, 's13: the recovery frame does not resume engaged (no jump)');
  assert.deepEqual(plain(stored('right').pos), [0, 0, 0], 's13: the recovery frame commands no motion');
  assert.equal(right.__edgeCounts.rising, s13.rising, 's13: no rising edge while still held');
  gripUp(right);
  tickBoth();
  setPose(right, P0R, yQuat(0));
  gripDown(right);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's13: a fresh press re-engages after recovery');
  assert.deepEqual(plain(stored('right').pos), [0, 0, 0], 's13: the fresh latch has zero delta');
  gripUp(right);
  tickBoth();
  releaseAll();
  console.log('ok 13 - object3D loss mid-engage forces release, no jump on return');

  // ================= Scenario 14: panel drags suppress trigger-engage (FIX8) =================
  assert.equal(typeof manager.beginUiGrabInteraction, 'function',
    's14: the manager exposes the grab registry');
  assert.equal(typeof manager.endUiGrabInteraction, 'function',
    's14: the manager exposes the grab registry');
  sendSettingsState({ ...PIVOT_BASE, control_scheme: 'Custom', control_bindings: clutchMap });
  tickBoth();
  releaseAll();
  setPose(right, P0R, yQuat(0));
  triggerOn(right, 0);
  tickBoth();
  const panelEl = { id: 'test-panel' };
  // 14a: grab-start on a panel suppresses a trigger press for the whole drag.
  manager.beginUiGrabInteraction(panelEl);
  assert.equal(manager.hasActiveUiButtonInteraction(), true,
    's14a: a grab counts as an active UI interaction');
  const s14a = { ...right.__edgeCounts };
  triggerOn(right, 0.9);
  tickBoth();
  tickBoth();
  assert.equal(right.isGrabbing, false, 's14a: a trigger press during a panel drag never engages');
  assert.equal(right.__edgeCounts.rising, s14a.rising, 's14a: no rising edge applied');
  assert.equal(stored('right').enabled, false, 's14a: enabled never true');
  assert.deepEqual(plain(stored('right').pos), [0, 0, 0], 's14a: no motion frames during the drag');
  // 14b: a grab-start mid-hold force-releases an engaged clutch.
  manager.endUiGrabInteraction(panelEl);
  triggerOn(right, 0);
  tickBoth();
  triggerOn(right, 0.9);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's14b: a fresh press engages outside the drag');
  const s14b = { ...right.__edgeCounts };
  manager.beginUiGrabInteraction(panelEl);
  tickBoth();
  assert.equal(right.isGrabbing, false, 's14b: a mid-hold grab-start forces release');
  assert.equal(right.__edgeCounts.falling, s14b.falling + 1, 's14b: exactly one falling edge');
  assert.equal(stored('right').enabled, false, 's14b: enabled false after forced release');
  assert.deepEqual(plain(stored('right').pos), [0, 0, 0], 's14b: the forced release commands no motion');
  // 14c: grab-end + fresh press re-engages (fresh engage still required).
  manager.endUiGrabInteraction(panelEl);
  assert.equal(manager.hasActiveUiButtonInteraction(), false, 's14c: grab-end clears the interaction');
  tickBoth();
  tickBoth();
  assert.equal(right.isGrabbing, false, 's14c: ending the drag does not auto-engage');
  triggerOn(right, 0);
  tickBoth();
  triggerOn(right, 0.9);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's14c: a fresh press after grab-end engages');
  triggerOn(right, 0);
  tickBoth();
  releaseAll();
  console.log('ok 14a-c - panel drags suppress trigger-engage, grab-end needs a fresh press');
  // 14d: panel drags do NOT change trigger/gripper neutralization — the pin
  // stays tied ONLY to the vr-button set.
  sendSettingsState({
    ...PIVOT_BASE, control_scheme: 'Alternative', gripper_trigger_mode: 'Press Trigger to Open',
  });
  tickBoth();
  releaseAll();
  bDown(right);
  tickBoth();
  assert.equal(stored('right').trigger, 1.0, 's14d: B press opens => 1.0 before the drag');
  manager.beginUiGrabInteraction(panelEl);
  tickBoth();
  assert.equal(stored('right').trigger, 1.0, 's14d: a drag does not neutralize the gripper output');
  assert.equal(lastUpdateFor('right').extra.trigger, 1.0, 's14d: update args still carry 1.0');
  manager.endUiGrabInteraction(panelEl);
  tickBoth();
  bUp(right);
  tickBoth();
  releaseAll();
  console.log('ok 14d - panel drags leave B6.3 trigger/gripper behavior unchanged');
  // 14e: UI-interaction neutralization still wins over a held gripper value
  // across a mapping change (FIX5 hold armed + vr-button press => 0.5).
  const analogMap = {
    grip: 'engage', trigger: 'gripper_analog', face_primary: 'none', face_secondary: 'none',
    thumbstick_x: 'wrist_roll_analog', thumbstick_left: 'none', thumbstick_right: 'none',
    thumbstick_up: 'none', thumbstick_down: 'none',
  };
  sendSettingsState({ ...PIVOT_BASE, control_scheme: 'Custom', control_bindings: analogMap });
  tickBoth();
  releaseAll();
  triggerOn(right, 0.8);
  tickBoth();
  assert.equal(stored('right').trigger, 0.8, 's14e: analog trigger passes through');
  sendSettingsState({ ...PIVOT_BASE, control_scheme: 'Standard' });
  tickBoth();
  assert.equal(stored('right').trigger, 0.8, 's14e: the mapping change holds the pre-change value');
  const uiHoldButton = { id: 'ui-hold-button' };
  manager.beginUiButtonInteraction(uiHoldButton);
  tickBoth();
  assert.equal(stored('right').trigger, 0.5, 's14e: UI neutralization wins over the held value');
  manager.endUiButtonInteraction(uiHoldButton);
  tickBoth();
  assert.equal(stored('right').trigger, 0.8, 's14e: the hold resumes after the interaction ends');
  triggerOn(right, 0.1);
  tickBoth();
  assert.equal(stored('right').trigger, 0.1, 's14e: trigger movement resumes raw synthesis');
  releaseAll();
  manager.endUiGrabInteraction(panelEl); // safe no-op after the clear
  console.log('ok 14e - UI-interaction neutralization wins over a held gripper value');

  // ================= Scenario 15: UI interactions suppress non-Standard engage =================
  // Face-engage and stick-direction-engage Custom maps cannot engage while a
  // UI interaction is active (vr-button or panel-grab set) and need a fresh
  // transition afterwards. Standard stays exempt (s10d).
  const faceEngageMap = {
    grip: 'none', trigger: 'none', face_primary: 'engage', face_secondary: 'none',
    thumbstick_x: 'wrist_roll_analog', thumbstick_left: 'none', thumbstick_right: 'none',
    thumbstick_up: 'none', thumbstick_down: 'none',
  };
  const stickRightEngageMap = {
    grip: 'none', trigger: 'none', face_primary: 'none', face_secondary: 'none',
    thumbstick_x: 'none', thumbstick_left: 'none', thumbstick_right: 'engage',
    thumbstick_up: 'none', thumbstick_down: 'none',
  };
  // 15a: a face-engage press entirely inside a vr-button interaction never engages.
  sendSettingsState({ ...PIVOT_BASE, control_scheme: 'Custom', control_bindings: faceEngageMap });
  tickBoth();
  releaseAll();
  setPose(right, P0R, yQuat(0));
  const uiFaceButton = { id: 'ui-face-button' };
  manager.beginUiButtonInteraction(uiFaceButton);
  const s15a = { ...right.__edgeCounts };
  aDown(right);
  tickBoth();
  tickBoth();
  assert.equal(right.isGrabbing, false, 's15a: face press inside the interaction never engages');
  assert.equal(right.__edgeCounts.rising, s15a.rising, 's15a: no rising edge applied');
  assert.equal(stored('right').enabled, false, 's15a: enabled never true');
  assert.deepEqual(plain(stored('right').pos), [0, 0, 0], 's15a: no motion frames during UI click');
  // 15b: a panel-grab start mid-hold force-releases the engaged face clutch.
  manager.endUiButtonInteraction(uiFaceButton);
  aUp(right);
  tickBoth();
  aDown(right);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's15b: a fresh press engages outside the interaction');
  const s15b = { ...right.__edgeCounts };
  const panelFaceEl = { id: 'test-panel-face' };
  manager.beginUiGrabInteraction(panelFaceEl);
  tickBoth();
  assert.equal(right.isGrabbing, false, 's15b: a mid-hold panel drag forces release');
  assert.equal(right.__edgeCounts.falling, s15b.falling + 1, 's15b: exactly one falling edge');
  assert.equal(stored('right').enabled, false, 's15b: enabled false after forced release');
  // 15c: drag-end while held does not auto-engage; release + press re-engages.
  manager.endUiGrabInteraction(panelFaceEl);
  tickBoth();
  tickBoth();
  assert.equal(right.isGrabbing, false, 's15c: ending the drag does not auto-engage');
  assert.equal(right.__edgeCounts.rising, s15b.rising, 's15c: still no rising edge while held');
  aUp(right);
  tickBoth();
  aDown(right);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's15c: a fresh press after release engages');
  aUp(right);
  tickBoth();
  console.log('ok 15a-c - face-engage inert during UI interactions, fresh press required');
  // 15d: stick-direction engage is suppressed by a panel-grab interaction.
  sendSettingsState({ ...PIVOT_BASE, control_scheme: 'Custom', control_bindings: stickRightEngageMap });
  tickBoth();
  releaseAll();
  setPose(right, P0R, yQuat(0));
  stickOn(right, 0);
  tickBoth();
  const panelStickEl = { id: 'test-panel-stick' };
  manager.beginUiGrabInteraction(panelStickEl);
  const s15d = { ...right.__edgeCounts };
  stickOn(right, 0.9);
  tickBoth();
  tickBoth();
  assert.equal(right.isGrabbing, false, 's15d: stick deflect inside the drag never engages');
  assert.equal(right.__edgeCounts.rising, s15d.rising, 's15d: no rising edge applied');
  assert.equal(stored('right').enabled, false, 's15d: enabled never true');
  manager.endUiGrabInteraction(panelStickEl);
  tickBoth();
  tickBoth();
  assert.equal(right.isGrabbing, false, 's15d: ending the drag does not auto-engage');
  stickOn(right, 0);
  tickBoth();
  stickOn(right, 0.9);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's15d: a fresh deflect after release engages');
  assert.equal(stored('right').enabled, true, 's15d: enabled true after fresh engage');
  releaseAll();
  manager.endUiGrabInteraction(panelStickEl); // safe no-op after the clear
  console.log('ok 15d - stick-direction engage inert during panel drags, fresh deflect required');

  // ================= Scenario 16: debounced grip-release reconciliation =================
  // A dropped gripup/squeezeend with a live gamepad (button 1 released while
  // gripPressed is true) clears after 5 consecutive polls with exactly one
  // falling release; a genuinely squeezed grip (button 1 pressed) is never
  // cleared; a single disagreeing poll does not clear.
  sendSettingsState({ ...PIVOT_BASE, control_scheme: 'Standard' });
  tickBoth();
  releaseAll();
  setPose(right, P0R, yQuat(0));
  gripDown(right);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's16: Standard grip engaged');
  assert.equal(right.gripPressed, true, 's16: event state pressed');
  // Genuine squeeze: the live poll agrees (button 1 pressed via the mirror).
  const s16genuine = { ...right.__edgeCounts };
  for (let i = 0; i < 20; i += 1) tickBoth();
  assert.equal(right.gripPressed, true, 's16: a squeezed grip is never cleared across many polls');
  assert.equal(right.isGrabbing, true, 's16: still engaged');
  assert.deepEqual(right.__edgeCounts, s16genuine, 's16: no edges from agreeing polls');
  // Dropped gripup: the live poll reports released while the event is stuck.
  right.__forceGripPollPressed = false;
  tickBoth();
  assert.equal(right.gripPressed, true, 's16: a single disagreeing poll does not clear');
  assert.equal(right.isGrabbing, true, 's16: still engaged after one disagreeing poll');
  for (let i = 0; i < 3; i += 1) tickBoth();
  assert.equal(right.gripPressed, true, 's16: four disagreeing polls do not clear');
  assert.equal(right.isGrabbing, true, 's16: still engaged before the debounce trips');
  const s16drop = { ...right.__edgeCounts };
  tickBoth(); // 5th consecutive disagreeing poll
  assert.equal(right.gripPressed, false, 's16: the debounce clears the stuck event state');
  assert.equal(right.isGrabbing, false, 's16: the next sample emits the falling edge');
  assert.equal(right.__edgeCounts.falling, s16drop.falling + 1, 's16: exactly one falling release');
  assert.equal(stored('right').enabled, false, 's16: transmits enabled=false');
  tickBoth();
  tickBoth();
  assert.equal(right.__edgeCounts.falling, s16drop.falling + 1, 's16: no further falling edges');
  assert.equal(right.isGrabbing, false, 's16: stays released');
  right.__forceGripPollPressed = undefined;
  // A fresh press re-engages normally after the reconciliation.
  gripUp(right);
  tickBoth();
  gripDown(right);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's16: a fresh press re-engages after reconciliation');
  gripUp(right);
  tickBoth();
  releaseAll();
  console.log('ok 16 - debounced grip-release reconciliation (5 polls, single release, no false clear)');

  // ================= Scenario 17: tick-sample engage race (phantom-step) =================
  // tick() used to compute display/pos BEFORE pollGamepadInputs() +
  // _sampleControlBindings(). When the resolver engaged during its own sample
  // (polled-trigger clutch: no synchronous event fires, the edge happens
  // inside the tick), the same tick transmitted enabled=true with the
  // pre-sample absolute-pose display values (branched on stale
  // isGrabbing=false) — a ~1.2 m phantom step that wound up the real IK.
  // Engage purely through the tick sample path here (direct field writes, no
  // events) and pin the fix: the first enabled frame must carry exactly zero.
  sendSettingsState({ ...PIVOT_BASE, control_scheme: 'Custom', control_bindings: clutchMap });
  tickBoth();
  releaseAll();
  setPose(right, P0R, yQuat(0));
  right.triggerValue = 0; // direct write: no synchronous re-sample (event path bypassed)
  tickBoth();
  tickBoth();
  assert.equal(right.isGrabbing, false, 's17: released sample re-arms after the mapping change');
  const s17mark = updateLog.length;
  right.triggerValue = 0.9; // direct write: the engage happens inside the tick sample
  tickBoth();
  assert.equal(right.isGrabbing, true, 's17: tick-sample engages the trigger clutch');
  const s17first = lastUpdateFor('right');
  assert.equal(s17first.enabled, true, 's17: first engaged frame enabled');
  assert.deepEqual(plain(s17first.pos), [0, 0, 0],
    's17: first tick-sampled engage frame has exactly zero pos (no absolute leak)');
  // No absolute-pose value leaks into ANY frame of this engage window: every
  // right-hand frame since the engage must be grab-relative (small norm).
  for (let i = s17mark; i < updateLog.length; i += 1) {
    const u = updateLog[i];
    if (u.hand !== 'right') continue;
    const p = plain(u.pos);
    const norm = Math.sqrt(p[0] * p[0] + p[1] * p[1] + p[2] * p[2]);
    assert.ok(norm < 0.05, `s17: frame ${i} stays grab-relative (norm ${norm})`);
  }
  // Subsequent frames stay grab-relative to the fresh latch.
  setPose(right, [P0R[0] + 0.01, P0R[1], P0R[2]], yQuat(0));
  tickBoth();
  const s17rel = plain(stored('right').pos);
  const s17relNorm = Math.sqrt(
    s17rel[0] * s17rel[0] + s17rel[1] * s17rel[1] + s17rel[2] * s17rel[2]);
  assert.ok(s17relNorm > 0 && s17relNorm < 0.05,
    `s17: motion resumes relative to the fresh latch (norm ${s17relNorm})`);
  assert.ok(Math.abs(s17rel[0] - 0.01) < 1e-9 && Math.abs(s17rel[1]) < 1e-9 && Math.abs(s17rel[2]) < 1e-9,
    `s17: relative delta is exactly the post-latch motion (${JSON.stringify(s17rel)})`);
  // The release edge taken through the same tick-sample path is a zero frame.
  right.triggerValue = 0; // direct write: the release happens inside the tick sample
  tickBoth();
  assert.equal(right.isGrabbing, false, 's17: tick-sample releases the trigger clutch');
  assert.equal(stored('right').enabled, false, 's17: release frame disabled');
  assert.deepEqual(plain(stored('right').pos), [0, 0, 0], 's17: release frame has zero pos');
  releaseAll();
  console.log('ok 17a - tick-sample trigger-clutch engage: first frame zero, relative after, zero on release');
  // 17b: the analogous engage in the tick right after a scheme change (the
  // change arms the fresh-engage latch; the first press then engages inside
  // the tick sample, not via a synchronous event).
  const faceClutchMap = {
    grip: 'none',
    trigger: 'none',
    face_primary: 'engage',
    face_secondary: 'none',
    thumbstick_x: 'wrist_roll_analog',
    thumbstick_left: 'none',
    thumbstick_right: 'none',
    thumbstick_up: 'none',
    thumbstick_down: 'none',
  };
  sendSettingsState({ ...PIVOT_BASE, control_scheme: 'Custom', control_bindings: faceClutchMap });
  tickBoth();
  releaseAll();
  setPose(right, P0R, yQuat(0));
  right.buttonA = false; // direct write: no synchronous re-sample
  tickBoth();
  tickBoth();
  assert.equal(right.isGrabbing, false, 's17b: released sample re-arms after the scheme change');
  right.buttonA = true; // direct write: the engage happens inside the tick sample
  tickBoth();
  assert.equal(right.isGrabbing, true, 's17b: tick-sample engages the face clutch after the scheme change');
  assert.equal(lastUpdateFor('right').enabled, true, 's17b: first engaged frame enabled');
  assert.deepEqual(plain(lastUpdateFor('right').pos), [0, 0, 0],
    's17b: first post-scheme-change engage frame has exactly zero pos');
  right.buttonA = false; // direct write: the release happens inside the tick sample
  tickBoth();
  assert.equal(right.isGrabbing, false, 's17b: tick-sample releases the face clutch');
  assert.deepEqual(plain(stored('right').pos), [0, 0, 0], 's17b: release frame has zero pos');
  releaseAll();
  console.log('ok 17b - post-scheme-change tick-sample face engage: first frame zero, zero on release');

  console.log('B7 controller-axes mapping: all 17 scenarios passed '
    + '(Alternative, clutch-custom, mapping-change x2, continuity, calibration, '
    + 'fallback warn-once, UI precedence, unknown-scheme, no-base-behavior, ui-click-clutch, '
    + 'disconnect-clears-ui-latch, stale-input-reset, object3d-loss-release, panel-drag-suppression, '
    + 'nonstandard-ui-suppression, grip-release-debounce, tick-sample-engage-race)');
}

main().then(
  () => { console.warn = origWarn; },
  (error) => { console.warn = origWarn; console.error(error); console.error('B7 controller-axes mapping: FAILED'); process.exit(1); },
);
