/* B6.2 browser production-path test: pivot correction on absolute poses.
 *
 * Maps to task Steps 5/12: drives the REAL controller-axes.js onGripDown +
 * tick() with accurate THREE stubs and the REAL websocket-manager.js
 * effective-state helper, capturing updateControllerData packets.
 *
 * Convention under test: currentPivot = p + R*r, referencePivot = p0 + R0*r,
 * deltaWorld = currentPivot - referencePivot, then the existing grab-yaw
 * transform. OFF (or invalid offset) is the exact original baseline path.
 *
 * Tolerance rationale: the ON residual cancels analytically to zero, so the
 * only error source is double-precision quaternion/vector round-trip noise
 * (~1e-12 or below). 1e-6 keeps 3+ orders of margin while staying 4 orders
 * below anything teleop-relevant (mm scale; the 5 cm HOME tolerance).
 */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

// ---- Accurate minimal THREE stubs (no custom quaternion math in prod) ----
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
const axisQuat = (axis, deg) => new Q().setFromAxisAngle(axis, (deg * Math.PI) / 180);
const norm3 = (v) => Math.hypot(v[0], v[1], v[2]);

// ---- Shared vm context: REAL manager + REAL controller-axes ----
const events = [];
const sandboxWindow = {
  location: { origin: 'https://localhost' },
  addEventListener: () => {},
  removeEventListener: () => {},
  dispatchEvent: (event) => events.push(event),
};
const context = vm.createContext({
  window: sandboxWindow,
  WebSocket: class WebSocket {},
  performance: { now: () => 0 },
  setInterval: () => 0,
  clearInterval: () => {},
  setTimeout: () => 0,
  clearTimeout: () => {},
  CustomEvent: class CustomEvent { constructor(type, init) { this.type = type; this.detail = init && init.detail; } },
  URL,
  console,
  document: { createElement: () => ({ setAttribute: () => {}, appendChild: () => {} }) },
  THREE: {
    Vector3: V, Quaternion: Q, Euler: E,
    MathUtils: { radToDeg: (v) => (v * 180) / Math.PI },
  },
  AFRAME: {
    utils: { throttleTick: (fn) => fn },
    registerComponent: (name, definition) => { context.componentDefinitions[name] = definition; },
  },
  componentDefinitions: {},
});
vm.runInContext(fs.readFileSync('src/telerobot/web_ui/js/websocket-manager.js', 'utf8'), context,
  { filename: 'websocket-manager.js' });
vm.runInContext(fs.readFileSync('src/telerobot/web_ui/js/components/controller-axes.js', 'utf8'), context,
  { filename: 'controller-axes.js' });

const manager = context.window.webSocketManager;
assert.ok(manager && typeof manager.getEffectiveWristPivotConfig === 'function',
  'real manager exposes getEffectiveWristPivotConfig');
manager.connectionStatus = 'connected';
manager.socket = { readyState: 1, sent: [], send(payload) { this.sent.push(JSON.parse(payload)); } };
const definition = context.componentDefinitions['controller-axes'];
assert.ok(definition, 'controller-axes registers');

const captured = [];
const nativeUpdate = manager.updateControllerData.bind(manager);
manager.updateControllerData = (hand, pos, rot, joystickX, enabled, extra) => {
  captured.push({ hand, pos: pos.slice(), rot: rot.slice(), enabled });
  return nativeUpdate(hand, pos, rot, joystickX, enabled, extra);
};
manager.sendControllerData = () => {};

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
    grabPivotConfigKey: null,
    grabYawAngle: 0,
    grabYawQuaternion: new Q(),
    controllerTracked: true,
    joystickX: 0,
    triggerValue: 0.5,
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
    handleThumbstickReset: () => {},
  });
}

function setPose(inst, p, q) {
  inst.el.object3D.position.copy(new V(p[0], p[1], p[2]));
  inst.el.object3D.quaternion.copy(new Q(q.x, q.y, q.z, q.w));
}

const R_OFFSET = [0.04034219540944091, 0.029025054499154337, 0.048143076797351375];
const PIVOT_C = [0.31, 1.2, -0.45];
const rotOf = (q) => new Q(q[0], q[1], q[2], q[3]);
const applyQ = (q, v) => {
  const out = new V(v[0], v[1], v[2]);
  out.applyQuaternion(rotOf(q));
  return [out.x, out.y, out.z];
};
const quatOf = (q) => [q.x, q.y, q.z, q.w];
// p_i = c - R_i r keeps the anatomical pivot fixed while the wrist rotates.
const fixedPivotPos = (Rq, c = PIVOT_C) => {
  const Rr = applyQ(quatOf(Rq), R_OFFSET);
  return [c[0] - Rr[0], c[1] - Rr[1], c[2] - Rr[2]];
};
const WRIST_SPIN = [
  axisQuat(new V(0, 0, 1), 60), axisQuat(new V(0, 0, 1), -60),
  axisQuat(new V(1, 0, 0), 45), axisQuat(new V(0, 1, 0), 30),
  axisQuat(new V(1, 0, 0), 30).multiply(axisQuat(new V(0, 0, 1), 30)),
];

function configureBrowser({ compensation, calibrations }) {
  manager.runtimeSettings = compensation === 'On'
    ? { wrist_pivot_compensation: 'On' } : { wrist_pivot_compensation: 'Off' };
  manager.wristPivotCalibrations = calibrations || {};
}

function grabAndSpin({ hand = 'right', yawDeg = 0, compensation = 'On', calibrations = null }) {
  configureBrowser({ compensation, calibrations });
  captured.length = 0;
  const inst = makeInstance(hand);
  const refQ = yQuat(yawDeg);
  setPose(inst, fixedPivotPos(refQ), refQ);
  definition.onGripDown.call(inst);
  const positions = [];
  for (const spin of WRIST_SPIN) {
    const Rq = yQuat(yawDeg).multiply(spin);
    setPose(inst, fixedPivotPos(Rq), Rq);
    definition.tick.call(inst);
    positions.push(captured.at(-1).pos.slice());
  }
  return { inst, positions };
}

// ---- Step 5a: fixed-pivot sweep, ON residual ~0 across yaw; OFF non-zero ----
for (const yaw of [0, 45, -45, 90, -90]) {
  const { positions } = grabAndSpin({
    yawDeg: yaw, compensation: 'On', calibrations: { right: { offset_m: R_OFFSET.slice() } },
  });
  const worst = Math.max(...positions.map(norm3));
  assert.ok(worst < 1e-6, `ON yaw ${yaw}: residual ${worst} < 1e-6 m`);
}
{
  const { positions } = grabAndSpin({ yawDeg: 0, compensation: 'Off', calibrations: {} });
  const worst = Math.max(...positions.map(norm3));
  assert.ok(worst > 0.02, `OFF sweep must be clearly non-zero, got ${worst}`);
}

// ---- Step 5b: real translation d with fixed orientation -> pos = Y^-1 d ----
for (const yaw of [0, 45, -45, 90]) {
  configureBrowser({ compensation: 'On', calibrations: { right: { offset_m: R_OFFSET.slice() } } });
  captured.length = 0;
  const inst = makeInstance('right');
  const refQ = yQuat(yaw);
  const p0 = fixedPivotPos(refQ);
  setPose(inst, p0, refQ);
  definition.onGripDown.call(inst);
  const d = [0.05, -0.03, 0.02];
  setPose(inst, [p0[0] + d[0], p0[1] + d[1], p0[2] + d[2]], refQ);
  definition.tick.call(inst);
  const got = captured.at(-1).pos;
  const inv = yQuat(yaw).invert();
  const expected = new V(d[0], d[1], d[2]);
  expected.applyQuaternion(inv);
  const err = norm3([got[0] - expected.x, got[1] - expected.y, got[2] - expected.z]);
  assert.ok(err < 1e-6, `yaw ${yaw}: translated pos matches Y^-1 d (err ${err})`);
}

// ---- Step 12: legacy semantics fixture could NOT catch this bug ----
{
  // OLD (buggy) semantics: Y^-1(p_i - p_0) + (R_i - R_0) r applied to an
  // already grab-relative delta. At non-zero grab yaw it leaves residue.
  for (const yaw of [45, -45, 90, -90]) {
    const Y = yQuat(yaw);
    const Yinv = yQuat(yaw).invert();
    const p0 = fixedPivotPos(Y);
    const R0r = applyQ(quatOf(Y), R_OFFSET);
    let worst = 0;
    for (const spin of WRIST_SPIN) {
      const Rq = yQuat(yaw).multiply(spin);
      const pi = fixedPivotPos(Rq);
      const dp = [pi[0] - p0[0], pi[1] - p0[1], pi[2] - p0[2]];
      const world = new V(dp[0], dp[1], dp[2]);
      world.applyQuaternion(Yinv);
      const RiR0r = applyQ(quatOf(Rq), R_OFFSET).map((v, k) => v - R0r[k]);
      const legacy = [world.x + RiR0r[0], world.y + RiR0r[1], world.z + RiR0r[2]];
      worst = Math.max(worst, norm3(legacy));
    }
    assert.ok(worst > 0.02, `legacy fixture yaw ${yaw} residue ${worst} is clearly non-zero`);
  }
}

// ---- Step 5c: effective-state gating ----
{
  // Off -> baseline (matches raw uncorrected delta).
  const off = grabAndSpin({ yawDeg: 45, compensation: 'Off', calibrations: { right: { offset_m: R_OFFSET.slice() } } });
  assert.ok(Math.max(...off.positions.map(norm3)) > 0.02, 'Off ignores calibration');
  // On without calibration -> baseline.
  const noCal = grabAndSpin({ yawDeg: 45, compensation: 'On', calibrations: {} });
  assert.deepEqual(noCal.positions, off.positions, 'On without calibration is baseline');
  // On with valid calibration -> corrected.
  const on = grabAndSpin({
    yawDeg: 45, compensation: 'On', calibrations: { right: { offset_m: R_OFFSET.slice() } },
  });
  assert.ok(Math.max(...on.positions.map(norm3)) < 1e-6, 'On with valid calibration corrects');
  // Malformed / NaN / Inf / non-number -> baseline, never blocks teleop.
  for (const bad of [
    { offset_m: [R_OFFSET[0], NaN, R_OFFSET[2]] },
    { offset_m: [R_OFFSET[0], Infinity, R_OFFSET[2]] },
    { offset_m: [R_OFFSET[0], R_OFFSET[1]] },
    { offset_m: 'not-an-array' },
    {},
  ]) {
    const trial = grabAndSpin({ yawDeg: 45, compensation: 'On', calibrations: { right: bad } });
    assert.deepEqual(trial.positions, off.positions, `malformed offset is baseline: ${JSON.stringify(bad)}`);
  }
  // Per-hand: a left record must not affect the right hand.
  const cross = grabAndSpin({
    yawDeg: 45, compensation: 'On', calibrations: { left: { offset_m: R_OFFSET.slice() } },
  });
  assert.deepEqual(cross.positions, off.positions, 'left record does not leak into right hand');
  const leftOn = grabAndSpin({
    hand: 'left', yawDeg: 45, compensation: 'On', calibrations: { left: { offset_m: R_OFFSET.slice() } },
  });
  assert.ok(Math.max(...leftOn.positions.map(norm3)) < 1e-6, 'left hand uses its own record');
}

// ---- Step 5d: toggle / calibration-change re-latch mid-grab ----
{
  configureBrowser({ compensation: 'On', calibrations: { right: { offset_m: R_OFFSET.slice() } } });
  captured.length = 0;
  const inst = makeInstance('right');
  const refQ = yQuat(45);
  setPose(inst, fixedPivotPos(refQ), refQ);
  definition.onGripDown.call(inst);
  const moved = yQuat(45).multiply(axisQuat(new V(0, 0, 1), 30));
  setPose(inst, fixedPivotPos(moved).map((v, k) => v + [0.01, 0, 0][k]), moved);
  definition.tick.call(inst);
  assert.ok(norm3(captured.at(-1).pos) > 1e-9, 'pre-toggle frame carries motion');
  const assertExactZero = (pos, label) => {
    assert.ok(pos.length === 3 && pos.every((v) => v === 0),
      `${label}: first pos after change is exactly zero (got ${JSON.stringify(pos)})`);
  };
  // Each change below ALSO moves the pose in the same frame: without a
  // re-latch the packet would be non-zero, so an exact zero proves the
  // reference reset. (-0 compares equal here; JSON over the wire is 0.)
  let step = 0;
  const moveAndToggle = (poseFn, config, label) => {
    step += 1;
    const Rq = yQuat(45).multiply(axisQuat(new V(0, 1, 0), step * 7));
    const base = fixedPivotPos(Rq);
    setPose(inst, [base[0] + 0.01 * step, base[1], base[2]], Rq);
    configureBrowser(config);
    definition.tick.call(inst);
    assertExactZero(captured.at(-1).pos, label);
  };
  // Mode toggle mid-grab: first emitted pos is exactly zero, no jump.
  moveAndToggle(null, { compensation: 'Off', calibrations: { right: { offset_m: R_OFFSET.slice() } } },
    'mode toggle re-latches to exactly zero');
  // Offset replacement mid-grab re-latches as well.
  moveAndToggle(null, { compensation: 'On', calibrations: { right: { offset_m: R_OFFSET.slice() } } },
    're-enable re-latches to exactly zero');
  moveAndToggle(null, {
    compensation: 'On',
    calibrations: { right: { offset_m: [R_OFFSET[0] + 0.01, R_OFFSET[1], R_OFFSET[2]] } },
  }, 'offset change re-latches to exactly zero');
  // Clearing the calibration mid-grab also re-latches silently.
  moveAndToggle(null, { compensation: 'On', calibrations: {} },
    'calibration clear re-latches to exactly zero');
}

// ---- Step 5e: orientation packet unchanged ON vs OFF ----
{
  const runRot = (compensation) => {
    configureBrowser({ compensation, calibrations: { right: { offset_m: R_OFFSET.slice() } } });
    captured.length = 0;
    const inst = makeInstance('right');
    const refQ = yQuat(-45);
    setPose(inst, fixedPivotPos(refQ), refQ);
    definition.onGripDown.call(inst);
    const rots = [];
    for (const spin of WRIST_SPIN) {
      const Rq = yQuat(-45).multiply(spin);
      setPose(inst, fixedPivotPos(Rq), Rq);
      definition.tick.call(inst);
      rots.push(captured.at(-1).rot.slice());
    }
    return rots;
  };
  assert.deepEqual(runRot('On'), runRot('Off'), 'rot is the absolute quaternion in both modes');
}

console.log('B6.2 browser pivot production-path checks passed');
