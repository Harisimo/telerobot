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
  *     disconnect, mapping-editor suspension): universal forced release for
  *     every effective scheme including Standard — a held grip requires a
  *     fresh press (re-latched at the current pose) before enabled=true again.
  *  5. Mapping-editor precedence (neutral packets at the source, A/B change
  *     no engage state, fresh press required after close).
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
// E1.3 precision-suppression capture: the component reads
// window.telerobotHaptics (absent by default, so cues are skipped); the
// stub records every cue. Window precision-change events are logged so
// suppressed edges can assert no broadcast.
const hapticCalls = [];
window.telerobotHaptics = {
  registerController() {},
  unregisterController() {},
  pulsePrecisionFeedback(hand, active) {
    hapticCalls.push({ hand, active });
    return true;
  },
};
const precisionEvents = [];
window.addEventListener('telerobot-precision-change', (event) => {
  precisionEvents.push(event && event.detail);
});
function resetPrecisionCaps() {
  hapticCalls.length = 0;
  precisionEvents.length = 0;
}
// E1.5 UI-hover fakes (production shape): a press-accepting vr-button the
// hand's ray intersects, and a draggable panel with a grabbable config.
function uiButtonTarget(handInst, { hovered = true, disabled = false } = {}) {
  return {
    classList: { contains: (name) => name === 'clickable' },
    components: {
      'vr-button': {
        isHovered: hovered,
        hoveringController: hovered ? handInst.el : null,
        data: { disabled },
      },
    },
  };
}
function grabPanelTarget(startButtons = 'startButtons: triggerdown; endButtons: triggerup') {
  return {
    classList: { contains: (name) => name === 'draggable' },
    getAttribute: (name) => (name === 'grabbable' ? startButtons : null),
  };
}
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
    components: {
      // E1.5 production shape: the hand raycaster (watches
      // .draggable/.clickable); scenarios set intersectedEls per case.
      raycaster: { intersectedEls: [] },
    },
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
  // Production mirror: the live page resolves the sibling hand through
  // sceneEl.querySelector('#<other>-hand').components['controller-axes'],
  // which the poll lease (_uiLeaseAnyTriggerDown) uses so one hand's tick
  // cannot drain a genuine UI drag the other hand still holds. sceneEl
  // itself is wired once both hands exist (see the setup below); the
  // component link is registered here per instance.
  el.components['controller-axes'] = inst;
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
const stickYOn = (inst, y) => definition.onThumbstickMoved.call(inst, { detail: { x: inst.joystickX, y } });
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
const ARC_BASE = { natural_wrist_arc: 'Off' };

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
  // ---- Setup: connect with arc Off ----
  manager.runtimeSettings = { ...ARC_BASE };
  const connected = manager.connect();
  lastSocket().onopen();
  assert.equal(await connected, true, 'setup connect succeeds');
  right = makeInstance('right');
  left = makeInstance('left');
  // Shared scene stub linking both hands (production mirror, see
  // makeInstance): only querySelector is provided; renderer/xr/frame stay
  // undefined so all XR-gated reads behave exactly as before.
  {
    const sceneStub = {
      querySelector: (sel) => {
        if (sel === '#right-hand') return right.el;
        if (sel === '#left-hand') return left.el;
        return null;
      },
    };
    right.el.sceneEl = sceneStub;
    left.el.sceneEl = sceneStub;
  }
  assert.ok(right.controlResolver && left.controlResolver,
    'REAL init wires a binding resolver per component');
  updateLog.length = 0;
  bus.length = 0;
  triggerCalls.length = 0;
  setPose(right, P0R, yQuat(0));
  setPose(left, P0L, yQuat(0));

  // ================= Scenario 1: Alternative via runtime-settings event =================
  sendSettingsState({
    ...ARC_BASE,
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
  // Physical trigger carries no gripper output, but its 0 -> 0.9 edge
  // toggles session-global precision ON exactly once (Alternative binds
  // the trigger to precision_toggle with the shared analog hysteresis).
  triggerOn(right, 0.9);
  tickBoth();
  assert.equal(stored('right').trigger, 0.5, 's1: raw trigger 0.9 still transmits 0.5');
  assert.equal(right.isGrabbing, true, 's1: still engaged');
  assert.equal(stored('right').precision, true, 's1: trigger edge toggles precision ON exactly once');
  // E1 Alternative: A/B drive digital wrist roll in opposite directions
  // (A right => joystickX +1, B left => -1, both cancel to 0); the analog
  // gripper lives on thumbstick Y (up => 1.0 open, down => 0.0 close);
  // thumbstick X is freed (none); Alternative binds trigger to Precision Mode
  // (face-primary A/X still toggles in Standard).
  aDown(right);
  tickBoth();
  assert.equal(stored('right').joystickX, 1.0, 's1: A press rolls right => joystickX +1.0');
  assert.equal(stored('right').trigger, 0.5, 's1: A press does not move the gripper');
  assert.equal(stored('right').precision, true, 's1: A roll leaves the trigger-toggled precision ON');
  aUp(right);
  tickBoth();
  assert.equal(stored('right').joystickX, 0, 's1: A release returns roll to 0');
  bDown(right);
  tickBoth();
  assert.equal(stored('right').joystickX, -1.0, 's1: B press rolls left => joystickX -1.0');
  bUp(right);
  tickBoth();
  assert.equal(stored('right').joystickX, 0, 's1: B release returns roll to 0');
  aDown(right);
  bDown(right);
  tickBoth();
  assert.equal(stored('right').joystickX, 0, 's1: A+B cancel to 0');
  aUp(right);
  bUp(right);
  tickBoth();
  // Thumbstick Y drives the analog gripper (mode Open).
  stickYOn(right, -1.0);
  tickBoth();
  assert.equal(stored('right').trigger, 1.0, 's1: stick up opens => trigger 1.0 (mode Open)');
  stickYOn(right, 1.0);
  tickBoth();
  assert.equal(stored('right').trigger, 0.0, 's1: stick down closes => trigger 0.0 (mode Open)');
  stickYOn(right, 0);
  tickBoth();
  assert.equal(stored('right').trigger, 0.5, 's1: stick centered returns to 0.5');
  // Thumbstick X is freed: full deflection commands nothing.
  stickOn(right, 0.7);
  tickBoth();
  assert.equal(stored('right').joystickX, 0, 's1: freed thumbstick X stays 0');
  stickOn(right, 0);
  tickBoth();
  // Flip the trigger mode: logical actions keep meaning, values invert for
  // digitals; the analog stick wire and digital roll are mode-independent.
  const fallingBeforeFlip = right.__edgeCounts.falling;
  sendSettingsState({
    ...ARC_BASE,
    control_scheme: 'Alternative',
    gripper_trigger_mode: 'Press Trigger to Close',
  });
  tickBoth();
  assert.equal(right.isGrabbing, true, 's1: mode flip alone does not disengage');
  assert.equal(right.__edgeCounts.falling, fallingBeforeFlip, 's1: mode flip fires no edge');
  aDown(right);
  tickBoth();
  assert.equal(stored('right').joystickX, 1.0, 's1: A still rolls right (mode Close)');
  aUp(right);
  tickBoth();
  bDown(right);
  tickBoth();
  assert.equal(stored('right').joystickX, -1.0, 's1: B still rolls left (mode Close)');
  bUp(right);
  tickBoth();
  stickYOn(right, -1.0);
  tickBoth();
  assert.equal(stored('right').trigger, 1.0, 's1: stick up still wires 1.0 (mode Close)');
  stickYOn(right, 0);
  tickBoth();
  // Thumbstick X is freed (none): deflection commands nothing.
  stickOn(right, 0.7);
  tickBoth();
  assert.equal(stored('right').joystickX, 0, 's1: freed thumbstick X stays 0 (mode Close)');
  stickOn(right, 0);
  tickBoth();
  // Left hand uses the same mapping (mode Close now active).
  gripDown(left);
  tickBoth();
  assert.equal(left.isGrabbing, true, 's1: left grip engages under Alternative');
  assert.equal(stored('left').trigger, 0.5, 's1: left trigger neutral 0.5');
  aDown(left);
  tickBoth();
  assert.equal(stored('left').joystickX, 1.0, 's1: left A rolls right (mode Close)');
  aUp(left);
  tickBoth();
  bDown(left);
  tickBoth();
  assert.equal(stored('left').joystickX, -1.0, 's1: left B rolls left (mode Close)');
  bUp(left);
  tickBoth();
  stickYOn(left, 1.0);
  tickBoth();
  assert.equal(stored('left').trigger, 0.0, 's1: left stick down wires 0.0 (mode Close)');
  stickYOn(left, 0);
  tickBoth();
  stickOn(left, 0.5);
  tickBoth();
  assert.equal(stored('left').joystickX, 0, 's1: left freed thumbstick X stays 0');
  stickOn(left, 0);
  tickBoth();
  // Cleanup: release + fresh trigger edge toggles precision back OFF so
  // later scenarios start from the documented OFF state.
  triggerOn(right, 0);
  tickBoth();
  triggerOn(right, 0.9);
  tickBoth();
  assert.equal(stored('right').precision, false, 's1: second trigger edge toggles precision OFF');
  triggerOn(right, 0);
  tickBoth();
  releaseAll();
  assert.equal(right.isGrabbing, false, 's1: cleanup releases right');
  assert.equal(left.isGrabbing, false, 's1: cleanup releases left');
  console.log('ok 1 - Alternative scheme via runtime-settings event');

  // ================= Scenario 2: trigger-as-clutch Custom map =================
  // Six-key map: the thumbstick is two analog axes (Y Up/Down, X Left/Right).
  const clutchMap = {
    grip: 'none',
    trigger: 'engage',
    face_primary: 'none',
    face_secondary: 'none',
    thumbstick_y: 'none',
    thumbstick_x: 'none',
  };
  sendSettingsState({ ...ARC_BASE, control_scheme: 'Custom', control_bindings: clutchMap });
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
    sendSettingsState({ ...ARC_BASE, control_scheme: from });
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
      sendSettingsAck({ ...ARC_BASE, control_scheme: to });
    } else {
      sendSettingsState({ ...ARC_BASE, control_scheme: to });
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
  sendSettingsState({ ...ARC_BASE, control_scheme: 'Alternative' });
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
  // 4c: mapping-editor open/close.
  setPose(right, P0R, yQuat(0));
  gripDown(right);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's4c: engaged before the editor opens');
  const s4cFalling = right.__edgeCounts.falling;
  const s4cRising = right.__edgeCounts.rising;
  manager.setMappingEditorActive(true);
  tickBoth();
  tickBoth();
  manager.setMappingEditorActive(false);
  tickBoth();
  assert.equal(right.isGrabbing, false, 's4c: editor open forces release');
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
  // controller disconnect, or mapping-editor suspension requires a fresh
  // press before enabled=true again, and the fresh engage re-latches at the
  // current pose (no stale-reference jump).
  sendSettingsState({ ...ARC_BASE, control_scheme: 'Standard' });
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
  // Mapping-editor suspension releases Standard while engaged.
  gripDown(right);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's4d: Standard engaged for the editor check');
  const s4dCal = { ...right.__edgeCounts };
  manager.setMappingEditorActive(true);
  tickBoth();
  tickBoth();
  manager.setMappingEditorActive(false);
  tickBoth();
  assert.equal(right.isGrabbing, false, 's4d: editor suspension releases Standard');
  assert.equal(right.__edgeCounts.falling, s4dCal.falling + 1, 's4d: exactly one falling edge');
  tickBoth();
  assert.equal(right.isGrabbing, false, 's4d: no re-engage while still held');
  assert.equal(right.__edgeCounts.rising, s4dCal.rising, 's4d: no rising while held');
  gripUp(right);
  tickBoth();
  gripDown(right);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's4d: fresh engage works after editor suspension');
  gripUp(right);
  tickBoth();
  console.log('ok 4 - continuity hooks (universal release incl. Standard)');

  // ================= Scenario 5: mapping-editor precedence =================
  // While the Custom Controller Mapping sub-page is open, teleoperation is
  // suspended at the source for EVERY scheme: stored/wire packets stay
  // neutral, A/B change no engage state, and closing the editor needs a
  // fresh press before enabled=true again.
  sendSettingsState({
    ...ARC_BASE, control_scheme: 'Alternative', gripper_trigger_mode: 'Press Trigger to Open',
  });
  tickBoth();
  releaseAll();
  setPose(right, P0R, yQuat(0));
  gripDown(right);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's5: engaged before the editor opens');
  const s5Edges = { ...right.__edgeCounts };
  manager.setMappingEditorActive(true);
  const busAfterOpen = bus.length;
  tickBoth();
  assertNeutralStored('right', 's5: packets neutral while the editor is open');
  assert.equal(right.isGrabbing, false, 's5: editor open forces release');
  // A/B presses change no engage state while suspended.
  aDown(right);
  tickBoth();
  tickBoth();
  assertNeutralStored('right', 's5: still neutral with A held while suspended');
  assert.equal(right.__edgeCounts.rising, s5Edges.rising, 's5: A causes no rising edge');
  aUp(right);
  tickBoth();
  bDown(right);
  tickBoth();
  assertNeutralStored('right', 's5: still neutral with B held while suspended');
  bUp(right);
  tickBoth();
  assert.equal(right.__edgeCounts.falling, s5Edges.falling + 1, 's5: exactly one falling edge');
  assert.equal(right.__edgeCounts.rising, s5Edges.rising, 's5: no rising edge from A/B while suspended');
  // Frames still flow while suspended, but every wire frame is neutral.
  const suspendedFrames = bus.slice(busAfterOpen).filter((m) => typeof m.sequence === 'number');
  assert.ok(suspendedFrames.length > 0, 's5: frames still flow while suspended');
  for (const frame of suspendedFrames) {
    assert.equal(frame.right.enabled, false, 's5: suspended wire frame disabled');
    assert.deepEqual(plain(frame.right.pos), [0, 0, 0], 's5: suspended wire frame neutral');
    assert.equal(frame.right.trigger, 0.5, 's5: suspended wire frame holds the gripper neutral');
  }
  // Grip is still physically held: closing the editor must not re-engage.
  bus.length = 0;
  manager.setMappingEditorActive(false);
  tickBoth();
  assert.equal(right.isGrabbing, false, 's5: no re-engage after close while still held');
  assert.equal(right.__edgeCounts.falling, s5Edges.falling + 1, 's5: still exactly one falling edge');
  tickBoth();
  assert.equal(right.isGrabbing, false, 's5: no re-engage while still held');
  gripUp(right);
  tickBoth();
  assertNeutralStored('right', 's5: neutral after release');
  console.log('ok 5 - mapping-editor precedence');

  // ================= Scenario 6: invalid Custom map => Standard fallback, warn once =================
  releaseAll();
  const invalidMap = {
    grip: 'engage',
    trigger: 'engage', // second engage: invalid (exactly one engage required)
    face_primary: 'none',
    face_secondary: 'none',
    thumbstick_y: 'none',
    thumbstick_x: 'wrist_roll_analog',
  };
  const warnsBefore = fallbackWarns;
  sendSettingsState({ ...ARC_BASE, control_scheme: 'Custom', control_bindings: invalidMap });
  tickBoth();
  sendSettingsState({ ...ARC_BASE, control_scheme: 'Custom', control_bindings: invalidMap });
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
  // E1 Alternative drives the gripper from thumbstick Y (B is wrist roll
  // now): hold stick-up for a 1.0 open demand, then verify the UI press
  // pins stored/wire trigger to 0.5 while the update args keep the
  // resolved 1.0.
  sendSettingsState({
    ...ARC_BASE, control_scheme: 'Alternative', gripper_trigger_mode: 'Press Trigger to Open',
  });
  tickBoth();
  releaseAll();
  setPose(right, P0R, yQuat(0));
  gripDown(right);
  stickYOn(right, -1.0);
  tickBoth();
  assert.equal(stored('right').trigger, 1.0, 's7: stick-up opens => 1.0 before UI interaction');
  const uiButton = { id: 'ui-test-button' };
  manager.beginUiButtonInteraction(uiButton);
  // Genuine-active shape: the UI press holds the physical trigger, so the
  // poll lease (which drains only trigger-released entries) leaves the set
  // intact. Alternative binds trigger to Precision Mode (no gripper output),
  // so the hold changes no resolved gripper output.
  triggerOn(right, 0.9);
  tickBoth();
  assert.equal(stored('right').trigger, 0.5,
    's7: UI interaction forces stored/transmitted trigger to 0.5 while stick held');
  // Layering pin: the component still resolves stick=>1.0 in its update args;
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
  triggerOn(right, 0);
  tickBoth();
  assert.equal(stored('right').trigger, 1.0, 's7: end restores normal mapping (stick still held)');
  stickYOn(right, 0);
  tickBoth();
  assert.equal(stored('right').trigger, 0.5, 's7: stick centered returns to 0.5');
  gripUp(right);
  tickBoth();
  console.log('ok 7 - UI interaction precedence under Alternative');

  // ================= Scenario 8: unknown/missing scheme or bindings =================
  releaseAll();
  assert.doesNotThrow(() => {
    sendSettingsState({ ...ARC_BASE, control_scheme: 'BogusScheme' });
    tickBoth();
  }, 's8: unknown scheme does not crash');
  assert.equal(right.controlResolver.getEffectiveConfig().scheme, 'Standard',
    's8: unknown scheme behaves as Standard');
  assert.doesNotThrow(() => {
    sendSettingsState({ ...ARC_BASE });
    tickBoth();
  }, 's8: missing scheme does not crash');
  assert.equal(right.controlResolver.getEffectiveConfig().scheme, 'Standard',
    's8: missing scheme behaves as Standard');
  assert.doesNotThrow(() => {
    sendSettingsState({ ...ARC_BASE, control_scheme: 'Custom' });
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
    ...ARC_BASE, control_scheme: 'Alternative', gripper_trigger_mode: 'Press Trigger to Open',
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
  sendSettingsState({ ...ARC_BASE, control_scheme: 'Custom', control_bindings: clutchMap });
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
  sendSettingsState({ ...ARC_BASE, control_scheme: 'Standard' });
  tickBoth();
  releaseAll();
  setPose(right, P0R, yQuat(0));
  gripDown(right);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's10d: Standard grip engages');
  const s10dEdges = { ...right.__edgeCounts };
  manager.beginUiButtonInteraction(uiClutchButton);
  // Genuine-active shape (see s7): the UI press holds the trigger, so the
  // poll lease leaves the set intact for the neutralization assertions.
  // Standard maps trigger to analog, so the 0.9 hold is pinned to 0.5.
  triggerOn(right, 0.9);
  setPose(right, [P0R[0] + 0.02, P0R[1], P0R[2]], yQuat(10));
  tickBoth();
  assert.equal(right.isGrabbing, true, 's10d: Standard stays engaged during UI interaction');
  assert.equal(stored('right').enabled, true, 's10d: Standard enabled still flows');
  assert.ok(stored('right').pos.some((v) => v !== 0), 's10d: Standard motion frames still flow');
  assert.equal(lastUpdateFor('right').enabled, true, 's10d: update args carry enabled true');
  assert.equal(stored('right').trigger, 0.5, 's10d: Standard trigger still neutralized to 0.5');
  assert.deepEqual(right.__edgeCounts, s10dEdges, 's10d: no edges from the interaction under Standard');
  manager.endUiButtonInteraction(uiClutchButton);
  triggerOn(right, 0);
  gripUp(right);
  tickBoth();
  releaseAll();
  console.log('ok 10 - trigger clutch inert during UI clicks, Standard unaffected');

  // ================= Scenario 11: disconnect clears a latched UI interaction =================
  // Trigger-clutch suppressed during an active UI interaction; a lost
  // controller mid-press clears the suppression so it cannot stay latched
  // while the socket stays alive; a fresh engage works after release+press.
  sendSettingsState({ ...ARC_BASE, control_scheme: 'Custom', control_bindings: clutchMap });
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
  sendSettingsState({ ...ARC_BASE, control_scheme: 'Standard' });
  tickBoth();
  releaseAll();
  setPose(right, P0R, yQuat(0));
  gripDown(right);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's12a: Standard grip engaged');
  assert.equal(stored('right').enabled, true, 's12a: enabled true while engaged');
  assert.equal(right.gripAnalogValue, 1, 's12a: squeeze source held at 1 before disconnect');
  const s12a = { ...right.__edgeCounts };
  definition.onControllerDisconnected.call(right);
  assert.equal(right.gripPressed, false, 's12a: disconnect clears the event-only grip state');
  assert.equal(right.triggerValue, 0, 's12a: disconnect clears the trigger state');
  assert.equal(right.gripAnalogValue, 0, 's12a: disconnect clears the squeeze source to raw 0 (finger-off, not 0.5 hold-neutral)');
  assert.equal(right.gripAnalogValue, right.triggerValue, 's12a: analog reset parity (both raw 0)');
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
  sendSettingsState({ ...ARC_BASE, control_scheme: 'Custom', control_bindings: clutchMap });
  tickBoth();
  releaseAll();
  triggerOn(right, 0);
  tickBoth();
  triggerOn(right, 0.9);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's12b: clutch engaged');
  // Hold the squeeze source too so the loss-path reset is non-vacuous
  // (the clutch map leaves grip unbound, so this cannot engage or move).
  gripDown(right);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's12b: squeeze hold does not disturb the clutch');
  assert.equal(right.gripAnalogValue, 1, 's12b: squeeze source held at 1 before loss');
  const s12b = { ...right.__edgeCounts };
  right.__gamepadAvailable = false; // simulate controller loss: polls see no gamepad
  tickBoth();
  assert.equal(right.triggerValue, 0, 's12b: missing gamepad resets the polled trigger');
  assert.equal(right.gripAnalogValue, 0, 's12b: missing gamepad resets the squeeze source to raw 0 (finger-off, not 0.5 hold-neutral)');
  assert.equal(right.gripAnalogValue, right.triggerValue, 's12b: analog reset parity (both raw 0)');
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
  // 12c: face-engage -> missing gamepad -> falling edge.
  const faceEngageMap12 = {
    grip: 'none', trigger: 'none', face_primary: 'engage', face_secondary: 'none',
    thumbstick_y: 'none', thumbstick_x: 'none',
  };
  sendSettingsState({ ...ARC_BASE, control_scheme: 'Custom', control_bindings: faceEngageMap12 });
  tickBoth();
  releaseAll();
  aUp(right);
  tickBoth();
  aDown(right);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's12c: face engaged');
  const s12c = { ...right.__edgeCounts };
  right.__gamepadAvailable = false;
  tickBoth();
  assert.equal(right.buttonA, false, 's12c: missing gamepad resets the polled face button');
  assert.equal(right.isGrabbing, false, 's12c: the next sample emits the falling edge');
  assert.equal(right.__edgeCounts.falling, s12c.falling + 1, 's12c: exactly one falling edge');
  assert.equal(stored('right').enabled, false, 's12c: transmits enabled=false');
  right.__gamepadAvailable = true;
  aUp(right);
  tickBoth();
  aDown(right);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's12c: a fresh press re-engages');
  releaseAll();
  console.log('ok 12c - face-engage stuck-engage cleared by missing gamepad');

  // ================= Scenario 13: object3D loss mid-engage (FIX2) =================
  // Without a pose the tick cannot sample; the engaged latch must release
  // for ALL schemes (Standard included) so no latch persists and the first
  // frame after recovery sends no jump.
  sendSettingsState({ ...ARC_BASE, control_scheme: 'Standard' });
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
  sendSettingsState({ ...ARC_BASE, control_scheme: 'Custom', control_bindings: clutchMap });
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
  // stays tied ONLY to the vr-button set. E1 Alternative holds the open
  // demand on thumbstick Y (B is wrist roll now).
  sendSettingsState({
    ...ARC_BASE, control_scheme: 'Alternative', gripper_trigger_mode: 'Press Trigger to Open',
  });
  tickBoth();
  releaseAll();
  stickYOn(right, -1.0);
  tickBoth();
  assert.equal(stored('right').trigger, 1.0, 's14d: stick-up opens => 1.0 before the drag');
  manager.beginUiGrabInteraction(panelEl);
  tickBoth();
  assert.equal(stored('right').trigger, 1.0, 's14d: a drag does not neutralize the gripper output');
  assert.equal(lastUpdateFor('right').extra.trigger, 1.0, 's14d: update args still carry 1.0');
  manager.endUiGrabInteraction(panelEl);
  tickBoth();
  stickYOn(right, 0);
  tickBoth();
  releaseAll();
  console.log('ok 14d - panel drags leave B6.3 trigger/gripper behavior unchanged');
  // 14e: UI-interaction neutralization still wins over a held gripper value
  // across a mapping change (FIX5 hold armed + vr-button press => 0.5).
  const analogMap = {
    grip: 'engage', trigger: 'gripper_analog', face_primary: 'none', face_secondary: 'none',
    thumbstick_y: 'none', thumbstick_x: 'wrist_roll_analog',
  };
  sendSettingsState({ ...ARC_BASE, control_scheme: 'Custom', control_bindings: analogMap });
  tickBoth();
  releaseAll();
  triggerOn(right, 0.8);
  tickBoth();
  assert.equal(stored('right').trigger, 0.8, 's14e: analog trigger passes through');
  sendSettingsState({ ...ARC_BASE, control_scheme: 'Standard' });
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
  // Face-engage Custom maps cannot engage while a
  // UI interaction is active (vr-button or panel-grab set) and need a fresh
  // transition afterwards. Standard stays exempt (s10d).
  const faceEngageMap = {
    grip: 'none', trigger: 'none', face_primary: 'engage', face_secondary: 'none',
    thumbstick_y: 'none', thumbstick_x: 'none',
  };
  const faceSecondaryEngageMap = {
    grip: 'none', trigger: 'none', face_primary: 'none', face_secondary: 'engage',
    thumbstick_y: 'none', thumbstick_x: 'none',
  };
  // 15a: a face-engage press entirely inside a vr-button interaction never engages.
  sendSettingsState({ ...ARC_BASE, control_scheme: 'Custom', control_bindings: faceEngageMap });
  tickBoth();
  releaseAll();
  setPose(right, P0R, yQuat(0));
  const uiFaceButton = { id: 'ui-face-button' };
  manager.beginUiButtonInteraction(uiFaceButton);
  // Genuine-active shape (see s7): hold the trigger so the poll lease keeps
  // the set. The face-engage map leaves trigger unmapped, so the hold is inert.
  triggerOn(right, 0.9);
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
  triggerOn(right, 0);
  aUp(right);
  tickBoth();
  aDown(right);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's15b: a fresh press engages outside the interaction');
  const s15b = { ...right.__edgeCounts };
  const panelFaceEl = { id: 'test-panel-face' };
  manager.beginUiGrabInteraction(panelFaceEl);
  // The drag itself holds the trigger (genuine-active shape, see s7).
  triggerOn(right, 0.9);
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
  triggerOn(right, 0);
  tickBoth();
  aDown(right);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's15c: a fresh press after release engages');
  aUp(right);
  tickBoth();
  console.log('ok 15a-c - face-engage inert during UI interactions, fresh press required');
  // 15d: face-secondary engage is suppressed by a panel-grab interaction.
  sendSettingsState({ ...ARC_BASE, control_scheme: 'Custom', control_bindings: faceSecondaryEngageMap });
  tickBoth();
  releaseAll();
  setPose(right, P0R, yQuat(0));
  bUp(right);
  tickBoth();
  const panelStickEl = { id: 'test-panel-stick' };
  manager.beginUiGrabInteraction(panelStickEl);
  // Genuine-active shape (see s7): the drag holds the trigger; the face
  // map leaves trigger unmapped so the hold is inert.
  triggerOn(right, 0.9);
  const s15d = { ...right.__edgeCounts };
  bDown(right);
  tickBoth();
  tickBoth();
  assert.equal(right.isGrabbing, false, 's15d: B press inside the drag never engages');
  assert.equal(right.__edgeCounts.rising, s15d.rising, 's15d: no rising edge applied');
  assert.equal(stored('right').enabled, false, 's15d: enabled never true');
  manager.endUiGrabInteraction(panelStickEl);
  triggerOn(right, 0);
  tickBoth();
  tickBoth();
  assert.equal(right.isGrabbing, false, 's15d: ending the drag does not auto-engage');
  bUp(right);
  tickBoth();
  bDown(right);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's15d: a fresh press after release engages');
  assert.equal(stored('right').enabled, true, 's15d: enabled true after fresh engage');
  releaseAll();
  manager.endUiGrabInteraction(panelStickEl); // safe no-op after the clear
  console.log('ok 15d - face-secondary engage inert during panel drags, fresh press required');

  // ================= Scenario 16: debounced grip-release reconciliation =================
  // A dropped gripup/squeezeend with a live gamepad (button 1 released while
  // gripPressed is true) clears once the mismatch has persisted at least
  // 139 ms of wall-clock time since the first disagreeing poll, with exactly
  // one falling release. Derivation: the previous 5-poll trip at the
  // physically measured admitted cadence of 35.97 Hz is
  // 5 x (1000/35.97) = 139.0 ms; the trip is poll-count independent, so at
  // this harness's 16 ms cadence it lands on the 10th disagreeing poll
  // (+144 ms). A genuinely squeezed grip (button 1 pressed) is never
  // cleared; a disagreeing burst under 139 ms does not clear; any agreeing
  // poll resets both the diagnostic streak and the window start.
  sendSettingsState({ ...ARC_BASE, control_scheme: 'Standard' });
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
  // Each tickBoth advances the fake clock 16 ms; polls 1-9 span +128 ms.
  right.__forceGripPollPressed = false;
  tickBoth(); // 1st disagreeing poll (+0 ms): the window opens, no trip
  assert.equal(right.gripPressed, true, 's16: a single disagreeing poll does not clear');
  assert.equal(right.isGrabbing, true, 's16: still engaged after one disagreeing poll');
  for (let i = 0; i < 3; i += 1) tickBoth(); // polls 2-4 (+48 ms < 139 ms)
  assert.equal(right.gripPressed, true, 's16: four disagreeing polls (48 ms) do not clear');
  assert.equal(right.isGrabbing, true, 's16: still engaged before the debounce trips');
  for (let i = 0; i < 5; i += 1) tickBoth(); // polls 5-9 (+128 ms < 139 ms)
  assert.equal(right.gripPressed, true, 's16: nine disagreeing polls (128 ms) still do not clear');
  assert.equal(right.isGrabbing, true, 's16: still engaged under 139 ms');
  const s16drop = { ...right.__edgeCounts };
  tickBoth(); // 10th disagreeing poll (+144 ms >= 139 ms): trips
  assert.equal(right.gripPressed, false, 's16: the debounce clears the stuck event state');
  assert.equal(right.isGrabbing, false, 's16: the next sample emits the falling edge');
  assert.equal(right.__edgeCounts.falling, s16drop.falling + 1, 's16: exactly one falling release');
  assert.equal(stored('right').enabled, false, 's16: transmits enabled=false');
  tickBoth();
  tickBoth();
  assert.equal(right.__edgeCounts.falling, s16drop.falling + 1, 's16: no further falling edges');
  assert.equal(right.isGrabbing, false, 's16: stays released');
  right.__forceGripPollPressed = undefined;
  // Agreeing poll resets the window: re-engage, disagree briefly (< 139 ms),
  // agree once, then disagree again — the restarted streak needs its own full
  // 139 ms before it can trip.
  gripUp(right);
  tickBoth();
  gripDown(right);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's16: re-engaged for the reset check');
  right.__forceGripPollPressed = false;
  for (let i = 0; i < 4; i += 1) tickBoth(); // 4 disagreeing polls (+48 ms)
  assert.equal(right.gripPressed, true, 's16: a short disagreeing burst does not clear');
  right.__forceGripPollPressed = true; // one agreeing poll: the window resets
  tickBoth();
  assert.equal(right.gripPressed, true, 's16: an agreeing poll keeps the press');
  assert.equal(right._gripReleaseMismatchStartMs, null, 's16: an agreeing poll clears the window start');
  assert.equal(right._gripReleaseMismatchCount, 0, 's16: an agreeing poll clears the diagnostic streak');
  right.__forceGripPollPressed = false; // a new streak starts here
  for (let i = 0; i < 5; i += 1) tickBoth(); // polls 1-5 of the new streak (+64 ms)
  assert.equal(right.gripPressed, true, 's16: the restarted streak under 139 ms does not clear');
  assert.equal(right.isGrabbing, true, 's16: still engaged in the restarted streak');
  for (let i = 0; i < 4; i += 1) tickBoth(); // polls 6-9 of the new streak (+128 ms)
  assert.equal(right.gripPressed, true, 's16: the restarted streak at 128 ms still does not clear');
  const s16restart = { ...right.__edgeCounts };
  tickBoth(); // poll 10 of the new streak (+144 ms >= 139 ms): trips
  assert.equal(right.gripPressed, false, 's16: the restarted streak trips at >= 139 ms');
  assert.equal(right.__edgeCounts.falling, s16restart.falling + 1, 's16: the restarted streak emits one falling release');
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
  console.log('ok 16 - debounced grip-release reconciliation (139 ms wall-clock, single release, no false clear)');

  // ================= Scenario 17: tick-sample engage race (phantom-step) =================
  // tick() used to compute display/pos BEFORE pollGamepadInputs() +
  // _sampleControlBindings(). When the resolver engaged during its own sample
  // (polled-trigger clutch: no synchronous event fires, the edge happens
  // inside the tick), the same tick transmitted enabled=true with the
  // pre-sample absolute-pose display values (branched on stale
  // isGrabbing=false) — a ~1.2 m phantom step that wound up the real IK.
  // Engage purely through the tick sample path here (direct field writes, no
  // events) and pin the fix: the first enabled frame must carry exactly zero.
  sendSettingsState({ ...ARC_BASE, control_scheme: 'Custom', control_bindings: clutchMap });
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
    thumbstick_y: 'none',
    thumbstick_x: 'none',
  };
  sendSettingsState({ ...ARC_BASE, control_scheme: 'Custom', control_bindings: faceClutchMap });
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

  // ================= Scenario 18: grip-engage is never suppressed =================
  // The physical failure signature (Alternative, engageInput=grip, grip=true,
  // uiButtonActive=true => enabled=false) must no longer occur: with a UI
  // interaction active — stranded (trigger released, no release event) or
  // genuinely held — a grip press still produces enabled=true + a rising
  // edge and is NOT force-released. Covers both the vr-button set and the
  // panel-grab set.
  sendSettingsState({
    ...ARC_BASE, control_scheme: 'Alternative', gripper_trigger_mode: 'Press Trigger to Open',
  });
  tickBoth();
  releaseAll();
  setPose(right, P0R, yQuat(0));
  const uiGripButton = { id: 'ui-grip-button' };
  const uiGripPanel = { id: 'ui-grip-panel' };
  // 18a: stranded entries (trigger released): the synchronous grip press
  // observes the still-active sets and must engage anyway; later ticks drain
  // the ghosts via the lease.
  manager.beginUiButtonInteraction(uiGripButton);
  manager.beginUiGrabInteraction(uiGripPanel);
  assert.equal(manager.hasActiveUiButtonInteraction(), true, 's18a: stranded entries active');
  assert.equal(right.controlResolver.getEngageInputId(), 'grip', 's18a: engage input is grip');
  const s18a = { ...right.__edgeCounts };
  // The press observes the still-stranded sets synchronously (stored frames
  // are only written by ticks): the resolver must latch, not force-release.
  gripDown(right);
  assert.equal(right.isGrabbing, true, 's18a: grip engages while stranded entries are active');
  assert.equal(right.__edgeCounts.rising, s18a.rising + 1, 's18a: exactly one rising edge');
  assert.equal(right.__edgeCounts.falling, s18a.falling, 's18a: no force-release falling edge');
  tickBoth();
  assert.equal(manager.hasActiveUiButtonInteraction(), false, 's18a: poll lease drains the ghosts');
  assert.equal(right.isGrabbing, true, 's18a: still engaged after the drain (failure signature gone)');
  assert.equal(stored('right').enabled, true, 's18a: stored enabled true');
  assert.equal(lastUpdateFor('right').enabled, true, 's18a: update args carry enabled true');
  setPose(right, [P0R[0] + 0.02, P0R[1], P0R[2]], yQuat(10));
  tickBoth();
  assert.ok(stored('right').pos.some((v) => v !== 0), 's18a: motion flows after the drain');
  assert.equal(right.isGrabbing, true, 's18a: still engaged while moving');
  gripUp(right);
  tickBoth();
  manager.endUiButtonInteraction(uiGripButton); // safe no-op after the drain
  manager.endUiGrabInteraction(uiGripPanel); // safe no-op after the drain
  // 18b: genuinely held interaction (trigger held by the UI press): grip
  // engages and stays engaged across ticks, with motion, and no edges from
  // the interaction itself.
  releaseAll();
  setPose(right, P0R, yQuat(0));
  manager.beginUiButtonInteraction(uiGripButton);
  manager.beginUiGrabInteraction(uiGripPanel);
  triggerOn(right, 0.9); // the UI press holds the trigger (Alternative: inert)
  tickBoth();
  assert.equal(manager.hasActiveUiButtonInteraction(), true, 's18b: held interaction stays active');
  const s18b = { ...right.__edgeCounts };
  gripDown(right);
  tickBoth();
  tickBoth();
  assert.equal(right.isGrabbing, true, 's18b: grip engages during a held UI interaction');
  assert.equal(right.__edgeCounts.rising, s18b.rising + 1, 's18b: exactly one rising edge');
  assert.equal(right.__edgeCounts.falling, s18b.falling, 's18b: no force-release while held');
  assert.equal(stored('right').enabled, true, 's18b: enabled true while held');
  setPose(right, [P0R[0] + 0.02, P0R[1], P0R[2]], yQuat(10));
  tickBoth();
  assert.ok(stored('right').pos.some((v) => v !== 0), 's18b: motion flows during a held UI interaction');
  manager.endUiButtonInteraction(uiGripButton);
  manager.endUiGrabInteraction(uiGripPanel);
  triggerOn(right, 0);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's18b: ending the interaction does not disengage grip');
  gripUp(right);
  tickBoth();
  releaseAll();
  console.log('ok 18 - grip-engage never suppressed (stranded + held UI interactions)');
  // 18c: Custom grip-engage map is exempt too (no scheme-name branching).
  const gripEngageMap = {
    grip: 'engage', trigger: 'none', face_primary: 'none', face_secondary: 'none',
    thumbstick_y: 'none', thumbstick_x: 'none',
  };
  sendSettingsState({ ...ARC_BASE, control_scheme: 'Custom', control_bindings: gripEngageMap });
  tickBoth();
  releaseAll();
  setPose(right, P0R, yQuat(0));
  const uiCustomGrip = { id: 'ui-custom-grip' };
  manager.beginUiButtonInteraction(uiCustomGrip);
  assert.equal(right.controlResolver.getEngageInputId(), 'grip', 's18c: custom engage input is grip');
  const s18c = { ...right.__edgeCounts };
  gripDown(right);
  assert.equal(right.isGrabbing, true, 's18c: custom grip-engage works with a stranded entry active');
  assert.equal(right.__edgeCounts.rising, s18c.rising + 1, 's18c: exactly one rising edge');
  assert.equal(right.__edgeCounts.falling, s18c.falling, 's18c: no force-release');
  gripUp(right);
  tickBoth();
  releaseAll();
  manager.endUiButtonInteraction(uiCustomGrip); // safe no-op after the drain
  console.log('ok 18c - Custom grip-engage map exempt from the gate');

  // ================= Scenario 19: lease drains ghosts, keeps genuine suppression =================
  // Custom trigger-clutch: stranded entries drain once the trigger is
  // released; a genuinely held UI press keeps trigger engage suppressed with
  // zero motion, and re-engage needs release<=0.4 plus a fresh press (a
  // partial release to 0.5 is neither).
  sendSettingsState({ ...ARC_BASE, control_scheme: 'Custom', control_bindings: clutchMap });
  tickBoth();
  releaseAll();
  setPose(right, P0R, yQuat(0));
  triggerOn(right, 0);
  tickBoth();
  // 19a: strand both sets with the trigger released -> drained by the lease.
  const ghostButton = { id: 'ghost-button' };
  const ghostPanel = { id: 'ghost-panel' };
  manager.beginUiButtonInteraction(ghostButton);
  manager.beginUiGrabInteraction(ghostPanel);
  assert.equal(manager.hasActiveUiButtonInteraction(), true, 's19a: ghost entries active');
  tickBoth();
  assert.equal(manager.hasActiveUiButtonInteraction(), false, 's19a: lease drains ghost entries');
  tickBoth();
  assert.equal(manager.hasActiveUiButtonInteraction(), false, 's19a: drain is stable');
  // 19b: genuine held press keeps suppression with zero motion.
  triggerOn(right, 0);
  tickBoth();
  const heldButton = { id: 'held-button' };
  manager.beginUiButtonInteraction(heldButton);
  triggerOn(right, 0.9); // the UI press holds the trigger
  tickBoth();
  tickBoth();
  assert.equal(manager.hasActiveUiButtonInteraction(), true, 's19b: held interaction survives ticks');
  const s19b = { ...right.__edgeCounts };
  triggerOn(right, 0.9); // press the clutch into the active interaction
  tickBoth();
  tickBoth();
  assert.equal(right.isGrabbing, false, 's19b: clutch press during the hold never engages');
  assert.equal(right.__edgeCounts.rising, s19b.rising, 's19b: no rising edge applied');
  assert.equal(stored('right').enabled, false, 's19b: enabled never true');
  assert.deepEqual(plain(stored('right').pos), [0, 0, 0], 's19b: no motion frames during the hold');
  // 19c: partial release to 0.5 (above the 0.4 release threshold, still held
  // for the lease) clears neither the latch nor the set; a re-press cannot
  // engage until a full release<=0.4 plus a fresh press.
  triggerOn(right, 0.5);
  tickBoth();
  tickBoth();
  assert.equal(manager.hasActiveUiButtonInteraction(), true, 's19c: 0.5 still counts as held for the lease');
  triggerOn(right, 0.9);
  tickBoth();
  assert.equal(right.isGrabbing, false, 's19c: re-press without a <=0.4 release cannot engage');
  assert.equal(right.__edgeCounts.rising, s19b.rising, 's19c: still no rising edge');
  manager.endUiButtonInteraction(heldButton);
  triggerOn(right, 0);
  tickBoth();
  tickBoth();
  assert.equal(manager.hasActiveUiButtonInteraction(), false, 's19c: end clears the interaction');
  triggerOn(right, 0.9);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's19c: fresh press after full release engages');
  assert.equal(right.__edgeCounts.rising, s19b.rising + 1, 's19c: exactly one fresh rising edge');
  assert.equal(stored('right').enabled, true, 's19c: enabled true after fresh engage');
  triggerOn(right, 0);
  tickBoth();
  releaseAll();
  console.log('ok 19 - poll lease drains ghosts, held UI keeps trigger-clutch suppression + fresh-press rule');

  // ================= Scenario 20: effective-config change clears stranded sets =================
  // A stranded entry does not survive a scheme switch (the switch already
  // force-releases + re-arms fresh-engage, so clearing cannot auto-engage).
  // A no-op rebroadcast (changed=false) leaves a genuine held interaction alone.
  sendSettingsState({ ...ARC_BASE, control_scheme: 'Alternative' });
  tickBoth();
  releaseAll();
  const strandButton = { id: 'strand-button' };
  manager.beginUiButtonInteraction(strandButton); // stranded: trigger released
  assert.equal(manager.hasActiveUiButtonInteraction(), true, 's20: stranded entry active');
  sendSettingsState({ ...ARC_BASE, control_scheme: 'Standard' }); // effective change
  assert.equal(manager.hasActiveUiButtonInteraction(), false, 's20: scheme change clears stranded entries');
  // No-op rebroadcast keeps a genuine held interaction.
  const heldButton2 = { id: 'held-button-2' };
  manager.beginUiButtonInteraction(heldButton2);
  triggerOn(right, 0.9);
  tickBoth();
  assert.equal(manager.hasActiveUiButtonInteraction(), true, 's20: held interaction active');
  sendSettingsState({ ...ARC_BASE, control_scheme: 'Standard' }); // same effective mapping
  tickBoth();
  assert.equal(manager.hasActiveUiButtonInteraction(), true,
    's20: no-op rebroadcast keeps a genuine held interaction');
  manager.endUiButtonInteraction(heldButton2);
  triggerOn(right, 0);
  tickBoth();
  releaseAll();
  console.log('ok 20 - effective-config change clears stranded sets, no-op keeps held ones');

  // ================= Scenario 21: effective change keeps a genuine pin =================
  // Standard, grip-engaged, UI button genuinely held (trigger 0.9, manager
  // pins wire trigger to 0.5): an effective mapping change to a Custom map
  // with an ANALOG trigger must NOT drop the pin, or the next frame would
  // transmit the raw held 0.9 to the gripper. After the trigger releases,
  // the lease drains and a fresh grip engage works.
  const analogGripMap = {
    grip: 'engage', trigger: 'gripper_analog', face_primary: 'none', face_secondary: 'none',
    thumbstick_y: 'none', thumbstick_x: 'none',
  };
  sendSettingsState({ ...ARC_BASE, control_scheme: 'Standard' });
  tickBoth();
  releaseAll();
  setPose(right, P0R, yQuat(0));
  gripDown(right);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's21: Standard grip engaged');
  const pinButton = { id: 'pin-button' };
  manager.beginUiButtonInteraction(pinButton);
  triggerOn(right, 0.9); // the UI press holds the trigger
  tickBoth();
  assert.equal(manager.hasActiveUiButtonInteraction(), true, 's21: genuine interaction active');
  assert.equal(stored('right').trigger, 0.5, 's21: pin neutralizes the held raw trigger');
  const s21 = { ...right.__edgeCounts };
  sendSettingsState({ ...ARC_BASE, control_scheme: 'Custom', control_bindings: analogGripMap });
  tickBoth();
  assert.equal(manager.hasActiveUiButtonInteraction(), true,
    's21: effective change preserves the genuinely held interaction');
  assert.equal(lastUpdateFor('right').extra.trigger, 0.9,
    's21: the new analog map still resolves the held 0.9 underneath');
  assert.equal(stored('right').trigger, 0.5,
    's21: wire trigger stays pinned at 0.5, raw 0.9 never reaches the gripper');
  assert.equal(right.__edgeCounts.rising, s21.rising, 's21: no arm engage from the change');
  assert.equal(right.__edgeCounts.falling, s21.falling + 1,
    's21: exactly one falling edge (mapping-change release)');
  tickBoth();
  assert.equal(manager.hasActiveUiButtonInteraction(), true,
    's21: still held across ticks');
  assert.equal(stored('right').trigger, 0.5, 's21: pin holds while the trigger is held');
  // Release the trigger: the lease drains on the next poll, and a fresh grip
  // engage works afterwards.
  manager.endUiButtonInteraction(pinButton);
  triggerOn(right, 0);
  tickBoth();
  tickBoth();
  assert.equal(manager.hasActiveUiButtonInteraction(), false, 's21: drained after release');
  gripUp(right);
  tickBoth();
  setPose(right, P0R, yQuat(0));
  gripDown(right);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's21: fresh grip engage works after the drain');
  assert.equal(stored('right').enabled, true, 's21: enabled true after fresh engage');
  gripUp(right);
  tickBoth();
  releaseAll();
  console.log('ok 21 - effective change preserves a genuine pin, lease drains after release');

  // ================= Scenario 22: sibling-hand lease =================
  // Own trigger released, sibling trigger held >0.1 with an active
  // interaction: the lease must NOT drain; sibling release drains.
  sendSettingsState({ ...ARC_BASE, control_scheme: 'Custom', control_bindings: clutchMap });
  tickBoth();
  releaseAll();
  triggerOn(right, 0);
  triggerOn(left, 0);
  tickBoth();
  const sibButton = { id: 'sibling-button' };
  manager.beginUiButtonInteraction(sibButton);
  triggerOn(left, 0.9); // sibling hand holds its trigger
  tickBoth();
  assert.equal(manager.hasActiveUiButtonInteraction(), true, 's22: interaction active');
  tickBoth();
  tickBoth();
  assert.equal(manager.hasActiveUiButtonInteraction(), true,
    's22: sibling-held trigger keeps the lease (no drain)');
  assert.equal(right._reconcileStrandedUiInteractions(), false,
    's22: reconcile reports no drain while the sibling holds');
  triggerOn(left, 0); // sibling releases
  tickBoth();
  assert.equal(manager.hasActiveUiButtonInteraction(), false,
    's22: sibling release drains the lease');
  manager.endUiButtonInteraction(sibButton); // safe no-op after the drain
  releaseAll();
  console.log('ok 22 - sibling-held trigger keeps the lease, sibling release drains');

  // ================= Scenario 23: mapping-editor suspension =================
  // While the Custom Controller Mapping sub-page is open
  // (manager.mappingEditorActive, set by the panel entry/exit hooks),
  // robot teleoperation is SUSPENDED for every scheme (Standard included)
  // and every engage input (grip included): immediate release, neutral
  // gripper/roll output, zero motion frames. Leaving the editor restores
  // normal sampling but stays released/rearmed: a Clutch held through the
  // exit needs release + a fresh press before motion (existing B5
  // semantics via the requireFreshEngage latch). Uses the existing
  // release/rearm/suppression machinery (forceRelease + the shared sample
  // gate + updateControllerData neutralization); no parallel state machine.
  assert.equal(manager.setMappingEditorActive(true), true, 's23: enabling flips the flag');
  assert.equal(manager.setMappingEditorActive(true), false, 's23: enabling is idempotent');
  assert.equal(manager.setMappingEditorActive(false), true, 's23: disabling flips the flag back');
  assert.equal(manager.setMappingEditorActive(false), false, 's23: disabling is idempotent');
  // 23a: Alternative grip engaged -> editor opens -> immediate release.
  sendSettingsState({
    ...ARC_BASE, control_scheme: 'Alternative', gripper_trigger_mode: 'Press Trigger to Open',
  });
  tickBoth();
  releaseAll();
  setPose(right, P0R, yQuat(0));
  gripDown(right);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's23a: engaged before the editor opens');
  assert.equal(stored('right').enabled, true, 's23a: enabled true before the editor opens');
  const s23a = { ...right.__edgeCounts };
  manager.setMappingEditorActive(true);
  tickBoth();
  assert.equal(right.isGrabbing, false, 's23a: opening the editor releases immediately');
  assert.equal(right.__edgeCounts.falling, s23a.falling + 1, 's23a: exactly one falling edge');
  assert.equal(right.__edgeCounts.rising, s23a.rising, 's23a: no rising edge from the open');
  assert.equal(stored('right').enabled, false, 's23a: stored enabled false');
  assert.equal(stored('right').trigger, 0.5, 's23a: stored trigger neutral 0.5');
  assert.equal(stored('right').joystickX, 0, 's23a: stored joystickX neutral');
  assert.deepEqual(plain(stored('right').pos), [0, 0, 0], 's23a: release commands no motion');
  // 23b: while open, every motion source is suppressed with neutral pins.
  const s23b = { ...right.__edgeCounts };
  gripDown(right);
  triggerOn(right, 0.9);
  aDown(right);
  bDown(right);
  stickOn(right, 0.8);
  right.joystickY = -0.6;
  tickBoth();
  tickBoth();
  assert.equal(right.isGrabbing, false, 's23b: Grip squeeze never engages while open');
  assert.deepEqual(right.__edgeCounts, s23b, 's23b: no edges from any input while open');
  assert.equal(stored('right').enabled, false, 's23b: enabled never true');
  assert.equal(lastUpdateFor('right').enabled, false, 's23b: update args carry enabled false');
  assert.equal(right._resolvedTrigger, 0.5, 's23b: resolved trigger pinned 0.5');
  assert.equal(right._resolvedJoystickX, 0, 's23b: resolved joystickX pinned 0');
  assert.equal(lastUpdateFor('right').extra.trigger, 0.5, 's23b: update args carry trigger 0.5');
  assert.equal(lastUpdateFor('right').joystickX, 0, 's23b: update args carry joystickX 0');
  assert.deepEqual(plain(stored('right').pos), [0, 0, 0], 's23b: no motion frames while open');
  gripUp(right);
  aUp(right);
  bUp(right);
  triggerOn(right, 0);
  stickOn(right, 0);
  right.joystickY = 0;
  tickBoth();
  // 23c: Standard (grip engage) is suspended too — no Standard exemption.
  manager.setMappingEditorActive(false);
  tickBoth();
  sendSettingsState({ ...ARC_BASE, control_scheme: 'Standard' });
  tickBoth();
  releaseAll();
  setPose(right, P0R, yQuat(0));
  gripDown(right);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's23c: Standard grip engages outside the editor');
  const s23c = { ...right.__edgeCounts };
  manager.setMappingEditorActive(true);
  tickBoth();
  assert.equal(right.isGrabbing, false, 's23c: Standard releases when the editor opens');
  assert.equal(right.__edgeCounts.falling, s23c.falling + 1, 's23c: exactly one falling edge');
  triggerOn(right, 0.9);
  setPose(right, [P0R[0] + 0.02, P0R[1], P0R[2]], yQuat(10));
  tickBoth();
  assert.equal(right.isGrabbing, false, 's23c: Standard cannot re-engage while open');
  assert.equal(stored('right').enabled, false, 's23c: Standard enabled false while open');
  assert.ok(plain(stored('right').pos).every((v) => v === 0), 's23c: Standard motion blocked while open');
  assert.equal(stored('right').trigger, 0.5, 's23c: Standard trigger neutralized while open');
  assert.deepEqual(right.__edgeCounts, { rising: s23c.rising, falling: s23c.falling + 1 },
    's23c: no further edges while open');
  triggerOn(right, 0);
  tickBoth();
  // 23d: exit while the Clutch is physically held -> still no motion;
  // release + fresh press -> motion resumes.
  gripDown(right); // Clutch physically held through the exit
  tickBoth();
  assert.equal(right.isGrabbing, false, 's23d: still disengaged with the Clutch held inside');
  manager.setMappingEditorActive(false); // Back-equivalent exit (draft discard)
  tickBoth();
  tickBoth();
  assert.equal(right.isGrabbing, false, 's23d: exit while held does not auto-engage');
  assert.equal(stored('right').enabled, false, 's23d: enabled false after exit while held');
  assert.deepEqual(plain(stored('right').pos), [0, 0, 0], 's23d: no motion after exit while held');
  assert.deepEqual(right.__edgeCounts, { rising: s23c.rising, falling: s23c.falling + 1 },
    's23d: no edges from the exit itself');
  gripUp(right);
  tickBoth();
  setPose(right, P0R, yQuat(0));
  gripDown(right);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's23d: fresh press after release re-engages');
  assert.equal(right.__edgeCounts.rising, s23c.rising + 1, 's23d: exactly one fresh rising edge');
  assert.equal(stored('right').enabled, true, 's23d: enabled true after fresh engage');
  setPose(right, [P0R[0] + 0.01, P0R[1], P0R[2]], yQuat(0));
  tickBoth();
  assert.ok(stored('right').pos.some((v) => v !== 0), 's23d: motion resumes after fresh engage');
  gripUp(right);
  tickBoth();
  console.log('ok 23a-d - mapping editor suspends every scheme incl. Standard, exit needs a fresh press');
  // 23e: gripper mappings (analog + digital combo) stay neutral while open.
  const gripperComboMap = {
    grip: 'engage', trigger: 'gripper_analog', face_primary: 'gripper_open',
    face_secondary: 'none', thumbstick_y: 'none', thumbstick_x: 'none',
  };
  sendSettingsState({ ...ARC_BASE, control_scheme: 'Custom', control_bindings: gripperComboMap });
  tickBoth();
  releaseAll();
  triggerOn(right, 0);
  tickBoth();
  setPose(right, P0R, yQuat(0));
  gripDown(right);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's23e: engaged before the editor opens');
  triggerOn(right, 0.8);
  tickBoth();
  assert.equal(stored('right').trigger, 0.8, 's23e: analog trigger drives the gripper engaged');
  aDown(right);
  tickBoth();
  assert.equal(stored('right').trigger, 1.0, 's23e: digital Open takes over while engaged');
  const s23e = { ...right.__edgeCounts };
  manager.setMappingEditorActive(true);
  tickBoth();
  assert.equal(right.isGrabbing, false, 's23e: opening releases');
  assert.equal(right.__edgeCounts.falling, s23e.falling + 1, 's23e: exactly one falling edge');
  assert.equal(right._resolvedTrigger, 0.5, 's23e: analog+digital combo pinned 0.5 while open');
  assert.equal(stored('right').trigger, 0.5, 's23e: stored trigger 0.5 while open');
  assert.equal(lastUpdateFor('right').extra.trigger, 0.5, 's23e: update args carry 0.5 while open');
  tickBoth();
  assert.deepEqual(right.__edgeCounts, { rising: s23e.rising, falling: s23e.falling + 1 },
    's23e: no further edges while open');
  manager.setMappingEditorActive(false);
  tickBoth();
  assert.equal(right.isGrabbing, false, 's23e: exit while held does not auto-engage');
  aUp(right);
  gripUp(right);
  triggerOn(right, 0);
  tickBoth();
  gripDown(right);
  tickBoth();
  assert.equal(right.isGrabbing, true, 's23e: fresh press re-engages after exit');
  triggerOn(right, 0.8);
  tickBoth();
  assert.equal(stored('right').trigger, 0.8, 's23e: analog resumes after fresh engage');
  releaseAll();
  manager.setMappingEditorActive(false); // safe no-op (already closed)
  console.log('ok 23e - analog + digital gripper combo neutral while open, resumes after');

  // ================= Scenario 24: E1.3 precision inhibited during UI/editor suspension =================
  // Control case (no suspension): the same Alternative trigger edge toggles
  // exactly once, with one haptic cue and one window event — no regression.
  sendSettingsState({
    ...ARC_BASE, control_scheme: 'Alternative', gripper_trigger_mode: 'Press Trigger to Open',
  });
  tickBoth();
  TelerobotBindings._resetPrecisionForTests();
  releaseAll();
  tickBoth();
  resetPrecisionCaps();
  setPose(right, P0R, yQuat(0));
  triggerOn(right, 0.9);
  tickBoth();
  assert.equal(stored('right').precision, true, 's24: unsuspended trigger edge toggles precision ON');
  assert.equal(hapticCalls.length, 1, 's24: exactly one haptic cue on the edge');
  assert.deepEqual([hapticCalls[0].hand, hapticCalls[0].active], ['right', true],
    's24: cue fires on the triggering hand with ON');
  assert.equal(precisionEvents.length, 1, 's24: exactly one precision event on the edge');
  assert.deepEqual([precisionEvents[0].active, precisionEvents[0].hand], [true, 'right'],
    's24: event carries ON + hand');
  triggerOn(right, 0);
  tickBoth();
  triggerOn(right, 0.9);
  tickBoth();
  assert.equal(stored('right').precision, false, 's24: second unsuspended edge toggles OFF');
  assert.equal(hapticCalls.length, 2, 's24: second edge cues again');
  triggerOn(right, 0);
  tickBoth();
  resetPrecisionCaps();
  assert.equal(stored('right').precision, false, 's24: precondition precision OFF');
  // 24a: Alternative + UI interaction + trigger cross => no toggle, no
  // haptic, no event, global state unchanged.
  const uiPrecisionButton = { id: 'ui-precision-button' };
  manager.beginUiButtonInteraction(uiPrecisionButton);
  triggerOn(right, 0.9);
  tickBoth();
  tickBoth();
  assert.equal(stored('right').precision, false, 's24a: trigger cross during UI toggles nothing');
  assert.equal(hapticCalls.length, 0, 's24a: no haptic cue during UI');
  assert.equal(precisionEvents.length, 0, 's24a: no precision event during UI');
  assert.equal(TelerobotBindings.isPrecisionActive(), false, 's24a: global state unchanged during UI');
  // Exit UI while still held => still no toggle (no queued edge).
  manager.endUiButtonInteraction(uiPrecisionButton);
  tickBoth();
  tickBoth();
  assert.equal(stored('right').precision, false, 's24a: exit-while-held fires no queued edge');
  assert.equal(hapticCalls.length, 0, 's24a: still no haptic after exit-while-held');
  assert.equal(precisionEvents.length, 0, 's24a: still no event after exit-while-held');
  // Release + repress => exactly one toggle.
  triggerOn(right, 0);
  tickBoth();
  triggerOn(right, 0.9);
  tickBoth();
  assert.equal(stored('right').precision, true, 's24a: release+repress toggles ON exactly once');
  assert.equal(hapticCalls.length, 1, 's24a: exactly one cue after re-press');
  assert.equal(precisionEvents.length, 1, 's24a: exactly one event after re-press');
  triggerOn(right, 0);
  tickBoth();
  triggerOn(right, 0.9);
  tickBoth();
  assert.equal(stored('right').precision, false, 's24a: cleanup toggles OFF');
  triggerOn(right, 0);
  tickBoth();
  releaseAll();
  console.log('ok 24a - Alternative trigger precision inhibited during UI clicks, re-arms on release');
  // 24b: Standard + mapping editor open + A press => no toggle/haptic/event;
  // close while held => no toggle; release+repress => one toggle. Control
  // case first: unsuspended A toggles exactly once.
  sendSettingsState({ ...ARC_BASE, control_scheme: 'Standard' });
  tickBoth();
  TelerobotBindings._resetPrecisionForTests();
  releaseAll();
  tickBoth();
  resetPrecisionCaps();
  setPose(right, P0R, yQuat(0));
  aDown(right);
  tickBoth();
  assert.equal(stored('right').precision, true, 's24b: unsuspended A toggles precision ON');
  assert.equal(hapticCalls.length, 1, 's24b: exactly one haptic cue on the control edge');
  assert.equal(precisionEvents.length, 1, 's24b: exactly one precision event on the control edge');
  aUp(right);
  tickBoth();
  aDown(right);
  tickBoth();
  assert.equal(stored('right').precision, false, 's24b: control cleanup toggles OFF');
  aUp(right);
  tickBoth();
  resetPrecisionCaps();
  assert.equal(stored('right').precision, false, 's24b: precondition precision OFF');
  manager.setMappingEditorActive(true);
  aDown(right);
  tickBoth();
  tickBoth();
  assert.equal(stored('right').precision, false, 's24b: A press with editor open toggles nothing');
  assert.equal(hapticCalls.length, 0, 's24b: no haptic cue with editor open');
  assert.equal(precisionEvents.length, 0, 's24b: no precision event with editor open');
  assert.equal(TelerobotBindings.isPrecisionActive(), false, 's24b: global state unchanged with editor open');
  manager.setMappingEditorActive(false);
  tickBoth();
  tickBoth();
  assert.equal(stored('right').precision, false, 's24b: close-while-held fires no queued edge');
  assert.equal(hapticCalls.length, 0, 's24b: still no haptic after close-while-held');
  assert.equal(precisionEvents.length, 0, 's24b: still no event after close-while-held');
  aUp(right);
  tickBoth();
  aDown(right);
  tickBoth();
  assert.equal(stored('right').precision, true, 's24b: release+repress toggles ON exactly once');
  assert.equal(hapticCalls.length, 1, 's24b: exactly one cue after re-press');
  assert.equal(precisionEvents.length, 1, 's24b: exactly one event after re-press');
  aUp(right);
  tickBoth();
  releaseAll();
  manager.setMappingEditorActive(false); // safe no-op (already closed)
  console.log('ok 24b - Standard A/X precision inhibited while the mapping editor is open');

  console.log('ok 24b - Standard A/X precision inhibited while the mapping editor is open');

  // ================= Scenario 25: E1.5 UI-consumed trigger press =================
  // Production order (the E1.5 race): the ray hovers a UI button BEFORE the
  // press, and the triggerchanged sample runs BEFORE vr-button's later
  // listener marks the interaction active. The predicate classifies the
  // press from the live ray, so nothing toggles — and nothing fires when
  // the interaction activates a tick later either.
  sendSettingsState({
    ...ARC_BASE, control_scheme: 'Alternative', gripper_trigger_mode: 'Press Trigger to Open',
  });
  tickBoth();
  TelerobotBindings._resetPrecisionForTests();
  releaseAll();
  tickBoth();
  resetPrecisionCaps();
  setPose(right, P0R, yQuat(0));
  right.el.components.raycaster.intersectedEls = [uiButtonTarget(right)];
  assert.equal(stored('right').precision, false, 's25: precondition precision OFF');
  // 25a: hover + fresh press => consumed => no toggle/haptic/event/state change.
  triggerOn(right, 0.9);
  tickBoth();
  assert.equal(stored('right').precision, false, 's25a: UI-consumed press toggles nothing');
  assert.equal(hapticCalls.length, 0, 's25a: no haptic cue');
  assert.equal(precisionEvents.length, 0, 's25a: no precision event');
  assert.equal(TelerobotBindings.isPrecisionActive(), false, 's25a: global unchanged');
  // The later UI listener now marks the interaction active: still nothing.
  manager.beginUiButtonInteraction(right.el.components.raycaster.intersectedEls[0]);
  tickBoth();
  tickBoth();
  assert.equal(stored('right').precision, false, 's25a: late interaction activation fires no delayed toggle');
  assert.equal(hapticCalls.length, 0, 's25a: still no haptic');
  assert.equal(precisionEvents.length, 0, 's25a: still no event');
  // 25b: held through interaction end => still nothing (per-input rearm gate).
  manager.endUiButtonInteraction(right.el.components.raycaster.intersectedEls[0]);
  tickBoth();
  tickBoth();
  assert.equal(stored('right').precision, false, 's25b: held-through-end toggles nothing');
  assert.equal(hapticCalls.length, 0, 's25b: still no haptic');
  assert.equal(precisionEvents.length, 0, 's25b: still no event');
  // 25c: release to neutral, clear hover, fresh pull => exactly one toggle + cue.
  triggerOn(right, 0);
  tickBoth();
  right.el.components.raycaster.intersectedEls = [];
  triggerOn(right, 0.9);
  tickBoth();
  assert.equal(stored('right').precision, true, 's25c: fresh no-hover pull toggles ON exactly once');
  assert.equal(hapticCalls.length, 1, 's25c: exactly one cue');
  assert.equal(precisionEvents.length, 1, 's25c: exactly one event');
  triggerOn(right, 0);
  tickBoth();
  triggerOn(right, 0.9);
  tickBoth();
  assert.equal(stored('right').precision, false, 's25c: cleanup toggles OFF');
  triggerOn(right, 0);
  tickBoth();
  releaseAll();
  console.log('ok 25a-c - UI-consumed Alternative press never toggles; fresh pull toggles once');
  // 25d: panel grab press => same suppression (draggable + triggerdown).
  TelerobotBindings._resetPrecisionForTests();
  releaseAll();
  tickBoth();
  resetPrecisionCaps();
  const grabTarget = grabPanelTarget();
  right.el.components.raycaster.intersectedEls = [grabTarget];
  triggerOn(right, 0.9);
  tickBoth();
  assert.equal(stored('right').precision, false, 's25d: grab press toggles nothing');
  assert.equal(hapticCalls.length, 0, 's25d: no haptic cue');
  assert.equal(precisionEvents.length, 0, 's25d: no precision event');
  manager.beginUiGrabInteraction(grabTarget);
  tickBoth();
  assert.equal(stored('right').precision, false, 's25d: late grab activation fires nothing');
  manager.endUiGrabInteraction(grabTarget);
  triggerOn(right, 0);
  tickBoth();
  right.el.components.raycaster.intersectedEls = [];
  triggerOn(right, 0.9);
  tickBoth();
  assert.equal(stored('right').precision, true, 's25d: fresh pull after grab toggles ON');
  triggerOn(right, 0);
  tickBoth();
  releaseAll();
  console.log('ok 25d - panel grab press suppresses like a button press');
  // 25e: locked panel (grabbable startButtons none) does NOT consume: a
  // fresh press toggles (no over-inhibition).
  TelerobotBindings._resetPrecisionForTests();
  releaseAll();
  tickBoth();
  resetPrecisionCaps();
  right.el.components.raycaster.intersectedEls = [grabPanelTarget('startButtons: none; endButtons: none')];
  triggerOn(right, 0.9);
  tickBoth();
  assert.equal(stored('right').precision, true, 's25e: locked-panel press still toggles');
  assert.equal(hapticCalls.length, 1, 's25e: cue fires on the real edge');
  triggerOn(right, 0);
  tickBoth();
  right.el.components.raycaster.intersectedEls = [];
  releaseAll();
  console.log('ok 25e - locked panel does not consume the press');
  // 25f: Standard A/X isolation — trigger held consumed on a hovered button
  // while A toggles normally (per-input, not global).
  sendSettingsState({ ...ARC_BASE, control_scheme: 'Standard' });
  tickBoth();
  TelerobotBindings._resetPrecisionForTests();
  releaseAll();
  tickBoth();
  resetPrecisionCaps();
  right.el.components.raycaster.intersectedEls = [uiButtonTarget(right)];
  triggerOn(right, 0.9);
  tickBoth();
  assert.equal(stored('right').precision, false, 's25f: consumed trigger alone toggles nothing');
  aDown(right);
  tickBoth();
  assert.equal(stored('right').precision, true, 's25f: A toggles while the trigger is consumed');
  assert.equal(hapticCalls.length, 1, 's25f: exactly one cue for the A edge');
  assert.equal(precisionEvents.length, 1, 's25f: exactly one event for the A edge');
  aUp(right);
  triggerOn(right, 0);
  tickBoth();
  right.el.components.raycaster.intersectedEls = [];
  releaseAll();
  console.log('ok 25f - Standard A/X unaffected by a consumed trigger press');
  // 25g: Custom trigger->precision binding gets the same suppression.
  sendSettingsState({
    ...ARC_BASE,
    control_scheme: 'Custom',
    control_bindings: {
      grip: 'engage', trigger: 'precision_toggle', face_primary: 'none',
      face_secondary: 'none', thumbstick_y: 'none', thumbstick_x: 'none',
    },
  });
  tickBoth();
  TelerobotBindings._resetPrecisionForTests();
  releaseAll();
  tickBoth();
  resetPrecisionCaps();
  right.el.components.raycaster.intersectedEls = [uiButtonTarget(right)];
  triggerOn(right, 0.9);
  tickBoth();
  assert.equal(stored('right').precision, false, 's25g: Custom consumed press toggles nothing');
  assert.equal(hapticCalls.length, 0, 's25g: no haptic cue');
  assert.equal(precisionEvents.length, 0, 's25g: no precision event');
  triggerOn(right, 0);
  tickBoth();
  right.el.components.raycaster.intersectedEls = [];
  triggerOn(right, 0.9);
  tickBoth();
  assert.equal(stored('right').precision, true, 's25g: fresh Custom pull toggles ON');
  triggerOn(right, 0);
  tickBoth();
  right.el.components.raycaster.intersectedEls = [];
  releaseAll();
  console.log('ok 25g - Custom trigger-bound precision suppresses identically');
  // 25h: hover-registry fallback (no raycaster data, e.g. older harnesses).
  TelerobotBindings._resetPrecisionForTests();
  releaseAll();
  tickBoth();
  resetPrecisionCaps();
  sendSettingsState({
    ...ARC_BASE, control_scheme: 'Alternative', gripper_trigger_mode: 'Press Trigger to Open',
  });
  tickBoth();
  const savedRaycaster = right.el.components.raycaster;
  delete right.el.components.raycaster;
  const fallbackTarget = uiButtonTarget(right);
  right.el.sceneEl.querySelectorAll = () => [fallbackTarget];
  try {
    triggerOn(right, 0.9);
    tickBoth();
    assert.equal(stored('right').precision, false, 's25h: hover-registry press toggles nothing');
    assert.equal(hapticCalls.length, 0, 's25h: no haptic cue');
    assert.equal(precisionEvents.length, 0, 's25h: no precision event');
  } finally {
    right.el.components.raycaster = savedRaycaster;
    delete right.el.sceneEl.querySelectorAll;
  }
  triggerOn(right, 0);
  tickBoth();
  right.el.components.raycaster.intersectedEls = [];
  releaseAll();
  console.log('ok 25h - hover-registry fallback suppresses without raycaster data');

  console.log('B7 controller-axes mapping: all 25 scenarios passed '
    + '(Alternative, clutch-custom, mapping-change x2, continuity, editor-precedence, '
    + 'fallback warn-once, UI precedence, unknown-scheme, no-base-behavior, ui-click-clutch, '
    + 'disconnect-clears-ui-latch, stale-input-reset, object3d-loss-release, panel-drag-suppression, '
    + 'nonstandard-ui-suppression, grip-release-debounce, tick-sample-engage-race, '
    + 'grip-never-suppressed, poll-lease-ghosts-vs-held, config-change-clears-stranded, '
    + 'config-change-keeps-genuine-pin, sibling-lease, mapping-editor-suspension, '
    + 'precision-inhibit-ui-editor, ui-consumed-trigger)');
}

main().then(
  () => { console.warn = origWarn; },
  (error) => { console.warn = origWarn; console.error(error); console.error('B7 controller-axes mapping: FAILED'); process.exit(1); },
);
