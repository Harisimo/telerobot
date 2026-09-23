/* B7 grip-analog probe: diagnostic-only verification (no hardware).
 *
 * Loads the REAL src/telerobot/web_ui/js/bindings.js and
 * js/components/controller-axes.js in a Node vm with THREE/A-Frame stubs,
 * instantiates the component via its REAL init, and drives
 * pollGamepadInputs with fractional buttons[1].value readings.
 *
 * Production default is SILENT (GRIP_PROBE_ENABLED = false, no logs); the
 * probe is enabled here through the explicit runtime opt-in
 * (window.__telerobotGripProbeEnabled === true), evaluated at init/poll
 * alongside the constant.
 *
 * Asserts:
 *  0. The production default is silent (no logs, no window snapshot
 *     namespace), but every live poll still reads buttons[1].value into
 *     gripAnalogValue and feeds the resolver; only the probe
 *     diagnostics/min-max/emit are gated — while the boolean grip
 *     path still works.
 *  1. With the opt-in, the probe tracks min/cur/max across fractional grip values.
 *  2. The production boolean grip path is unchanged (gripPressed is set
 *     only by grip events, never by the analog value; the resolver engage
 *     still follows the boolean).
 *  3. Emissions are change-keyed (epsilon ~0.02) plus a 1 Hz heartbeat,
 *     never per-frame.
 *  4. window.__telerobotGripProbe.<hand>() exposes the read-only snapshot.
 *
 * Run: node tests/test_b7_grip_probe.js
 */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

class V {
  constructor(x = 0, y = 0, z = 0) { this.x = x; this.y = y; this.z = z; }
  set(x, y, z) { this.x = x; this.y = y; this.z = z; return this; }
  copy(v) { this.x = v.x; this.y = v.y; this.z = v.z; return this; }
  clone() { return new V(this.x, this.y, this.z); }
  add(v) { this.x += v.x; this.y += v.y; this.z += v.z; return this; }
  sub(v) { this.x -= v.x; this.y -= v.y; this.z -= v.z; return this; }
  applyQuaternion() { return this; }
}
class Q {
  constructor(x = 0, y = 0, z = 0, w = 1) { this.x = x; this.y = y; this.z = z; this.w = w; }
  copy(q) { this.x = q.x; this.y = q.y; this.z = q.z; this.w = q.w; return this; }
  clone() { return new Q(this.x, this.y, this.z, this.w); }
  invert() { this.x *= -1; this.y *= -1; this.z *= -1; return this; }
}
class E {
  constructor(x = 0, y = 0, z = 0) { this.x = x; this.y = y; this.z = z; }
  copy(v) { this.x = v.x; this.y = v.y; this.z = v.z; return this; }
}

let nowMs = 100000;
let probeDebugs = 0;
const outerDebug = console.debug;
console.debug = (...args) => {
  try {
    if (args.some((a) => typeof a === 'string' && a.indexOf('[telerobot][grip-probe]') !== -1)) {
      probeDebugs += 1;
    }
  } catch (_) { /* counting must never break logging */ }
  return outerDebug(...args);
};

const windowListeners = new Map();
const window = {
  addEventListener: (name, callback) => {
    const callbacks = windowListeners.get(name) || [];
    callbacks.push(callback);
    windowListeners.set(name, callbacks);
  },
  removeEventListener: (name, callback) => {
    const callbacks = windowListeners.get(name) || [];
    windowListeners.set(name, callbacks.filter((item) => item !== callback));
  },
};
const document = {
  createElement: () => ({ setAttribute: () => {}, appendChild: () => {} }),
};

const componentDefinitions = {};
const context = vm.createContext({
  AFRAME: {
    utils: { throttleTick: (fn) => fn },
    registerComponent: (name, definition) => { componentDefinitions[name] = definition; },
  },
  window,
  document,
  performance: { now: () => nowMs },
  THREE: { Vector3: V, Quaternion: Q, Euler: E },
  console,
});

vm.runInContext(fs.readFileSync('src/telerobot/web_ui/js/bindings.js', 'utf8'), context,
  { filename: 'bindings.js' });
vm.runInContext(fs.readFileSync('src/telerobot/web_ui/js/components/controller-axes.js', 'utf8'), context,
  { filename: 'controller-axes.js' });

const definition = componentDefinitions['controller-axes'];
assert.ok(definition, 'controller-axes registers');
// The whole probe is gated behind one top-of-file constant (production
// default SILENT) plus the explicit runtime opt-in for harnesses/sweeps;
// the test documents the gate explicitly.
assert.equal(vm.runInContext('typeof GRIP_PROBE_ENABLED', context), 'boolean');
assert.equal(vm.runInContext('GRIP_PROBE_ENABLED', context), false,
  'production default stays silent');
assert.equal(vm.runInContext('typeof isGripProbeEnabled', context), 'function',
  'the init/poll gate helper exists');

// ---- Controllable fake gamepad (fractional buttons[1].value) ----
let gripAnalog = 0;
let gripButtonPressed = false;
let gamepadAvailable = true;
function gamepadButtons() {
  const btn = (pressed, value) => ({ pressed: !!pressed, touched: false, value });
  return [
    btn(false, 0),
    btn(gripButtonPressed, gripAnalog),
    btn(false, 0),
    btn(false, 0),
    btn(false, false ? 1 : 0),
    btn(false, 0),
  ];
}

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
  el.components['controller-axes'] = inst;
  el.components['tracked-controls'] = {
    get gamepad() {
      return gamepadAvailable ? { buttons: gamepadButtons() } : null;
    },
  };
  definition.init.call(inst);
  definition.onControllerConnected.call(inst);
  return inst;
}

function poll(inst) {
  definition.pollGamepadInputs.call(inst);
}

function main() {
  // ---- 0. default silence: no opt-in, no logs, no namespace ----
  // Runs FIRST so the window snapshot namespace must not exist yet.
  // Silence covers ONLY the probe diagnostics: the production
  // gripAnalogValue feed still tracks buttons[1].value on every poll
  // (exactly like the trigger path), so the resolver source never starves.
  assert.equal(window.__telerobotGripProbeEnabled, undefined, 'opt-in starts unset');
  assert.equal(window.__telerobotGripProbe, undefined, 'no snapshot namespace while silent');
  {
    const silent = makeInstance('left');
    assert.equal(window.__telerobotGripProbe, undefined,
      'init without the opt-in exposes no snapshot namespace');
    probeDebugs = 0;
    for (const value of [0, 0.4, 0.9, 1, 0.2]) {
      gripAnalog = value;
      gripButtonPressed = value > 0.5;
      nowMs += 16;
      poll(silent);
      assert.equal(silent.gripAnalogValue, value,
        `production feed tracks buttons[1].value while silent (${value})`);
    }
    assert.equal(probeDebugs, 0, 'silent polls emit zero probe logs');
    assert.equal(window.__telerobotGripProbe, undefined,
      'polling without the opt-in exposes no snapshot namespace');
    assert.equal(silent.getGripProbeSnapshot().changes, 0,
      'silent polls record no probe changes');
    // Component feed WITHOUT the probe: the polled squeeze reaches the
    // wire through the REAL _sampleControlBindings path under a
    // grip-analog map, with zero diagnostics.
    const silentGripMap = {
      grip: 'gripper_analog', trigger: 'none',
      face_primary: 'engage', face_secondary: 'none',
      thumbstick_y: 'none', thumbstick_x: 'none',
    };
    definition._sampleControlBindings.call(silent); // arm the resolver baseline
    const setSilent = silent.controlResolver.setConfig({ scheme: 'Custom', bindings: silentGripMap });
    assert.equal(setSilent.changed, true, 'Standard -> grip-analog map is a mapping change');
    gripAnalog = 0.63;
    gripButtonPressed = true;
    nowMs += 16;
    poll(silent);
    assert.equal(silent.gripAnalogValue, 0.63, 'silent feed carries 0.63');
    let silentOut = definition._sampleControlBindings.call(silent);
    assert.equal(silentOut.trigger, 0.63, 'silent squeeze 0.63 reaches the wire');
    assert.equal(silentOut.enabled, false, 'squeeze never engages (face clutch released)');
    gripAnalog = 0;
    gripButtonPressed = false;
    nowMs += 16;
    poll(silent);
    silentOut = definition._sampleControlBindings.call(silent);
    assert.equal(silentOut.trigger, 0.0, 'released squeeze reads 0.0 (not 0.5)');
    assert.equal(probeDebugs, 0, 'wire feed while silent emits zero probe logs');
    assert.equal(window.__telerobotGripProbe, undefined,
      'wire feed without the opt-in exposes no snapshot namespace');
    // The production boolean path works identically while silent.
    definition.onGripDown.call(silent);
    assert.equal(silent.gripPressed, true, 'grip events still set the boolean while silent');
    poll(silent);
    assert.equal(silent.gripPressed, true, 'silent polls never clear the event boolean');
    definition.onGripUp.call(silent);
    assert.equal(silent.gripPressed, false, 'grip release still clears the boolean while silent');
  }

  // ---- opt-in for the harness: the remaining sections run with the probe
  // enabled exactly as a sweep check would enable it.
  window.__telerobotGripProbeEnabled = true;
  assert.equal(vm.runInContext('isGripProbeEnabled()', context), true,
    'the runtime opt-in enables the probe alongside the constant');

  const right = makeInstance('right');

  // ---- 1. min/cur/max track fractional values ----
  probeDebugs = 0;
  const sweep = [0, 0.15, 0.5, 0.9, 1, 0.3];
  for (const value of sweep) {
    gripAnalog = value;
    gripButtonPressed = value > 0.5;
    nowMs += 16;
    poll(right);
    assert.equal(right.gripAnalogValue, value, `analog mirrors buttons[1].value (${value})`);
    assert.equal(right.getGripProbeSnapshot().cur, value, `snapshot cur tracks (${value})`);
  }
  const snapshot = right.getGripProbeSnapshot();
  assert.equal(snapshot.min, 0, 'probe min tracks the sweep low');
  assert.equal(snapshot.max, 1, 'probe max tracks the sweep high');
  assert.equal(snapshot.hand, 'right', 'snapshot carries the hand');

  // ---- 2. boolean production path unchanged ----
  assert.equal(right.gripPressed, false,
    'analog polls (even value=1/pressed=true at button level) never set gripPressed');
  definition.onGripDown.call(right);
  assert.equal(right.gripPressed, true, 'grip events still set the boolean');
  gripAnalog = 0;
  gripButtonPressed = false;
  poll(right);
  assert.equal(right.gripPressed, true, 'a zero analog read does not clear the event boolean');
  assert.equal(right.getGripProbeSnapshot().pressed, true, 'snapshot pressed follows the boolean');
  definition.onGripUp.call(right);
  assert.equal(right.gripPressed, false, 'grip release still clears the boolean');
  // Resolver engage still follows the boolean, not the analog value.
  gripAnalog = 1;
  gripButtonPressed = true;
  poll(right);
  let out = definition._sampleControlBindings.call(right);
  assert.equal(out.enabled, false, 'analog 1 with boolean released cannot engage (fresh latch)');
  definition.onGripDown.call(right);
  out = definition._sampleControlBindings.call(right);
  assert.equal(out.enabled, true, 'boolean grip press still engages on Standard');
  definition.onGripUp.call(right);
  gripAnalog = 0;
  gripButtonPressed = false;
  poll(right);

  // ---- 3. emissions are change-keyed + heartbeat, never per-frame ----
  probeDebugs = 0;
  gripAnalog = 0.5;
  gripButtonPressed = false;
  poll(right); // first read at this value: one emission
  const afterFirst = probeDebugs;
  assert.ok(afterFirst <= 1, `first read emits at most once (got ${afterFirst})`);
  for (let i = 0; i < 120; i += 1) {
    poll(right); // frozen clock: no heartbeat; same value: no change
  }
  assert.equal(probeDebugs, afterFirst, '120 identical polls with frozen clock emit nothing (no per-frame spam)');
  gripAnalog = 0.505; // sub-epsilon drift
  poll(right);
  assert.equal(probeDebugs, afterFirst, 'sub-epsilon drift emits nothing');
  gripAnalog = 0.56; // epsilon breach (>= 0.02 from 0.5)
  poll(right);
  assert.equal(probeDebugs, afterFirst + 1, 'meaningful change emits exactly once');
  nowMs += 1500; // heartbeat window passes with a static value
  poll(right);
  assert.equal(probeDebugs, afterFirst + 2, 'heartbeat emits once per second while static');
  poll(right);
  assert.equal(probeDebugs, afterFirst + 2, 'heartbeat does not repeat within the window');

  // ---- 4. window snapshot helper ----
  assert.ok(window.__telerobotGripProbe, 'window probe namespace is exposed');
  assert.equal(typeof window.__telerobotGripProbe.right, 'function', 'per-hand snapshot helper exists');
  const viaWindow = window.__telerobotGripProbe.right();
  assert.deepEqual(viaWindow, right.getGripProbeSnapshot(), 'window helper returns the live snapshot');

  // ---- 5. real analog-grip plumbing: poll -> resolver wire ----
  // With grip holding gripper_analog, the polled buttons[1].value reaches
  // the wire trigger uncoerced through the REAL _sampleControlBindings path.
  const gripMap = {
    grip: 'gripper_analog', trigger: 'none',
    face_primary: 'engage', face_secondary: 'none',
    thumbstick_y: 'none', thumbstick_x: 'none',
  };
  const setGrip = right.controlResolver.setConfig({ scheme: 'Custom', bindings: gripMap });
  assert.equal(setGrip.changed, true, 'Standard -> grip-analog map is a mapping change');
  assert.equal(right.controlResolver.isFallbackActive(), false, 'grip-analog map is valid (no fallback)');
  for (const value of [0, 0.25, 0.5, 0.75, 1]) {
    gripAnalog = value;
    gripButtonPressed = value > 0.5;
    nowMs += 16;
    poll(right);
    out = definition._sampleControlBindings.call(right);
    assert.equal(out.trigger, value, `polled squeeze ${value} reaches the wire`);
    assert.equal(out.enabled, false, 'squeeze never engages (face clutch released)');
  }
  // Clutch counter-case: back on Standard (grip=engage, trigger=analog) the
  // same squeeze value has zero effect on the wire.
  right.controlResolver.setConfig({ scheme: 'Standard', bindings: undefined });
  gripAnalog = 0.75;
  gripButtonPressed = true;
  nowMs += 16;
  poll(right);
  definition.onTriggerChanged.call(right, { detail: { value: 0.4 } });
  assert.equal(right._resolvedTrigger, 0.4, 'Standard wire follows the trigger holder, not the squeeze');
  out = definition._sampleControlBindings.call(right);
  assert.equal(out.trigger, 0.4, 'resample confirms no squeeze leak under the clutch');
  assert.equal(out.enabled, false, 'squeeze alone cannot engage the boolean clutch');

  console.log('B7 grip-probe checks passed');
}

try {
  main();
} catch (error) {
  console.error(error);
  process.exit(1);
}
