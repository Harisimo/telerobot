/* B7 adversarial replay stress: long stateful runs through the REAL modules.
 *
 * Drives the REAL src/telerobot/web_ui/js/websocket-manager.js,
 * js/bindings.js and js/components/controller-axes.js in a Node vm with
 * THREE/A-Frame stubs (same pattern as tests/test_b7_controller_axes_mapping.js),
 * at a simulated 30 Hz (dt ~33 ms), for 6000 frames per run across 3 seeded
 * runs (one scripted, two seeded-random via mulberry32 — failures are
 * reproducible from the printed seed).
 *
 * Mixed with realistic transitions: engage via grip / trigger-clutch / face
 * button maps (A/X and B/Y clutches; scheme switched mid-run), arm motion,
 * rotation, trigger sweeps, digital open/close holds, wrist roll analog and
  * digital, diagonals, UI vr-button + panel-grab interactions, mapping-editor
  * open/close, object3D loss/restore, missing-gamepad frames, controller
 * disconnect/reconnect, socket disconnect/reconnect, `controller_state
 * owner:false` flaps, `controller_rearm_required`, runtime-settings scheme
 * changes (all pairs), valid/invalid Custom drafts, draft-only mode flips,
 * reset hold/cooldown, disconnect-while-held, scheme-change-while-engaged,
 * and low-rate malformed physical inputs (NaN/Infinity/undefined/null/
 * strings/arrays/objects/out-of-range through the event + gamepad paths).
 *
 * Per-frame invariants (violation counter + first-violation context; any
 * violation fails the run):
 *  1. `enabled` is a boolean; `trigger` is exactly 0.5 whenever the effective
 *     mapping pins the trigger (bindings.trigger === 'engage') OR a VR-button
  *     interaction is active OR the mapping editor is open OR input is suppressed;
 *     `trigger` finite in [0,1] and `joystickX` finite in [-1,1] always;
 *     `pos` zeroed whenever not grabbing; no NaN/Infinity anywhere in a
 *     transmitted packet (stored state + wire frames).
 *  2. Engage edge integrity: every isGrabbing true->false is accompanied by
 *     exactly one falling-edge handler call; every false->true by exactly one
 *     rising call with the reference latch (grabStartPosition/Quaternion)
 *     equal to the pose at the rising tick; no duplicate edges per
 *     transition; no wire/stored packet with enabled=true while not grabbing;
 *     after every forced release, enabled stays false until the engage input
 *     physically reads at/below the release threshold (0.4) and then rises.
 *  3. No robot command from a config change alone: across every
 *     effective-mapping change with unchanged gripper-relevant physical
 *     inputs, the transmitted trigger must not step — EXCEPT transitions
 *     into a trigger-pinning map, where the 0.5 clutch pin wins over the
 *     continuity hold (asserted exactly). Roll (joystickX) intentionally
 *     follows the new mapping immediately (implemented semantics, covered by
 *     test_b7_bindings.js), so roll steps are logged as notes, not failures.
  *  4. Sequence numbers strictly monotonic per connection (a 0 frame is
  *     accepted only as a fresh-connection handshake); every sequenced packet
 *     emitted while the mapping editor is open is neutral (steady-state
 *     editor-open frames asserted neutral here; the synchronous boundary
 *     neutrals are covered by the toggle wrapper and skipped by sequence);
  *     wire action is only ever 'none'/'reset' and
 *     'reset' only while a reset pulse is live; trigger-clutch maps transmit
 *     exactly 0.5 (same pin as invariant 1).
 *  5. Malformed physical inputs: outputs stay valid; EVERY malformed value
 *     (NaN, +-Infinity, undefined, null, strings, arrays, objects, AND
 *     finite out-of-range numbers) fails neutral and never causes an
 *     engage. Out-of-range finite values are malformed, not saturated.
 *
 * Trigger-pin note: only the VR-button interaction set neutralizes the
 * gripper (updateControllerData). Panel-grab interactions suppress
 * trigger-engage but must NOT neutralize (test_b7_controller_axes_mapping.js
 * s14d), so the pin reads the vr-button set only, not
 * hasActiveUiButtonInteraction() (which covers both sets).
 *
 * Run: node tests/test_b7_replay_stress.js
 */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const FRAMES_PER_RUN = 6000;
const DT_MS = 33; // simulated 30 Hz

// ---------------------------------------------------------------------------
// Deterministic PRNG (mulberry32)
// ---------------------------------------------------------------------------
function mulberry32(seed) {
  let a = seed >>> 0;
  return function next() {
    a |= 0;
    a = (a + 0x6d2b79f5) | 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

// ---------------------------------------------------------------------------
// THREE stubs (same convention as the B7 harnesses)
// ---------------------------------------------------------------------------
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

// ---------------------------------------------------------------------------
// Time, transport, window stubs
// ---------------------------------------------------------------------------
let nowMs = 100000;
const pendingTimers = new Map();
let nextTimerId = 1;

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

  // Silence per-tick debug chatter inside the vm; the outer
  // console (summaries, violations) is untouched.
  const vmConsole = {
    log: (...a) => console.log(...a),
    info: (...a) => console.info(...a),
    warn: (...a) => console.warn(...a),
    error: (...a) => console.error(...a),
    debug: () => {},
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
  console: vmConsole,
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
vm.runInContext(fs.readFileSync('src/telerobot/web_ui/js/bindings.js', 'utf8'), context,
  { filename: 'bindings.js' });
vm.runInContext(fs.readFileSync('src/telerobot/web_ui/js/components/controller-axes.js', 'utf8'), context,
  { filename: 'controller-axes.js' });

const manager = window.webSocketManager;
assert.ok(manager && typeof manager.updateControllerData === 'function',
  'real manager singleton is installed');
const definition = componentDefinitions['controller-axes'];
assert.ok(definition, 'controller-axes registers');

// ---------------------------------------------------------------------------
// Capture wrappers
// ---------------------------------------------------------------------------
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
  triggerCalls.push({ action, durationMs, atMs: nowMs });
  const promise = nativeTrigger(action, durationMs);
  promise.catch(() => {});
  return promise;
};

// ---------------------------------------------------------------------------
// Component instances via the REAL init (production event wiring)
// ---------------------------------------------------------------------------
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
  };
  const inst = Object.assign(Object.create(definition), {
    el,
    data: {
      arrowLength: 0.05, arrowRadius: 0.001, coneLength: 0.02, coneRadius: 0.008,
      offset: { x: 0, y: 0, z: 0 }, showPosition: true, showRotation: false,
    },
  });
  inst.__gamepadAvailable = true;
  inst.__gamepadOverride = null; // one-frame gamepad button override or null
  const gamepadButtons = () => {
    const ov = inst.__gamepadOverride || {};
    const btn = (pressed, value) => ({ pressed: !!pressed, touched: false, value });
    const trig = ov.trigger !== undefined ? ov.trigger
      : btn(inst.triggerValue > 0, inst.triggerValue);
    // Button 1 is the documented grip/squeeze button: mirror the physical
    // squeeze like real hardware so the debounced grip-release reconciliation
    // sees an agreeing poll (a dropped gripup is out of scope for the replay
    // oracle; use ov.grip to force a disagreeing read if ever needed).
    const grip = ov.grip !== undefined ? ov.grip
      : btn(inst.gripPressed, inst.gripPressed ? 1 : 0);
    const prim = ov.primary !== undefined ? ov.primary
      : btn(inst.buttonA, inst.buttonA ? 1 : 0);
    const sec = ov.secondary !== undefined ? ov.secondary
      : btn(inst.buttonB, inst.buttonB ? 1 : 0);
    const stick = ov.stick !== undefined ? ov.stick
      : btn(inst.thumbstickButtonPressed, inst.thumbstickButtonPressed ? 1 : 0);
    return [trig, grip, btn(false, 0), stick, prim, sec];
  };
  el.components['tracked-controls'] = {
    get gamepad() {
      return inst.__gamepadAvailable ? { buttons: gamepadButtons() } : null;
    },
  };
  definition.init.call(inst);
  definition.onControllerConnected.call(inst);
  const counts = { rising: 0, falling: 0 };
  // Per-frame edge sequence (for strict alternation validation).
  const edgeSeq = [];
  const protoRising = definition._onEngageRising;
  const protoFalling = definition._onEngageFalling;
  inst._onEngageRising = function edgeCountedRising() {
    counts.rising += 1;
    edgeSeq.push({ f: frameRef.n, d: 'r' });
    return protoRising.call(this);
  };
  inst._onEngageFalling = function edgeCountedFalling() {
    counts.falling += 1;
    edgeSeq.push({ f: frameRef.n, d: 'f' });
    return protoFalling.call(this);
  };
  inst.__edgeCounts = counts;
  inst.__edgeSeq = edgeSeq;
  return inst;
}

// Shared mutable frame reference for the edge-sequence loggers; assigned
// per runReplay invocation before instances are created.
const frameRef = { n: -1 };

function setPose(inst, p, q) {
  inst.el.object3D.position.copy(new V(p[0], p[1], p[2]));
  inst.el.object3D.quaternion.copy(new Q(q.x, q.y, q.z, q.w));
}

// ---------------------------------------------------------------------------
// Config pool (valid + invalid Custom drafts)
// ---------------------------------------------------------------------------
const ARC_BASE = { natural_wrist_arc: 'Off' };
const CLUTCH_MAP = {
  grip: 'none', trigger: 'engage', face_primary: 'none', face_secondary: 'none',
  thumbstick_y: 'none', thumbstick_x: 'none',
};
const FACE_ENGAGE_MAP = {
  grip: 'none', trigger: 'gripper_analog', face_primary: 'engage', face_secondary: 'none',
  thumbstick_y: 'none', thumbstick_x: 'none',
};
// Round-3 model: the thumbstick is exactly two analog axes (no engage, no
// digitals); engage lives only on grip/trigger/faces. The former
// direction-engage slots are covered by the remaining valid clutch sources:
// B/Y face engage, a Grip clutch with digital face roll, and axis-analog
// gripper/roll maps.
const FACE_SECONDARY_ENGAGE_MAP = {
  grip: 'none', trigger: 'gripper_analog', face_primary: 'none', face_secondary: 'engage',
  thumbstick_y: 'none', thumbstick_x: 'none',
};
const GRIP_DIGITAL_ROLL_MAP = {
  grip: 'engage', trigger: 'none', face_primary: 'wrist_roll_left', face_secondary: 'wrist_roll_right',
  thumbstick_y: 'none', thumbstick_x: 'none',
};
const ANALOG_CUSTOM_MAP = {
  grip: 'engage', trigger: 'gripper_analog', face_primary: 'none', face_secondary: 'none',
  thumbstick_y: 'none', thumbstick_x: 'none',
};
const AXIS_GRIPPER_MAP = {
  grip: 'engage', trigger: 'none', face_primary: 'none', face_secondary: 'none',
  thumbstick_y: 'gripper_analog', thumbstick_x: 'wrist_roll_analog',
};
const DIGITAL_CUSTOM_MAP = {
  grip: 'engage', trigger: 'none', face_primary: 'gripper_close', face_secondary: 'gripper_open',
  thumbstick_y: 'none', thumbstick_x: 'wrist_roll_analog',
};
// Grip-analog holder (Quest squeeze confirmed analog 0.0-1.0): the clutch
// lives on face_primary so exactly one engage holder remains.
const GRIP_ANALOG_MAP = {
  grip: 'gripper_analog', trigger: 'none', face_primary: 'engage', face_secondary: 'none',
  thumbstick_y: 'none', thumbstick_x: 'none',
};
const VALID_GRIP_DUPE = {
  grip: 'gripper_analog', trigger: 'gripper_analog', face_primary: 'engage', face_secondary: 'none',
  thumbstick_y: 'none', thumbstick_x: 'none',
};
const INVALID_TWO_ENGAGE = { ...ANALOG_CUSTOM_MAP, trigger: 'engage' };
const INVALID_NO_ENGAGE = { ...ANALOG_CUSTOM_MAP, grip: 'none' };
const INVALID_UNKNOWN_ACTION = { ...ANALOG_CUSTOM_MAP, grip: 'fly' };
const INVALID_MISSING_KEY = (() => { const m = { ...ANALOG_CUSTOM_MAP }; delete m.grip; return m; })();
// Duplicate analog holders are LEGAL (arbitrated at runtime): these former
// INVALID_*_CONFLICT maps are now valid Custom stress shapes exercising
// arbitration under the replay harness.
const VALID_TRIGGER_AXIS_DUPE = {
  ...ANALOG_CUSTOM_MAP, thumbstick_y: 'gripper_analog',
};
const VALID_GRIP_AXIS_DUPE = {
  ...GRIP_ANALOG_MAP, thumbstick_x: 'gripper_analog',
  face_primary: 'engage',
};
const CONFIGS = [
  { control_scheme: 'Standard' },
  { control_scheme: 'Alternative', gripper_trigger_mode: 'Press Trigger to Open' },
  { control_scheme: 'Alternative', gripper_trigger_mode: 'Press Trigger to Close' },
  { control_scheme: 'Custom', control_bindings: CLUTCH_MAP },
  { control_scheme: 'Custom', control_bindings: FACE_ENGAGE_MAP },
  { control_scheme: 'Custom', control_bindings: FACE_SECONDARY_ENGAGE_MAP },
  { control_scheme: 'Custom', control_bindings: GRIP_DIGITAL_ROLL_MAP },
  { control_scheme: 'Custom', control_bindings: ANALOG_CUSTOM_MAP },
  { control_scheme: 'Custom', control_bindings: AXIS_GRIPPER_MAP },
  { control_scheme: 'Custom', control_bindings: DIGITAL_CUSTOM_MAP },
  { control_scheme: 'Custom', control_bindings: GRIP_ANALOG_MAP },
  { control_scheme: 'Custom', control_bindings: INVALID_TWO_ENGAGE },
  { control_scheme: 'Custom', control_bindings: INVALID_NO_ENGAGE },
  { control_scheme: 'Custom', control_bindings: INVALID_UNKNOWN_ACTION },
  { control_scheme: 'Custom', control_bindings: INVALID_MISSING_KEY },
  { control_scheme: 'Custom', control_bindings: VALID_TRIGGER_AXIS_DUPE },
  { control_scheme: 'Custom', control_bindings: VALID_GRIP_DUPE },
  { control_scheme: 'Custom', control_bindings: VALID_GRIP_AXIS_DUPE },
  { control_scheme: 'BogusScheme' },
];

// Mirror of the resolver engage-value computation, evaluated over the
// COMPONENT fields (what the resolver actually samples each tick, including
// gamepad-poll overrides). Only grip, trigger, and the face buttons can
// carry engage; the thumbstick axes never can. Used to track the
// fresh-engage latch.
function engageValueFor(f, engageInput) {
  // Strict fail-neutral mirror of bindings.js: only well-typed, finite,
  // in-range values (1e-6 epsilon band clamped in) count; malformed
  // neutralizes to 0 and never engages.
  const sanitizeTrigger = (v) => {
    if (typeof v !== 'number' || !Number.isFinite(v)) return null;
    if (v >= 0 && v <= 1) return v;
    if (v > -1e-6 && v < 0) return 0;
    if (v > 1 && v < 1 + 1e-6) return 1;
    return null;
  };
  switch (engageInput) {
    case 'grip': return f.grip === true ? 1 : 0;
    case 'trigger': {
      const st = sanitizeTrigger(f.trigger);
      return st === null ? 0 : st;
    }
    case 'face_primary': return f.buttonA === true ? 1 : 0;
    case 'face_secondary': return f.buttonB === true ? 1 : 0;
    default: return 0;
  }
}

function isFinitePacket(value) {
  if (typeof value === 'number') return Number.isFinite(value);
  if (Array.isArray(value)) return value.every(isFinitePacket);
  if (value !== null && typeof value === 'object') {
    return Object.values(value).every(isFinitePacket);
  }
  return true;
}

// Mirror of the resolver gripper-continuity signature (bindings.js
// _gripperSignature/_sameGripperSignature): sanitized trigger (malformed =>
// 0.5) + strict booleans + sanitized stick axes (malformed => neutral 0),
// compared with the 0.001 hold epsilons. The mapping-change continuity check
// below only asserts an exact hold while this signature is unchanged: any
// real input motion — including stick motion for stick-mapped gripper maps
// (R1) — legitimately releases the hold and applies the new synthesis.
function gripperSigOf(f) {
  const sanitizeTrigger = (v) => {
    if (typeof v !== 'number' || !Number.isFinite(v)) return null;
    if (v >= 0 && v <= 1) return v;
    if (v > -1e-6 && v < 0) return 0;
    if (v > 1 && v < 1 + 1e-6) return 1;
    return null;
  };
  const sanitizeAxis = (v) => {
    if (typeof v !== 'number' || !Number.isFinite(v)) return null;
    if (v >= -1 && v <= 1) return v;
    if (v > -1 - 1e-6 && v < -1) return -1;
    if (v > 1 && v < 1 + 1e-6) return 1;
    return null;
  };
  const st = sanitizeTrigger(f.trigger);
  // gripAnalog mirrors the trigger exactly (Quest squeeze analog 0.0-1.0):
  // sanitized with the same band, malformed => 0.5, compared with the same
  // 0.001 hold epsilon. Tracks bindings.js _gripperSignature.
  const sg = sanitizeTrigger(f.gripAnalog);
  const sx = sanitizeAxis(f.stickX);
  const sy = sanitizeAxis(f.stickY);
  return {
    trigger: st === null ? 0.5 : st,
    gripAnalog: sg === null ? 0.5 : sg,
    buttonA: f.buttonA === true,
    buttonB: f.buttonB === true,
    grip: f.grip === true,
    joystickX: sx === null ? 0 : sx,
    joystickY: sy === null ? 0 : sy,
  };
}

function sameSig(a, b) {
  return Math.abs(a.trigger - b.trigger) <= 0.001
    && Math.abs(a.gripAnalog - b.gripAnalog) <= 0.001
    && a.buttonA === b.buttonA
    && a.buttonB === b.buttonB
    && a.grip === b.grip
    && Math.abs(a.joystickX - b.joystickX) <= 0.001
    && Math.abs(a.joystickY - b.joystickY) <= 0.001;
}

function drift(v, lo, hi, step, random) {
  return Math.max(lo, Math.min(hi, v + (random() - 0.5) * 2 * step));
}

// ---------------------------------------------------------------------------
// Replay engine: one seeded run of FRAMES_PER_RUN frames.
// ---------------------------------------------------------------------------
async function runReplay({ name, seed, scripted }) {
  const rng = mulberry32(seed);
  const pick = (arr) => arr[Math.floor(rng() * arr.length)];
  const chance = (p) => rng() < p;

  const violations = [];
  const pinSnaps = [];
  // Sequence tracker: anchored to the setup handshake below; `reconnect()`
  // flips `expectSeqReset` for mid-run reconnects.
  let lastSeq = null;
  let expectSeqReset = true;
  const stats = {
    frames: 0, schemeChanges: 0, edges: 0, releases: 0, resetFrames: 0,
    malformed: 0, uiToggles: 0, edToggles: 0, connFlaps: 0,
  };
  const violate = (check, frame, hand, msg, extra) => {
    violations.push({
      run: name, seed, frame, hand, check, msg,
      extra: extra === undefined ? null : JSON.parse(JSON.stringify(extra, (_k, v) =>
        typeof v === 'number' && !Number.isFinite(v) ? String(v) : v)),
    });
  };

  // Fresh harness state: full reconnect, cleared logs/cursors.
  if (manager.isConnected) manager.disconnect();
  manager.runtimeSettings = { ...ARC_BASE };
  manager.controllerInputSuppressed = false;
  const connected = manager.connect();
  lastSocket().onopen();
  assert.equal(await connected, true, `${name}: setup connect succeeds`);
  const right = makeInstance('right');
  const left = makeInstance('left');
  const hands = { right, left };
  updateLog.length = 0;
  bus.length = 0;
  triggerCalls.length = 0;
  // The setup handshake (sequence 0) was already emitted before the cursor
  // reset; anchor the monotonic tracker to it.
  lastSeq = manager.controllerSequence - 1;
  expectSeqReset = false;

  // Per-resolver setConfig wrap: records effective-mapping changes.
  const mappingLog = [];
  let currentFrame = -1;
  for (const [hand, inst] of Object.entries(hands)) {
    const resolver = inst.controlResolver;
    const nativeSetConfig = resolver.setConfig.bind(resolver);
    resolver.setConfig = (config) => {
      const before = resolver.getEffectiveConfig();
      const preTrig = manager.controllerData[hand]
        ? manager.controllerData[hand].trigger : undefined;
      const result = nativeSetConfig(config);
      const after = resolver.getEffectiveConfig();
      if (result.changed) {
        stats.schemeChanges += 1;
        mappingLog.push({
          frame: currentFrame, hand, changed: true,
          before: before.scheme, after: after.scheme,
          afterBindings: { ...after.bindings },
          preTrigger: preTrig,
          // Sampled component fields at arming time (what the resolver's
          // continuity signature was built from): the check below compares
          // these with the post-frame fields so input motion (including
          // stick motion per R1) legitimately skips the exact-hold assertion.
          preFields: { ...fieldsOf(inst) },
        });
      }
      return result;
    };
  }

  // Mapping-editor window tracking (boundary frames emitted synchronously
  // inside the call are allowed and must be neutral; their sequences are
  // recorded so the wire checks can exempt them). Any synchronous
  // neutralization also stale-marks the frame: the next batched tick frame
  // legitimately carries the neutralized sibling segment for half a tickBoth.
  const nativeEd = manager.setMappingEditorActive.bind(manager);
  const boundarySeqs = new Set();
  let midFrameNeutral = false;
  let edActive = false;
  manager.setMappingEditorActive = (active) => {
    const busBefore = bus.length;
    const result = nativeEd(active);
    const boundary = bus.slice(busBefore).filter((m) => m && typeof m.sequence === 'number');
    if (boundary.length > 0) midFrameNeutral = true;
    for (const frameMsg of boundary) {
      boundarySeqs.add(frameMsg.sequence);
      for (const hand of ['left', 'right']) {
        const seg = frameMsg[hand];
        const bad = !seg || seg.enabled !== false || seg.trigger !== 0.5
          || JSON.stringify(seg.pos) !== JSON.stringify([0, 0, 0]);
        if (bad) {
          violate('editor-boundary-neutral', currentFrame, hand,
            'editor boundary frame is not neutral', { frameMsg });
        }
      }
    }
    if (result === true) {
      edActive = active === true;
      stats.edToggles += 1;
    }
    return result;
  };

  let settingsSent = false;
  const sendSettingsState = (detail) => {
    if (!manager.socket || manager.socket.readyState !== FakeSocket.OPEN) return false;
    lastSocket().onmessage({ data: JSON.stringify({ type: 'runtime_settings_state', ...detail }) });
    settingsSent = true;
    return true;
  };
  const sendRaw = (obj) => {
    if (!manager.socket || manager.socket.readyState !== FakeSocket.OPEN) return false;
    const busBefore = bus.length;
    lastSocket().onmessage({ data: JSON.stringify(obj) });
    // controller_rearm_required emits a neutral handshake that keeps the
    // sequence namespace: same boundary class as editor neutrals.
    for (const m of bus.slice(busBefore)) {
      if (m && typeof m.sequence === 'number') {
        boundarySeqs.add(m.sequence);
        midFrameNeutral = true;
      }
    }
    return true;
  };
  const reconnect = async () => {
    const promise = manager.connect();
    lastSocket().onopen();
    expectSeqReset = true;
    await promise;
  };

  // Physical state per hand (source of truth; synced to instances Ostensibly
  // each frame through the real event handlers).
  const phys = {
    right: freshPhys([0.30, 1.20, -0.40]),
    left: freshPhys([0.28, 1.18, -0.38]),
  };
  function freshPhys(p) {
    return {
      grip: false, trigger: 0, buttonA: false, buttonB: false,
      stickX: 0, stickY: 0, stickBtn: false,
      pose: p.slice(), yaw: 0,
      gamepad: true, object3D: true, connected: true,
      phase: 'release', t: 20,
    };
  }
  const zeroPhysInputs = (hand) => {
    const p = phys[hand];
    p.grip = false; p.trigger = 0; p.buttonA = false; p.buttonB = false;
    p.stickX = 0; p.stickY = 0; p.stickBtn = false;
  };

  const uiButtons = [];
  const grabEls = [];
  let resetHold = null;
  const edPress = { right: 0, left: 0 };
  const needFresh = { right: false, left: false };
  const needFreshAtStart = { right: false, left: false };
  const resetInFlight = { value: false };
  let malformedArmed = null;
  let uiWasActive = false;
  let edWasActiveShadow = false;
  let pendingConnect = null;

  const effEngageInput = (hand) => {
    try {
      const cfg = hands[hand].controlResolver.getEffectiveConfig();
      for (const [input, action] of Object.entries(cfg.bindings)) {
        if (action === 'engage') return input;
      }
    } catch (_) { /* default below */ }
    return 'grip';
  };
  const effTriggerPinned = (hand) => {
    try {
      return hands[hand].controlResolver.getEffectiveConfig().bindings.trigger === 'engage';
    } catch (_) { return false; }
  };
  const latchOf = (inst) => {
    try {
      return {
        p: [inst.grabStartPosition.x, inst.grabStartPosition.y, inst.grabStartPosition.z],
        q: [inst.grabStartQuaternion.x, inst.grabStartQuaternion.y,
          inst.grabStartQuaternion.z, inst.grabStartQuaternion.w],
      };
    } catch (_) {
      return null;
    }
  };
  const fieldsOf = (inst) => ({
    grip: inst.gripPressed, trigger: inst.triggerValue,
    // Component gripAnalogValue mirrors the polled buttons[1].value (Quest
    // squeeze analog); absent in older harnesses => neutral 0, exactly like
    // the component's own default in _sampleControlBindings.
    gripAnalog: (typeof inst.gripAnalogValue === 'number') ? inst.gripAnalogValue : 0,
    buttonA: inst.buttonA, buttonB: inst.buttonB,
    stickX: inst.joystickX, stickY: inst.joystickY,
  });
  const pinActiveFor = (hand) => {
    const vrButtons = manager._uiButtonInteractions.size > 0;
    return effTriggerPinned(hand) || vrButtons || edActive
      || manager.controllerInputSuppressed === true;
  };

  function setEngageActive(hand, active) {
    const p = phys[hand];
    switch (effEngageInput(hand)) {
      case 'grip': p.grip = active; break;
      case 'trigger': p.trigger = active ? 0.85 + rng() * 0.15 : 0.05 + rng() * 0.1; break;
      case 'face_primary': p.buttonA = active; break;
      case 'face_secondary': p.buttonB = active; break;
      default: p.grip = active; break;
    }
  }

  function evolvePhysical(hand) {
    const p = phys[hand];
    // Press/release program on the CURRENT engage input: the release phase
    // always drives the engage input low (clears the fresh-engage latch).
    if (p.phase === 'release') {
      setEngageActive(hand, false);
      p.t -= 1;
      if (p.t <= 0) { p.phase = 'press'; p.t = 60 + Math.floor(rng() * 240); }
    } else {
      setEngageActive(hand, true);
      p.t -= 1;
      if (p.t <= 0) { p.phase = 'release'; p.t = 20 + Math.floor(rng() * 120); }
    }
    // Background random walk on the non-engage inputs.
    if (chance(0.3)) p.trigger = drift(p.trigger, 0, 1, 0.05, rng);
    if (chance(0.05)) p.trigger = rng();
    if (chance(0.3)) p.stickX = drift(p.stickX, -1, 1, 0.08, rng);
    if (chance(0.3)) p.stickY = drift(p.stickY, -1, 1, 0.08, rng);
    if (chance(0.02)) { p.stickX = rng() * 2 - 1; p.stickY = rng() * 2 - 1; } // diagonals
    if (chance(0.03)) p.buttonA = !p.buttonA;
    if (chance(0.03)) p.buttonB = !p.buttonB;
    if (chance(0.01)) p.stickBtn = !p.stickBtn;
    for (let i = 0; i < 3; i += 1) {
      p.pose[i] = Math.max(-1, Math.min(1.5, p.pose[i] + (rng() - 0.5) * 0.004));
    }
    p.yaw += (rng() - 0.5) * 4;
    if (chance(0.005)) {
      p.pose[0] += (rng() - 0.5) * 0.1;
      p.yaw += (rng() - 0.5) * 40;
    }
  }

  function applyPhysical(hand) {
    const inst = hands[hand];
    const p = phys[hand];
    // Sync object3D presence from the phys source of truth.
    if (p.object3D && !inst.el.object3D && inst.__savedObject3D) {
      inst.el.object3D = inst.__savedObject3D;
    } else if (!p.object3D && inst.el.object3D) {
      inst.__savedObject3D = inst.el.object3D;
      inst.el.object3D = null;
    }
    if (!p.connected || !inst.el.object3D) return;
    setPose(inst, p.pose, yQuat(p.yaw));
    if (p.grip) definition.onGripDown.call(inst);
    else definition.onGripUp.call(inst);
    definition.onTriggerChanged.call(inst, { detail: { value: p.trigger } });
    // A/B only while a pose exists (panel handlers may sample it).
    if (p.buttonA) definition.onAButtonDown.call(inst);
    else definition.onAButtonUp.call(inst);
    if (p.buttonB) definition.onBButtonDown.call(inst);
    else definition.onBButtonUp.call(inst);
    definition.onThumbstickMoved.call(inst, { detail: { x: p.stickX, axis: [p.stickX, p.stickY] } });
    inst.joystickY = p.stickY;
    if (hand === 'right' && resetHold) inst.thumbstickButtonPressed = true;
    else inst.thumbstickButtonPressed = p.stickBtn;
    inst.__gamepadAvailable = p.gamepad;
  }

  const MALFORMED = [
    { label: 'NaN', value: NaN, noEngage: true },
    { label: 'Infinity', value: Infinity, noEngage: true },
    { label: '-Infinity', value: -Infinity, noEngage: true },
    { label: 'undefined', value: undefined, noEngage: true },
    { label: 'null', value: null, noEngage: true },
    { label: 'string', value: 'bogus', noEngage: true },
    { label: 'empty-string', value: '', noEngage: true },
    { label: 'array', value: [0.5], noEngage: true },
    { label: 'object', value: { v: 1 }, noEngage: true },
    { label: 'out-of-range-high', value: 2.5, noEngage: true },
    { label: 'out-of-range-low', value: -2.5, noEngage: true },
  ];

  function injectMalformed(hand) {
    const p = phys[hand];
    const entry = pick(MALFORMED);
    const target = pick(['trigger-event', 'stick-event', 'gamepad']);
    stats.malformed += 1;
    if (target === 'trigger-event') {
      definition.onTriggerChanged.call(hands[hand], { detail: { value: entry.value } });
      if (typeof entry.value === 'number' && Number.isFinite(entry.value)) {
        p.trigger = Math.max(0, Math.min(1, entry.value));
      }
    } else if (target === 'stick-event') {
      definition.onThumbstickMoved.call(hands[hand],
        { detail: { x: entry.value, axis: [entry.value, entry.value] } });
    } else {
      hands[hand].__gamepadOverride = {
        trigger: { pressed: true, value: entry.value },
        primary: { pressed: false, value: 0 },
        secondary: { pressed: false, value: 0 },
        stick: { pressed: false, value: 0 },
      };
    }
    // No-engage expectation only when the rest of this hand is neutral.
    // Under the strict fail-neutral policy every malformed value (including
    // finite out-of-range) neutralizes, so all entries carry noEngage: true.
    const neutral = p.grip === false && p.buttonA === false && p.buttonB === false
      && p.stickX === 0 && p.stickY === 0
      && (target === 'trigger-event' || p.trigger === 0);
    malformedArmed = {
      hand, label: entry.label, target,
      expectNoEngage: entry.noEngage && neutral && hands[hand].isGrabbing === false,
    };
  }

  async function scriptedEvents(frame) {
    const at = (f) => frame === f;
    const every = (n, off) => frame % n === off;
    // Scheme tour covering all pairs + invalid drafts.
    const tour = [0, 3, 1, 4, 2, 5, 6, 7, 8, 0, 9, 10, 11, 12, 13, 14, 1, 2, 0];
    if (frame % 300 === 0 && frame / 300 < tour.length) {
      sendSettingsState({ ...ARC_BASE, ...CONFIGS[tour[Math.floor(frame / 300)]] });
    }
    // Draft-only mode flips (never a mapping change).
    if (at(650)) sendSettingsState({ ...ARC_BASE, scheme: 'Alternative', gripper_trigger_mode: 'Press Trigger to Close' });
    if (at(700)) sendSettingsState({ ...ARC_BASE, scheme: 'Alternative', gripper_trigger_mode: 'Press Trigger to Open' });
    // Scheme change while engaged (both directions across the run).
    if (at(1500) || at(3500)) {
      for (const hand of ['right', 'left']) {
        setEngageActive(hand, true);
        if (!phys[hand].connected) {
          definition.onControllerConnected.call(hands[hand]);
          phys[hand].connected = true;
        }
      }
      sendSettingsState({ ...ARC_BASE, ...(frame < 2000 ? { control_scheme: 'Standard' } : CONFIGS[3]) });
    }
    // UI vr-button + panel-grab toggles.
    if (every(500, 100)) {
      const el = { id: `ui-${frame}` };
      uiButtons.push(el);
      manager.beginUiButtonInteraction(el);
      stats.uiToggles += 1;
    }
    if (every(500, 300) && uiButtons.length > 0) {
      manager.endUiButtonInteraction(uiButtons.pop());
      stats.uiToggles += 1;
    }
    if (every(700, 200)) {
      const el = { id: `grab-${frame}` };
      grabEls.push(el);
      manager.beginUiGrabInteraction(el);
      stats.uiToggles += 1;
    }
    if (every(700, 550) && grabEls.length > 0) {
      manager.endUiGrabInteraction(grabEls.pop());
      stats.uiToggles += 1;
    }
    // Mapping-editor windows; A presses during the first window ride the
    // phys program (genuine hold/release cycles through applyPhysical).
    if (at(1000) || at(3000) || at(5000)) manager.setMappingEditorActive(true);
    if (at(1120) || at(3060) || at(5120)) manager.setMappingEditorActive(false);
    if (at(1010) || at(1040)) edPress.right = 8;
    // object3D loss/restore on right while moving (recovery pose jumps far).
    if (at(1300)) phys.right.object3D = false;
    if (at(1360)) {
      phys.right.object3D = true;
      phys.right.pose = [phys.right.pose[0] + 0.3, phys.right.pose[1], phys.right.pose[2]];
    }
    // Missing-gamepad burst on left.
    if (at(2000)) phys.left.gamepad = false;
    if (at(2060)) phys.left.gamepad = true;
    // Controller disconnect/reconnect while held.
    if (at(2200)) {
      setEngageActive('right', true);
      definition.onControllerDisconnected.call(right);
      phys.right.connected = false;
      zeroPhysInputs('right');
    }
    if (at(2260)) {
      definition.onControllerConnected.call(right);
      phys.right.connected = true;
    }
    // Socket disconnect/reconnect + owner flaps + rearm.
    if (at(2500)) manager.disconnect();
    if (at(2620)) await reconnect();
    if (at(2800)) sendRaw({ type: 'controller_state', owner: false });
    if (at(2860)) sendRaw({ type: 'controller_state', owner: true });
    if (at(2900)) sendRaw({ type: 'controller_rearm_required' });
    // Reset hold (right stick button) + cooldown probe.
    if (at(3200)) resetHold = { startFrame: frame };
    if (at(3245)) resetHold = null;
    if (at(3260)) resetHold = { startFrame: frame }; // inside cooldown: must not refire
    if (at(3305)) resetHold = null;
    // Malformed bursts.
    if (every(977, 11)) injectMalformed(chance(0.5) ? 'right' : 'left');
  }

  function randomEvents() {
    // A settings change keeps the frame physically quiet so the continuity
    // attribution (unchanged inputs) is exact.
    if (chance(0.003)) {
      if (sendSettingsState({ ...ARC_BASE, ...pick(CONFIGS) })) return 'quiet';
    }
    if (chance(0.0012)) {
      const mode = chance(0.5) ? 'Press Trigger to Open' : 'Press Trigger to Close';
      if (sendSettingsState({ ...ARC_BASE, scheme: 'Alternative', gripper_trigger_mode: mode })) return 'quiet';
    }
    if (chance(0.004)) {
      if (uiButtons.length > 0 && chance(0.5)) manager.endUiButtonInteraction(uiButtons.pop());
      else { const el = { id: `rui-${currentFrame}` }; uiButtons.push(el); manager.beginUiButtonInteraction(el); }
      stats.uiToggles += 1;
    }
    if (chance(0.003)) {
      if (grabEls.length > 0 && chance(0.5)) manager.endUiGrabInteraction(grabEls.pop());
      else { const el = { id: `rgrab-${currentFrame}` }; grabEls.push(el); manager.beginUiGrabInteraction(el); }
      stats.uiToggles += 1;
    }
    if (chance(0.0012)) manager.setMappingEditorActive(!edActive);
    if (chance(0.0012) && phys.right.object3D) {
      phys.right.object3D = false;
    } else if (chance(0.004) && !phys.right.object3D) {
      phys.right.object3D = true;
      phys.right.pose = [phys.right.pose[0] + 0.2, phys.right.pose[1], phys.right.pose[2]];
    }
    if (chance(0.002)) {
      phys.left.gamepad = !phys.left.gamepad;
    }
    if (chance(0.0012)) {
      const hand = chance(0.7) ? 'right' : 'left';
      if (phys[hand].connected) {
        definition.onControllerDisconnected.call(hands[hand]);
        phys[hand].connected = false;
        zeroPhysInputs(hand);
      } else {
        definition.onControllerConnected.call(hands[hand]);
        phys[hand].connected = true;
      }
    }
    if (chance(0.0012)) {
      if (manager.isConnected) {
        manager.disconnect();
        stats.connFlaps += 1;
      } else {
        pendingConnect = reconnect().then(() => { pendingConnect = null; });
        stats.connFlaps += 1;
      }
    }
    if (chance(0.0012)) sendRaw({ type: 'controller_state', owner: false });
    if (chance(0.0012)) sendRaw({ type: 'controller_state', owner: true });
    if (chance(0.0008)) sendRaw({ type: 'controller_rearm_required' });
    if (!resetHold && chance(0.001)) resetHold = { startFrame: currentFrame };
    if (resetHold && currentFrame - resetHold.startFrame > 30 + Math.floor(rng() * 30)) resetHold = null;
    if (chance(0.005)) injectMalformed(chance(0.5) ? 'right' : 'left');
    // A presses while the editor is open ride the phys program (genuine cycles).
    if (edActive && chance(0.02) && phys.right.object3D) edPress.right = 5 + Math.floor(rng() * 10);
    return null;
  }

  function frameContext(hand) {
    const inst = hands[hand];
    const p = phys[hand];
    let scheme = '?';
    let engageInput = '?';
    try {
      const cfg = inst.controlResolver.getEffectiveConfig();
      scheme = cfg.scheme;
      for (const [input, action] of Object.entries(cfg.bindings)) {
        if (action === 'engage') engageInput = input;
      }
    } catch (_) { /* leave placeholders */ }
    return {
      grab: inst.isGrabbing,
      grip: p.grip, trigger: p.trigger, buttonA: p.buttonA, buttonB: p.buttonB,
      stickX: p.stickX, stickY: p.stickY, gamepad: p.gamepad,
      object3D: !!inst.el.object3D, connected: p.connected,
      scheme, engageInput,
      needFresh: needFresh[hand],
      ed: edActive, ui: manager.hasActiveUiButtonInteraction(),
      vrButtons: manager._uiButtonInteractions.size,
      conn: manager.isConnected, suppressed: manager.controllerInputSuppressed,
      stored: manager.controllerData[hand],
    };
  }

  function checkFrame(frame, preGrab, evPre, pinPrev, busBefore, wasEdActive, wireGrace) {
    const newFrames = bus.slice(busBefore);
    const seqFrames = newFrames.filter((m) => m && typeof m.sequence === 'number');

    // --- Suspension: while the mapping editor is open for the whole frame,
    // ticks still emit frames, but every segment must be neutral
    // (enabled=false, trigger=0.5, pos zeroed). Transition frames are owned
    // by the boundary wrapper (exempted by sequence) and the pre/post
    // tolerance below.
    if (wasEdActive && edActive) {
      for (const m of seqFrames) {
        if (boundarySeqs.has(m.sequence)) continue;
        for (const hand of ['left', 'right']) {
          const seg = m[hand];
          if (!seg) continue;
          const neutral = seg.enabled === false && seg.trigger === 0.5
            && JSON.stringify(seg.pos) === JSON.stringify([0, 0, 0]);
          if (!neutral) {
            violate('editor-suspension-neutral', frame, hand,
              'frame emitted while the mapping editor is open is not neutral', { seg });
          }
        }
      }
    }
    // --- Sequence monotonicity per connection.
    for (const m of seqFrames) {
      if (m.sequence === 0) {
        if (!expectSeqReset) {
          violate('sequence-reset', frame, 'both',
            'sequence reset to 0 without a fresh connection', { sequence: 0 });
        }
        expectSeqReset = false;
      } else if (lastSeq === null || m.sequence !== lastSeq + 1) {
        violate('sequence-monotonic', frame, 'both',
          `sequence step ${lastSeq} -> ${m.sequence}`, { lastSeq, sequence: m.sequence });
      }
      lastSeq = m.sequence;
      // --- Action pulses: only none/reset, reset only while live.
      if (m.action !== 'none' && m.action !== 'reset') {
        violate('action-pulse', frame, 'both', `unexpected action pulse: ${m.action}`, {});
      }
      if (m.action === 'reset') {
        stats.resetFrames += 1;
        if (manager.currentAction !== 'reset' && !resetInFlight.value) {
          violate('action-pulse', frame, 'both',
            'reset pulse on the wire with no live reset action', {});
        }
      }
    }
    if (manager.currentAction === 'reset') resetInFlight.value = true;
    if (seqFrames.length > 0 && seqFrames.at(-1).action === 'none'
      && manager.currentAction === 'none') {
      resetInFlight.value = false;
    }

    for (const hand of ['right', 'left']) {
      const inst = hands[hand];
      const stored = manager.controllerData[hand];
      // This frame's edge sequence (strict alternation validation below).
      const seq = [];
      while (edgeCursor[hand] < inst.__edgeSeq.length) {
        const entry = inst.__edgeSeq[edgeCursor[hand]];
        if (entry.f !== frame) break;
        seq.push(entry.d);
        edgeCursor[hand] += 1;
      }
      const rising = seq.filter((d) => d === 'r').length;
      const falling = seq.filter((d) => d === 'f').length;

      // --- Edge integrity: the per-frame edge sequence must strictly
      // alternate (a frame may legitimately contain several genuine
      // transitions, e.g. discrete down/up event pairs), start after the
      // previous frame's last edge, and net to the observed transition.
      const edgeCtx = () => ({
        preGrab: preGrab[hand], postGrab: inst.isGrabbing,
        seq: seq.join(''), lastDir: lastDir[hand], evPre: evPre[hand],
        needFreshAtStart: needFreshAtStart[hand],
        ctx: frameContext(hand),
      });
      let alternating = true;
      for (let i = 1; i < seq.length; i += 1) {
        if (seq[i] === seq[i - 1]) alternating = false;
      }
      if (seq.length > 0 && seq[0] === lastDir[hand]) alternating = false;
      const net = (inst.isGrabbing ? 1 : 0) - (preGrab[hand] ? 1 : 0);
      if (!alternating) {
        violate('edge-order', frame, hand,
          `non-alternating edge sequence '${seq.join('')}' after '${lastDir[hand]}'`, edgeCtx());
      }
      if (rising - falling !== net) {
        violate('edge-net', frame, hand,
          `edges (rising +${rising}, falling +${falling}) net to ${rising - falling} ` +
          `but grabbing went ${preGrab[hand]}->${inst.isGrabbing}`, edgeCtx());
      }
      if (seq.length > 0) lastDir[hand] = seq[seq.length - 1];
      if (rising >= 1 && inst.el.object3D) {
        const latch = latchOf(inst);
        const pose = {
          p: [inst.el.object3D.position.x, inst.el.object3D.position.y, inst.el.object3D.position.z],
          q: [inst.el.object3D.quaternion.x, inst.el.object3D.quaternion.y,
            inst.el.object3D.quaternion.z, inst.el.object3D.quaternion.w],
        };
        if (JSON.stringify(latch) !== JSON.stringify(pose)) {
          violate('edge-latch-pose', frame, hand,
            'rising latch does not equal the pose at the rising tick', { latch, pose });
        }
      }
      stats.edges += rising;
      stats.releases += falling;
      // --- Fresh-engage latch: no clean single rise while armed with a
      // high input (roundtrip rises inside multi-transition frames are
      // ambiguous by construction and skipped here).
      if (rising === 1 && falling === 0 && preGrab[hand] === false
        && needFreshAtStart[hand] && evPre[hand] > 0.4) {
        violate('fresh-engage', frame, hand,
          'engaged while the fresh-engage latch was armed (no <=0.4 read since the forced release)',
          edgeCtx());
      }

      // --- Stored packet validity (skipped when the tick could not sample:
      // a missing object3D means no update ran and stored data is stale).
      if (inst.el.object3D && stored) {
        if (typeof stored.enabled !== 'boolean') {
          violate('packet-enabled-type', frame, hand, 'enabled is not a boolean', {});
        }
        if (typeof stored.trigger !== 'number' || !Number.isFinite(stored.trigger)
          || stored.trigger < 0 || stored.trigger > 1) {
          violate('packet-trigger-range', frame, hand,
            `trigger out of [0,1]: ${String(stored.trigger)}`, {});
        }
        if (typeof stored.joystickX !== 'number' || !Number.isFinite(stored.joystickX)
          || stored.joystickX < -1 || stored.joystickX > 1) {
          violate('packet-joystick-range', frame, hand,
            `joystickX out of [-1,1]: ${String(stored.joystickX)}`, {});
        }
        if (!isFinitePacket(stored)) {
          violate('packet-finite', frame, hand, 'NaN/Infinity in stored packet', {});
        }
        // While the mapping editor is open the teleop path is suspended by
        // design: the logical latch may stay engaged (s5) while stored
        // packets are neutral. While suppressed (intentional disconnect)
        // stored data is neutralized regardless of the latch. While
        // disconnected without suppression, ticks skip updates, so stored
        // data is stale-by-design. In all three cases only validity + the
        // 0.5 pin are asserted.
        const stale = !manager.isConnected && !edActive
          && manager.controllerInputSuppressed !== true;
        if (!edActive && !stale && manager.controllerInputSuppressed !== true) {
          if (inst.isGrabbing === false) {
            if (stored.enabled !== false) {
              violate('packet-enabled-while-idle', frame, hand,
                'stored enabled=true while not grabbing', frameContext(hand));
            }
            if (JSON.stringify(stored.pos) !== JSON.stringify([0, 0, 0])) {
              violate('packet-pos-while-idle', frame, hand,
                'stored pos nonzero while not grabbing', frameContext(hand));
            }
          } else if (stored.enabled !== true) {
            violate('packet-enabled-while-engaged', frame, hand,
              'stored enabled=false while grabbing', frameContext(hand));
          }
        }
        // --- Trigger pin (stored side; vr-button set only — panel grabs
        // must NOT neutralize per s14d). Skipped for stale disconnected data.
        const vrButtons = manager._uiButtonInteractions.size > 0;
        const pin = effTriggerPinned(hand) || vrButtons || edActive
          || manager.controllerInputSuppressed === true;
        if (pin && !stale && stored.trigger !== 0.5) {
          violate('trigger-pin', frame, hand,
            `trigger ${stored.trigger} !== 0.5 while pinned ` +
            `(clutch=${effTriggerPinned(hand)} vrButtons=${vrButtons} ` +
            `ed=${edActive} suppressed=${manager.controllerInputSuppressed})`,
            frameContext(hand));
        }
      }

      // --- Wire packets for this hand (pre/post tolerance covers the
      // one-tick batch staleness of the sibling hand's segment). Segments of
      // an object3D-missing hand are stale by design (its tick cannot sample),
      // so only finiteness/type/range are asserted for those.
      const staleSegment = !inst.el.object3D;
      for (const m of seqFrames) {
        const seg = m[hand];
        if (!seg) continue;
        if (!isFinitePacket(seg)) {
          violate('wire-finite', frame, hand, 'NaN/Infinity in wire packet', {});
        }
        if (typeof seg.enabled !== 'boolean') {
          violate('wire-enabled-type', frame, hand, 'wire enabled is not a boolean', {});
        }
        if (staleSegment) {
          if (typeof seg.trigger !== 'number' || !Number.isFinite(seg.trigger)) {
            violate('wire-trigger-range', frame, hand, 'stale wire trigger not finite', {});
          }
          continue;
        }
        // Editor boundary neutrals are asserted neutral in the wrapper;
        // skip the transition-sensitive checks for them here.
        if (boundarySeqs.has(m.sequence)) continue;
        // While the editor is open the neutral regime owns the enabled bit
        // (asserted neutral by the suspension check above): the logical
        // latch may stay engaged while stored/wire packets are neutral, so
        // the pre/post match cannot apply. Pin + range checks below still run.
        if (!edActive && !wireGrace && !midFrameNeutral
          && seg.enabled !== preGrab[hand] && seg.enabled !== inst.isGrabbing) {
          violate('wire-enabled-while-idle', frame, hand,
            `wire enabled=${seg.enabled} matches neither pre nor post grabbing state`,
            { seg, ...frameContext(hand) });
        }
        const vrButtons = manager._uiButtonInteractions.size > 0;
        const pin = effTriggerPinned(hand) || vrButtons || edActive
          || manager.controllerInputSuppressed === true;
        // One-frame grace when the pin newly activated: the sibling tick's
        // batched segment still carries pre-pin data by design.
        if (pin && pinPrev[hand] && seg.trigger !== 0.5) {
          violate('wire-trigger-pin', frame, hand,
            `wire trigger ${seg.trigger} !== 0.5 while pinned`,
            { seg, ...frameContext(hand) });
        }
        if (typeof seg.trigger !== 'number' || !Number.isFinite(seg.trigger)
          || seg.trigger < 0 || seg.trigger > 1) {
          violate('wire-trigger-range', frame, hand,
            `wire trigger out of [0,1]: ${String(seg.trigger)}`, {});
        }
        if (typeof seg.joystickX !== 'number' || !Number.isFinite(seg.joystickX)
          || seg.joystickX < -1 || seg.joystickX > 1) {
          violate('wire-joystick-range', frame, hand,
            `wire joystickX out of [-1,1]: ${String(seg.joystickX)}`, {});
        }
      }

      // --- Malformed-input expectation for this hand.
      if (malformedArmed && malformedArmed.hand === hand && malformedArmed.expectNoEngage
        && inst.isGrabbing === true) {
        violate('malformed-engage', frame, hand,
          `malformed ${malformedArmed.label} via ${malformedArmed.target} caused an engage`, {});
      }
    }
  }

  phys.right.phase = 'release';
  phys.right.t = 10;
  phys.left.phase = 'release';
  phys.left.t = 30;
  // Previous-state trackers for transition-only fresh-latch arming.
  let prevSockConn = manager.isConnected;
  const prevCtrlConn = { right: true, left: true };
  const prevObj = { right: true, left: true };
  const lastDir = { right: null, left: null }; // last edge direction per hand
  const edgeCursor = { right: 0, left: 0 }; // consumed prefix of __edgeSeq
  // Poll-level attribution for the continuity gate: a gamepad override or
  // missing gamepad in the previous frame changes what the resolver sampled
  // (NaN/neutral clamps) even when harness phys is unchanged.
  let prevMalformed = false;
  const prevGamepad = { right: true, left: true };

  for (let frame = 0; frame < FRAMES_PER_RUN; frame += 1) {
    currentFrame = frame;
    frameRef.n = frame;
    nowMs += DT_MS;
    if (frame % 15 === 0) fireTimers();
    settingsSent = false;
    midFrameNeutral = false;

    // Pre-frame snapshots (fields = what the resolver actually samples).
    const preGrab = { right: right.isGrabbing, left: left.isGrabbing };
    const evPre = {
      right: engageValueFor(fieldsOf(right), effEngageInput('right')),
      left: engageValueFor(fieldsOf(left), effEngageInput('left')),
    };
    const pinPrev = { right: pinActiveFor('right'), left: pinActiveFor('left') };
    // Fresh-latch clearing: the engage input physically read low.
    for (const hand of ['right', 'left']) {
      if (evPre[hand] <= 0.4) needFresh[hand] = false;
      needFreshAtStart[hand] = needFresh[hand];
    }
    const mapLogBefore = mappingLog.length;
    const busBefore = bus.length;
    const wasEdActive = edActive;
    // UI neutralization membership at frame start: the continuity gate
    // compares manager-neutralized values, so a mid-frame UI begin/end
    // legitimately moves the stored trigger with unchanged phys inputs.
    const uiSizePre = manager._uiButtonInteractions.size;

    // Events (system-level) + continuous physical evolution. Settings frames
    // stay physically quiet so the continuity attribution is exact.
    if (scripted) {
      await scriptedEvents(frame);
      if (!settingsSent && frame < 5700) {
        evolvePhysical('right');
        evolvePhysical('left');
      }
    } else if (randomEvents() !== 'quiet') {
      evolvePhysical('right');
      evolvePhysical('left');
    }
    if (pendingConnect) await pendingConnect;

    // Editor-open A-press holds ride the phys program (genuine cycles).
    for (const hand of ['right', 'left']) {
      if (edPress[hand] > 0 && phys[hand].object3D) {
        phys[hand].buttonA = true;
        edPress[hand] -= 1;
      }
    }

    // UI-suppression starts arm the latch for clutch-engage hands.
    const activeNow = manager.hasActiveUiButtonInteraction();
    if (activeNow && !uiWasActive) {
      for (const hand of ['right', 'left']) {
        if (effEngageInput(hand) === 'trigger') needFresh[hand] = true;
      }
    }
    uiWasActive = activeNow;

    // Physical inputs through the real event handlers.
    applyPhysical('right');
    applyPhysical('left');

    // Loss-path TRANSITIONS arm the fresh latch (continuous states do not
    // re-arm: a release during an outage must still clear the latch).
    const sockNow = manager.isConnected;
    if (prevSockConn && !sockNow) {
      needFresh.right = true;
      needFresh.left = true;
    }
    // One-frame wire grace on regain: the first tickBoth after false->true
    // emits one frame carrying the sibling hand's pre-outage stale segment
    // (self-heals in the same tickBoth when the sibling tick refreshes).
    const wireGrace = !prevSockConn && sockNow;
    prevSockConn = sockNow;
    for (const hand of ['right', 'left']) {
      const ctrlNow = phys[hand].connected;
      if (prevCtrlConn[hand] && !ctrlNow) needFresh[hand] = true;
      prevCtrlConn[hand] = ctrlNow;
      const objNow = !!hands[hand].el.object3D;
      if (prevObj[hand] && !objNow) needFresh[hand] = true;
      prevObj[hand] = objNow;
    }

    definition.tick.call(right);
    definition.tick.call(left);
    right.__gamepadOverride = null;
    left.__gamepadOverride = null;

    // Editor deactivation arms the latch for the next frames.
    if (edWasActiveShadow && !edActive) {
      needFresh.right = true;
      needFresh.left = true;
    }
    edWasActiveShadow = edActive;

    checkFrame(frame, preGrab, evPre, pinPrev, busBefore, wasEdActive, wireGrace);

    // Mapping-change continuity + fresh-latch arming.
    for (let i = mapLogBefore; i < mappingLog.length; i += 1) {
      const entry = mappingLog[i];
      needFresh[entry.hand] = true;
      const post = manager.controllerData[entry.hand]
        ? manager.controllerData[entry.hand].trigger : undefined;
      // Skip when poll-level inputs changed under a quiet phys frame
      // (gamepad override/missing disturbs the resolver signature gate),
      // when UI neutralization membership changed mid-frame (the
      // manager pin, not the mapping change, moved the stored value),
      // and when the resolver continuity signature moved between arming
      // and sampling: any real input motion — including stick motion for
      // stick-mapped gripper maps (R1) — legitimately releases the hold so
      // the new mapping's synthesis applies.
      const gpClean = prevGamepad[entry.hand] && phys[entry.hand].gamepad && !prevMalformed;
      const uiStable = uiSizePre === manager._uiButtonInteractions.size;
      let sigStable = false;
      try {
        sigStable = !!entry.preFields
          && sameSig(gripperSigOf(fieldsOf(hands[entry.hand])), gripperSigOf(entry.preFields));
      } catch (_) {
        sigStable = false;
      }
      if (!wasEdActive && !edActive && gpClean && uiStable && sigStable
        && typeof entry.preTrigger === 'number' && typeof post === 'number') {
        if (entry.afterBindings.trigger === 'engage') {
          if (post !== 0.5) {
            violate('continuity-clutch-pin', frame, entry.hand,
              `switch ${entry.before}->${entry.after}: trigger pin must win over the hold (got ${post})`,
              { pre: entry.preTrigger, post });
          } else if (entry.preTrigger !== 0.5) {
            pinSnaps.push({ frame, hand: entry.hand, pre: entry.preTrigger });
          }
        } else if (Math.abs(post - entry.preTrigger) > 1e-9) {
          violate('continuity-gripper-step', frame, entry.hand,
            `switch ${entry.before}->${entry.after} stepped trigger ` +
            `${entry.preTrigger}->${post} with unchanged inputs`,
            { pre: entry.preTrigger, post });
        }
      }
    }

    stats.frames += 1;
    prevMalformed = malformedArmed !== null;
    prevGamepad.right = phys.right.gamepad;
    prevGamepad.left = phys.left.gamepad;
    malformedArmed = null;
  }

  manager.setMappingEditorActive = nativeEd;

  console.log(`${name}: frames=${stats.frames} violations=${violations.length} seed=${seed} ` +
    `schemes=${stats.schemeChanges} edges=${stats.edges} releases=${stats.releases} ` +
    `resetFrames=${stats.resetFrames} malformed=${stats.malformed} ui=${stats.uiToggles} ` +
    `ed=${stats.edToggles} connflaps=${stats.connFlaps} pinSnaps=${pinSnaps.length}`);
  for (const snap of pinSnaps.slice(0, 5)) {
    console.log(`  pin-snap note: frame=${snap.frame} hand=${snap.hand} pre=${snap.pre} -> 0.5`);
  }
  return { violations, stats };
}

async function main() {
  const runs = [
    { name: 'replay/scripted', seed: 1337, scripted: true },
    { name: 'replay/random-a', seed: 20260917, scripted: false },
    { name: 'replay/random-b', seed: 987654321, scripted: false },
  ];
  let allViolations = [];
  for (const run of runs) {
    const { violations } = await runReplay(run);
    allViolations = allViolations.concat(violations);
    console.log(`ok - ${run.name} (seed ${run.seed}) frames=${FRAMES_PER_RUN} violations=${violations.length}`);
  }
  if (allViolations.length > 0) {
    console.error(`B7 replay stress: FAILED with ${allViolations.length} violation(s)`);
    const byCheck = {};
    const firstByCheck = {};
    for (const v of allViolations) {
      byCheck[v.check] = (byCheck[v.check] || 0) + 1;
      if (!firstByCheck[v.check]) firstByCheck[v.check] = v;
    }
    console.error(`  by check: ${JSON.stringify(byCheck)}`);
    for (const [check, v] of Object.entries(firstByCheck)) {
      console.error(`  first ${check}: run=${v.run} seed=${v.seed} frame=${v.frame} hand=${v.hand}`);
      console.error(`    message: ${v.msg}`);
      if (v.extra) console.error(`    context: ${JSON.stringify(v.extra)}`);
    }
    if (allViolations.length <= 20) {
      for (const v of allViolations) {
        console.error(`  all: ${v.check} run=${v.run} frame=${v.frame} hand=${v.hand} msg=${v.msg}`);
        if (v.extra) console.error(`    ctx: ${JSON.stringify(v.extra)}`);
      }
    }
    process.exit(1);
  }
  console.log('B7 replay stress: all 3 runs passed ' +
    `(3x${FRAMES_PER_RUN} frames at 30 Hz, scripted + 2 seeded-random)`);
}

main().then(
  () => {},
  (error) => { console.error(error); console.error('B7 replay stress: FAILED'); process.exit(1); },
);
