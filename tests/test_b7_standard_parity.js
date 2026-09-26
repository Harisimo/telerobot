/* B7 Phase 0: pre-refactor golden fixture of the CURRENT B6.3 browser Standard
 * teleop path (test-only; no source file is modified by this harness).
 *
 * Loads the REAL src/telerobot/web_ui/js/components/controller-axes.js and the
 * REAL src/telerobot/web_ui/js/websocket-manager.js in a Node vm with THREE /
 * A-Frame stubs (same vm-harness pattern as the other B7 browser suites),
 * drives deterministic Standard-path scenarios (B7 requirement 18: grip
 * engage/disengage, translation, rotation, trigger sweep, thumbstick roll,
 * reset, continuity/rearm, UI interaction, mapping-editor suspension), and
 * captures the exact logical controller output for BOTH hands.
 *
 * Capture format: JSON array of records
 *   {scenario, step, note, sequence, controllerData: {left, right},
 *    updates: [...], sends: [...], triggerCalls: [...]}
 * where `controllerData` is the manager's stored per-hand object, `updates`
 * are the updateControllerData call args since the previous record, `sends`
 * are the socket-send payloads since the previous record, `triggerCalls` are
 * the triggerAction invocations since the previous record, and `sequence` is
 * manager.controllerSequence at capture time. Floats are rounded to 6 decimals
 * (with -0 normalized to 0) to keep the text deterministic.
 *
 * Modes:
 *   node tests/test_b7_standard_parity.js --write-golden
 *     Requires env B7_WRITE_GOLDEN_CONFIRM=YES. Writes
 *     tests/fixtures/b7_standard_golden.json and prints scenario/step counts.
 *     The fixture is frozen after Phase 0: never regenerate after source edits.
 *   node tests/test_b7_standard_parity.js
 *     Loads the golden fixture, replays the same deterministic scenarios, and
 *     asserts deep equality of every record. Prints the first differing record
 *     path and values, then exits 1 on mismatch.
 *
 * Determinism: no real timers (controllable setTimeout map + stubbed
 * performance.now advanced by a fixed 16 ms per tick iteration), no real
 * network (FakeSocket), no hardware.
 */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { execSync } = require('node:child_process');

const FIXTURE_PATH = path.join('tests', 'fixtures', 'b7_standard_golden.json');
const WRITE_MODE = process.argv.includes('--write-golden');

// ---- Accurate minimal THREE stubs (shared vm-harness convention) ----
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
    const ty = 2 * (qz * x - qx * z);
    const tz = 2 * (qx * y - qy * x);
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

// ---- Fake transport: every socket-send payload is logged to `bus` ----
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

// ---- Fake window/document (same pattern as tests/test_b5_action_pulse_clearing.js) ----
const windowListeners = new Map();
const dispatchedEvents = [];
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
    dispatchedEvents.push(event && event.type);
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

vm.runInContext(fs.readFileSync('src/telerobot/web_ui/js/websocket-manager.js', 'utf8'), context,
  { filename: 'websocket-manager.js' });
// B7 Phase A: load the real bindings module (same order as index.html) so the
// component under test uses the production Standard resolver path.
vm.runInContext(fs.readFileSync('src/telerobot/web_ui/js/bindings.js', 'utf8'), context,
  { filename: 'bindings.js' });
vm.runInContext(fs.readFileSync('src/telerobot/web_ui/js/components/controller-axes.js', 'utf8'), context,
  { filename: 'controller-axes.js' });

const manager = window.webSocketManager;
assert.ok(manager && typeof manager.updateControllerData === 'function',
  'real manager singleton is installed');
const definition = componentDefinitions['controller-axes'];
assert.ok(definition, 'controller-axes registers');

// ---- Capture wrappers: updateControllerData args + triggerAction invocations ----
const updateLog = [];
const nativeUpdate = manager.updateControllerData.bind(manager);
manager.updateControllerData = (hand, pos, rot, joystickX, enabled, extra) => {
  updateLog.push({
    hand,
    pos: pos.slice(),
    rot: rot.slice(),
    joystickX,
    enabled,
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
  triggerCalls.push({ action, durationMs, atStep: nowMs });
  const promise = nativeTrigger(action, durationMs);
  promise.catch(() => {});
  return promise;
};

// ---- Deterministic rounding (-0 -> 0; 6 decimals; integers preserved) ----
function roundDeep(value) {
  if (typeof value === 'number') {
    if (value === 0) return 0;
    if (!Number.isFinite(value)) return value;
    if (Number.isInteger(value)) return value;
    return Math.round(value * 1e6) / 1e6;
  }
  if (Array.isArray(value)) return value.map(roundDeep);
  if (value !== null && typeof value === 'object') {
    const out = {};
    for (const key of Object.keys(value)) out[key] = roundDeep(value[key]);
    return out;
  }
  return value;
}

const records = [];
let updateCursor = 0;
let busCursor = 0;
let triggerCursor = 0;
function snap(scenario, step, note) {
  const rec = {
    scenario,
    step,
    note,
    sequence: manager.controllerSequence,
    controllerData: {
      left: roundDeep(manager.controllerData.left
        ? JSON.parse(JSON.stringify(manager.controllerData.left)) : null),
      right: roundDeep(manager.controllerData.right
        ? JSON.parse(JSON.stringify(manager.controllerData.right)) : null),
    },
    updates: roundDeep(updateLog.slice(updateCursor)
      .map((u) => JSON.parse(JSON.stringify(u)))),
    sends: roundDeep(bus.slice(busCursor)
      .map((s) => JSON.parse(JSON.stringify(s)))),
    triggerCalls: triggerCalls.slice(triggerCursor)
      .map((c) => ({ action: c.action, durationMs: c.durationMs })),
  };
  updateCursor = updateLog.length;
  busCursor = bus.length;
  triggerCursor = triggerCalls.length;
  records.push(rec);
  return rec;
}
function resetCursors() {
  updateCursor = updateLog.length;
  busCursor = bus.length;
  triggerCursor = triggerCalls.length;
}

// ---- Component instances (bypass init like the other B7 vm harnesses; the REAL
// handleThumbstickReset is kept so the reset path is production code, while
// pollGamepadInputs stays a noop so trigger/thumbstick are driven through the
// real onTriggerChanged / onThumbstickMoved event handlers, exactly as a real
// frame would deliver them) ----
function makeInstance(hand) {
  const el = {
    id: hand === 'right' ? 'right-hand' : 'left-hand',
    object3D: {
      visible: true,
      position: new V(),
      quaternion: new Q(),
      rotation: new E(),
      getWorldPosition: (t) => t.copy(el.object3D.position),
      getWorldQuaternion: (t) => t.copy(el.object3D.quaternion),
    },
    components: {},
    getAttribute: () => undefined,
  };
  const label = { setAttribute: () => {} };
  return Object.assign(Object.create(definition), {
    el,
    hand,
    data: { showPosition: true, showRotation: false },
    isGrabbing: false,
    grabStartPosition: new V(),
    grabStartRotation: new E(),
    grabStartQuaternion: new Q(),
    grabYawAngle: 0,
    grabYawQuaternion: new Q(),
    controllerTracked: true,
    joystickX: 0,
    triggerValue: 0,
    buttonA: false,
    buttonB: false,
    primaryButtonWasPressed: false,
    buttonsRaw: [],
    thumbstickButtonPressed: false,
    thumbstickResetHoldStart: null,
    lastThumbstickResetTime: 0,
    thumbstickResetHoldMs: 1000,
    thumbstickResetCooldownMs: 8000,
    axesContainer: null,
    xAxis: { label }, yAxis: { label }, zAxis: { label },
    pollGamepadInputs: () => {},
  });
}

function setPose(inst, p, q) {
  inst.el.object3D.position.copy(new V(p[0], p[1], p[2]));
  inst.el.object3D.quaternion.copy(new Q(q.x, q.y, q.z, q.w));
}
const quatOf = (q) => ({ x: q.x, y: q.y, z: q.z, w: q.w });

let right;
let left;
function tickBoth() {
  nowMs += 16;
  definition.tick.call(right);
  definition.tick.call(left);
}
function triggerOn(inst, value) {
  definition.onTriggerChanged.call(inst, { detail: { value } });
}
function stickOn(inst, x) {
  definition.onThumbstickMoved.call(inst, { detail: { x } });
}

function baselineCommit() {
  try {
    return execSync('git rev-parse HEAD', { encoding: 'utf8' }).trim();
  } catch (_) {
    return 'unknown';
  }
}

async function runAll() {
  // ---- Setup: connect (Standard path: arc Off, no mapping editor) ----
  manager.runtimeSettings = { natural_wrist_arc: 'Off' };
  const connected = manager.connect();
  lastSocket().onopen();
  assert.equal(await connected, true, 'setup connect succeeds');
  right = makeInstance('right');
  left = makeInstance('left');
  resetCursors();

  const P0R = [0.30, 1.20, -0.40];
  const P0L = [0.28, 1.18, -0.38];

  // ---- Scenario 1: baseline idle ticks (both hands, no grip) ----
  for (let i = 0; i < 3; i += 1) {
    tickBoth();
    snap('baseline_idle', i, 'no grip; both hands idle');
  }

  // ---- Scenario 2: right grip down -> translation + rotation -> grip up -> idle ----
  setPose(right, P0R, yQuat(0));
  definition.onGripDown.call(right);
  tickBoth();
  snap('grip_translate_rotate', 0, 'right grip down at P0');
  const moves = [
    { dp: [0.010, 0.000, 0.000], yaw: 10 },
    { dp: [0.010, 0.005, -0.008], yaw: 20 },
    { dp: [-0.015, 0.005, 0.012], yaw: -15 },
    { dp: [0.020, -0.010, 0.006], yaw: 30 },
  ];
  moves.forEach((m, i) => {
    setPose(right, [P0R[0] + m.dp[0], P0R[1] + m.dp[1], P0R[2] + m.dp[2]], yQuat(m.yaw));
    tickBoth();
    snap('grip_translate_rotate', i + 1, `right move ${i + 1}: translate+rotate`);
  });
  definition.onGripUp.call(right);
  tickBoth();
  snap('grip_translate_rotate', 5, 'right grip up');
  tickBoth();
  snap('grip_translate_rotate', 6, 'right idle after release');
  tickBoth();
  snap('grip_translate_rotate', 7, 'right idle after release (2)');

  // ---- Scenario 3: re-grip after release (fresh latch) -> small movement ----
  setPose(right, P0R, yQuat(0));
  definition.onGripDown.call(right);
  tickBoth();
  snap('regrip_fresh_latch', 0, 'right re-grip at P0');
  setPose(right, [P0R[0] + 0.005, P0R[1] - 0.003, P0R[2] + 0.002], yQuat(5));
  tickBoth();
  snap('regrip_fresh_latch', 1, 'right small move on fresh latch');
  definition.onGripUp.call(right);
  tickBoth();
  snap('regrip_fresh_latch', 2, 'right release after re-grip');

  // ---- Scenario 4: trigger sweep while engaged (right), via onTriggerChanged ----
  setPose(right, P0R, yQuat(0));
  definition.onGripDown.call(right);
  const sweep = [0.0, 0.25, 0.5, 0.75, 1.0, 0.5, 0.0];
  sweep.forEach((value, i) => {
    triggerOn(right, value);
    tickBoth();
    const rec = snap('trigger_sweep', i, `right engaged trigger=${value}`);
    assert.equal(rec.controllerData.right.trigger, value,
      `engaged trigger sweep step ${i} transmits raw trigger ${value}`);
  });
  definition.onGripUp.call(right);
  tickBoth();
  snap('trigger_sweep', sweep.length, 'right release after sweep');

  // ---- Scenario 5: thumbstick roll, engaged then disengaged (right) ----
  setPose(right, P0R, yQuat(0));
  definition.onGripDown.call(right);
  const roll = [-1, -0.5, 0, 0.3, 0.5, 1, 0];
  roll.forEach((x, i) => {
    stickOn(right, x);
    tickBoth();
    const rec = snap('thumbstick_roll_engaged', i, `right engaged joystickX=${x}`);
    assert.equal(rec.controllerData.right.joystickX, x,
      `engaged roll step ${i} transmits joystickX ${x}`);
  });
  definition.onGripUp.call(right);
  stickOn(right, 0);
  tickBoth();
  snap('thumbstick_roll_engaged', roll.length, 'right release after engaged roll');
  roll.forEach((x, i) => {
    stickOn(right, x);
    tickBoth();
    const rec = snap('thumbstick_roll_disengaged', i, `right disengaged joystickX=${x}`);
    assert.equal(rec.controllerData.right.joystickX, x,
      `disengaged roll step ${i} stores joystickX ${x}`);
  });
  stickOn(right, 0);
  tickBoth();
  snap('thumbstick_roll_disengaged', roll.length, 'right neutral stick after disengaged roll');

  // ---- Scenario 6: thumbstick-click reset hold (right, >1000 ms of ticks) ----
  assert.equal(right.isGrabbing, false, 'reset scenario starts disengaged');
  const resetCallsBefore = triggerCalls.length;
  right.thumbstickButtonPressed = true;
  tickBoth();
  snap('thumbstick_reset_hold', 0, 'right stick press: hold timer arms, no action yet');
  assert.equal(triggerCalls.length, resetCallsBefore, 'no reset action on the arming tick');
  for (let k = 1; k <= 7; k += 1) {
    for (let t = 0; t < 10; t += 1) tickBoth();
    snap('thumbstick_reset_hold', k, `right stick held ${(k * 10 + 1) * 16}ms`);
  }
  const resetCalls = triggerCalls.slice(resetCallsBefore);
  assert.equal(resetCalls.length, 1, 'exactly one reset action fires during the hold');
  assert.deepEqual(
    resetCalls.map((c) => ({ action: c.action, durationMs: c.durationMs })),
    [{ action: 'reset', durationMs: 500 }],
    'thumbstick reset calls triggerAction(reset, 500)');
  for (let t = 0; t < 2; t += 1) tickBoth();
  const held = snap('thumbstick_reset_hold', 8, 'right hold: live reset pulse in frames');
  assert.ok(held.sends.some((m) => m && m.action === 'reset'),
    'frames during the hold carry action=reset');
  right.thumbstickButtonPressed = false;
  tickBoth();
  snap('thumbstick_reset_hold', 9, 'right stick released; hold timer cleared');
  fireTimers();
  tickBoth();
  const cooled = snap('thumbstick_reset_hold', 10, 'pulse timer fired; action back to none');
  assert.ok(cooled.sends.some((m) => m && m.action === 'none'),
    'post-expiry frames carry action=none');
  tickBoth();
  snap('thumbstick_reset_hold', 11, 'right cooldown tick');

  // ---- Scenario 7: UI interaction neutralization (right trigger forced 0.5) ----
  triggerOn(right, 0.2);
  tickBoth();
  snap('ui_interaction_neutral', 0, 'right raw trigger 0.2 before UI interaction');
  const uiButton = { id: 'ui-test-button' };
  manager.beginUiButtonInteraction(uiButton);
  triggerOn(right, 0.95);
  tickBoth();
  const during = snap('ui_interaction_neutral', 1, 'UI held: high raw trigger must store 0.5');
  assert.equal(during.controllerData.right.trigger, 0.5,
    'UI interaction forces stored trigger to 0.5');
  manager.endUiButtonInteraction(uiButton);
  tickBoth();
  const after = snap('ui_interaction_neutral', 2, 'UI released: trigger returns to raw');
  assert.equal(after.controllerData.right.trigger, 0.95,
    'after UI release the raw trigger value is transmitted again');

  // ---- Scenario 8: mapping-editor suspension (packets exactly as the manager emits) ----
  // Successor of the removed calibration-suspension path: the Custom
  // Controller Mapping sub-page suspends teleoperation page-locally via
  // setMappingEditorActive (neutralize + controller-axes force-release
  // gate), so neutral frames still flow while suspended and a fresh
  // engage is required after exit. No backend protocol message exists.
  assert.equal(manager.mappingEditorActive, false, 'mapping editor starts inactive');
  assert.equal(manager.setMappingEditorActive(true), true, 'opening the editor reports a change');
  const editorOn = snap('mapping_editor_suspension', 0, 'editor open: stored state neutralized, no notice packet');
  assert.deepEqual(editorOn.sends, [], 'opening the editor emits no protocol message');
  assert.deepEqual(editorOn.controllerData.right.pos, [0, 0, 0],
    'stored pose is neutral while the editor is open');
  assert.equal(editorOn.controllerData.right.trigger, 0.5,
    'stored trigger is neutral while the editor is open');
  assert.equal(editorOn.controllerData.right.enabled, false,
    'stored enabled is false while the editor is open');
  triggerOn(right, 0.9);
  setPose(right, [P0R[0] + 0.02, P0R[1], P0R[2]], yQuat(10));
  definition.onGripDown.call(right);
  tickBoth();
  tickBoth();
  const suspended = snap('mapping_editor_suspension', 1, 'ticks while suspended: neutral frames still flow');
  assert.ok(suspended.sends.length > 0, 'neutral controller frames are emitted while suspended');
  for (const m of suspended.sends) {
    assert.deepEqual(m.right.pos, [0, 0, 0], 'suspended frame carries a neutral pose');
    assert.equal(m.right.enabled, false, 'suspended frame carries enabled=false');
    assert.equal(m.right.trigger, 0.5, 'suspended frame carries a neutral trigger');
  }
  assert.deepEqual(suspended.controllerData.right.pos, [0, 0, 0],
    'stored pose is neutral while suspended');
  assert.equal(suspended.controllerData.right.trigger, 0.5,
    'stored trigger is neutral while suspended');
  assert.equal(suspended.controllerData.right.enabled, false,
    'stored enabled is false while suspended');
  assert.equal(right.isGrabbing, false, 'grip held into the editor never latches');
  assert.equal(manager.setMappingEditorActive(false), true, 'closing the editor reports a change');
  const editorOff = snap('mapping_editor_suspension', 2, 'editor closed: no notice packet, still neutral');
  assert.deepEqual(editorOff.sends, [], 'closing the editor emits no protocol message');
  assert.equal(manager.mappingEditorActive, false, 'mapping editor reads inactive after close');
  assert.equal(editorOff.controllerData.right.enabled, false,
    'close alone does not re-engage');
  tickBoth();
  assert.equal(right.isGrabbing, false, 'held grip stays disengaged after exit until a fresh press');
  assert.equal(manager.controllerData.right.enabled, false,
    'held frame after exit stays disabled');
  definition.onGripUp.call(right);
  definition.onGripDown.call(right);
  setPose(right, [P0R[0] + 0.005, P0R[1], P0R[2]], yQuat(5));
  tickBoth();
  tickBoth();
  const resumed = snap('mapping_editor_suspension', 3, 'fresh engage after exit resumes live packets');
  assert.equal(resumed.controllerData.right.enabled, true,
    'fresh press after exit re-engages');
  assert.equal(resumed.controllerData.right.trigger, 0.9,
    'raw trigger flows again after a fresh engage');
  assert.equal(resumed.sends.at(-1).right.enabled, true,
    'live frame after a fresh engage carries enabled=true');
  // Leave the physical state exactly as the retired path did (grip
  // released, raw trigger held, pose at the pre-suspension offset) so the
  // later scenarios resume from the same hand state. No tick here, so no
  // frame is emitted outside a record.
  definition.onGripUp.call(right);
  setPose(right, [P0R[0] + 0.02, P0R[1], P0R[2]], yQuat(10));

  // ---- Scenario 9: continuity/rearm (close, owner loss, reconnect) ----
  manager.triggerAction('reset', 500);
  tickBoth();
  snap('continuity_rearm', 0, 'live reset pulse before continuity loss');
  const seqBeforeLoss = manager.controllerSequence;
  lastSocket().onmessage({ data: JSON.stringify({ type: 'controller_state', owner: false }) });
  const lost = snap('continuity_rearm', 1, 'owner:false clears pulse, keeps socket open');
  assert.equal(manager.currentAction, 'none', 'ownership loss clears the live pulse');
  assert.equal(manager.actionLocked, false, 'ownership loss releases the action lock');
  assert.equal(manager.isConnected, false, 'ownership loss disconnects the UI');
  assert.equal(manager.controllerSequence, seqBeforeLoss, 'no frame sent by the loss itself');
  assert.deepEqual(lost.sends, [], 'ownership loss emits no packet by itself');
  lastSocket().onmessage({ data: JSON.stringify({ type: 'controller_state', owner: true }) });
  assert.equal(manager.isConnected, true, 'owner:true reconnects on the open socket');
  tickBoth();
  const regained = snap('continuity_rearm', 2, 'frames resume action-free after regain');
  assert.equal(regained.sends.at(-1).action, 'none', 'post-regain frame carries no stale pulse');
  const seqBeforeRearm = manager.controllerSequence;
  lastSocket().onmessage({ data: JSON.stringify({ type: 'controller_rearm_required' }) });
  const rearmed = snap('continuity_rearm', 3, 'rearm notice: neutral handshake, sequence preserved');
  const rearmFrame = rearmed.sends.find((m) => m && typeof m.sequence === 'number');
  assert.ok(rearmFrame, 'rearm notice emits a neutral handshake frame');
  assert.equal(rearmFrame.sequence, seqBeforeRearm, 'rearm handshake keeps the sequence namespace');
  assert.equal(rearmFrame.action, 'none', 'rearm handshake is action-free');
  assert.deepEqual([rearmFrame.left.pos, rearmFrame.right.pos], [[0, 0, 0], [0, 0, 0]],
    'rearm handshake carries neutral poses');
  lastSocket().onclose({ code: 1006 });
  assert.equal(manager.isConnected, false, 'abnormal close disconnects');
  snap('continuity_rearm', 4, 'unexpected close (code 1006)');
  const reconnected = manager.connect();
  const fresh = lastSocket();
  fresh.onopen();
  assert.equal(await reconnected, true, 'reconnect succeeds');
  const rehand = snap('continuity_rearm', 5, 'reconnect: neutral handshake at sequence zero');
  const hsFrame = rehand.sends.find((m) => m && typeof m.sequence === 'number');
  assert.ok(hsFrame, 'reconnect emits a neutral handshake frame');
  assert.equal(hsFrame.sequence, 0, 'reconnect handshake resets the sequence to zero');
  assert.equal(hsFrame.action, 'none', 'reconnect handshake is action-free');
  assert.equal(manager.controllerSequence, 1, 'sequence advances to 1 after the handshake frame');
  tickBoth();
  snap('continuity_rearm', 6, 'live frame after reconnect');

  // ---- Scenario 10: left-hand mirror of grip / trigger / thumbstick ----
  setPose(left, P0L, yQuat(0));
  definition.onGripDown.call(left);
  tickBoth();
  snap('left_grip_translate_rotate', 0, 'left grip down at P0');
  const leftMoves = [
    { dp: [0.012, -0.004, 0.006], yaw: -12 },
    { dp: [-0.008, 0.010, -0.005], yaw: 18 },
    { dp: [0.006, 0.006, 0.010], yaw: 25 },
  ];
  leftMoves.forEach((m, i) => {
    setPose(left, [P0L[0] + m.dp[0], P0L[1] + m.dp[1], P0L[2] + m.dp[2]], yQuat(m.yaw));
    tickBoth();
    snap('left_grip_translate_rotate', i + 1, `left move ${i + 1}: translate+rotate`);
  });
  definition.onGripUp.call(left);
  tickBoth();
  snap('left_grip_translate_rotate', leftMoves.length + 1, 'left grip up');
  setPose(left, P0L, yQuat(0));
  definition.onGripDown.call(left);
  sweep.forEach((value, i) => {
    triggerOn(left, value);
    tickBoth();
    const rec = snap('left_trigger_sweep', i, `left engaged trigger=${value}`);
    assert.equal(rec.controllerData.left.trigger, value,
      `left engaged trigger sweep step ${i} transmits raw trigger ${value}`);
  });
  definition.onGripUp.call(left);
  tickBoth();
  snap('left_trigger_sweep', sweep.length, 'left release after sweep');
  setPose(left, P0L, yQuat(0));
  definition.onGripDown.call(left);
  roll.forEach((x, i) => {
    stickOn(left, x);
    tickBoth();
    const rec = snap('left_thumbstick_roll', i, `left engaged joystickX=${x}`);
    assert.equal(rec.controllerData.left.joystickX, x,
      `left engaged roll step ${i} transmits joystickX ${x}`);
  });
  definition.onGripUp.call(left);
  stickOn(left, 0);
  tickBoth();
  snap('left_thumbstick_roll', roll.length, 'left release after roll');

  return records;
}

function firstDiff(a, b, trail) {
  if (Object.is(a, b)) return null;
  if (typeof a !== typeof b) return { path: trail, expected: b, actual: a };
  if (a !== null && b !== null && typeof a === 'object') {
    if (Array.isArray(a) !== Array.isArray(b)) return { path: trail, expected: b, actual: a };
    if (Array.isArray(a)) {
      if (a.length !== b.length) {
        return { path: `${trail}.length`, expected: b.length, actual: a.length };
      }
      for (let i = 0; i < a.length; i += 1) {
        const hit = firstDiff(a[i], b[i], `${trail}[${i}]`);
        if (hit) return hit;
      }
      return null;
    }
    const keys = new Set([...Object.keys(a), ...Object.keys(b)]);
    for (const key of keys) {
      if (!(key in a)) return { path: `${trail}.${key}`, expected: b[key], actual: '<missing>' };
      if (!(key in b)) return { path: `${trail}.${key}`, expected: '<missing>', actual: a[key] };
      const hit = firstDiff(a[key], b[key], `${trail}.${key}`);
      if (hit) return hit;
    }
    return null;
  }
  return { path: trail, expected: b, actual: a };
}

function scenarioCounts(recs) {
  const counts = {};
  for (const rec of recs) counts[rec.scenario] = (counts[rec.scenario] || 0) + 1;
  return counts;
}

async function main() {
  if (WRITE_MODE) {
    if (process.env.B7_WRITE_GOLDEN_CONFIRM !== 'YES') {
      console.error('Refusing to write the golden fixture without B7_WRITE_GOLDEN_CONFIRM=YES.');
      process.exit(1);
    }
    const recs = await runAll();
    const header = {
      baseline_commit: baselineCommit(),
      captured_from: 'B6.3 pre-B7',
      scenarios: [...new Set(recs.map((r) => r.scenario))],
    };
    fs.mkdirSync(path.dirname(FIXTURE_PATH), { recursive: true });
    fs.writeFileSync(FIXTURE_PATH, `${JSON.stringify({ header, records: recs }, null, 2)}\n`);
    const counts = scenarioCounts(recs);
    console.log(`B7 standard parity goldens wrote ${recs.length} records `
      + `(${header.scenarios.length} scenarios) to ${FIXTURE_PATH}`);
    for (const name of header.scenarios) console.log(`  ${name}: ${counts[name]} steps`);
    console.log(`  baseline_commit: ${header.baseline_commit}`);
    return;
  }
  let golden;
  try {
    golden = JSON.parse(fs.readFileSync(FIXTURE_PATH, 'utf8'));
  } catch (error) {
    console.error(`Golden fixture missing or unreadable at ${FIXTURE_PATH}: ${error.message}`);
    process.exit(1);
  }
  const recs = await runAll();
  assert.deepEqual(
    [...new Set(recs.map((r) => r.scenario))],
    golden.header.scenarios,
    'replayed scenario list matches the golden header');
  assert.equal(recs.length, golden.records.length,
    `record count matches golden (${golden.records.length})`);
  for (let i = 0; i < recs.length; i += 1) {
    try {
      assert.deepStrictEqual(recs[i], golden.records[i]);
    } catch (_) {
      const hit = firstDiff(recs[i], golden.records[i],
        `records[${i}] (${recs[i].scenario}#${recs[i].step})`);
      console.error(`B7 standard parity MISMATCH at record ${i} `
        + `(${recs[i].scenario}#${recs[i].step}, note: ${recs[i].note})`);
      if (hit) {
        console.error(`  first diff: ${hit.path}`);
        console.error(`    expected: ${JSON.stringify(hit.expected)}`);
        console.error(`    actual:   ${JSON.stringify(hit.actual)}`);
      }
      process.exit(1);
    }
  }
  const counts = scenarioCounts(recs);
  console.log(`B7 standard parity goldens match (${recs.length} records, `
    + `${golden.header.scenarios.length} scenarios)`);
  for (const name of golden.header.scenarios) console.log(`  ${name}: ${counts[name]} steps`);
}

main().then(
  () => {},
  (error) => { console.error(error); process.exit(1); },
);
