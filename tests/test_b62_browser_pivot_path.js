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

function configureBrowser({ compensation, calibrations, arc = 'Off' }) {
  // Pass the tokens through verbatim: the manager normalizes (legacy "Full"
  // maps to "On", "Roll Only"/invalid maps to "Off") exactly like production.
  manager.runtimeSettings = { wrist_pivot_compensation: compensation, natural_wrist_arc: arc };
  manager.wristPivotCalibrations = calibrations || {};
}

function grabAndSpin({ hand = 'right', yawDeg = 0, compensation = 'On', calibrations = null, spins = null }) {
  configureBrowser({ compensation, calibrations });
  captured.length = 0;
  const inst = makeInstance(hand);
  const refQ = yQuat(yawDeg);
  setPose(inst, fixedPivotPos(refQ), refQ);
  definition.onGripDown.call(inst);
  const positions = [];
  for (const spin of (spins || WRIST_SPIN)) {
    const Rq = yQuat(yawDeg).multiply(spin);
    setPose(inst, fixedPivotPos(Rq), Rq);
    definition.tick.call(inst);
    positions.push(captured.at(-1).pos.slice());
  }
  return { inst, positions };
}

const helper = context.computeGrabDelta;
assert.ok(typeof helper === 'function', 'controller-axes exposes the pure computeGrabDelta helper');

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

// ---- Legacy alias: explicit "Full" is exactly "On" (the Full browser math) ----
{
  const full = grabAndSpin({
    yawDeg: 45, compensation: 'Full', calibrations: { right: { offset_m: R_OFFSET.slice() } },
  });
  const on = grabAndSpin({
    yawDeg: 45, compensation: 'On', calibrations: { right: { offset_m: R_OFFSET.slice() } },
  });
  assert.deepEqual(on.positions, full.positions, 'legacy "Full" is exactly On');
  assert.ok(Math.max(...full.positions.map(norm3)) < 1e-6, 'On residual ~0');
  // The backend alias contract is case-insensitive: lowercase "full" takes
  // the same On path through the controller-axes normalizer.
  const fullLower = grabAndSpin({
    yawDeg: 45, compensation: 'full', calibrations: { right: { offset_m: R_OFFSET.slice() } },
  });
  assert.deepEqual(on.positions, fullLower.positions, 'lowercase "full" is exactly On');
}

// ---- normalizeWristPivotMode contract: canonical Off/On with aliases ----
// "Full"/true map to "On"; "Roll Only" is gone from production and reads as
// "Off" (safe tolerant fallback) alongside every other invalid value.
{
  const normalize = manager.constructor.normalizeWristPivotMode;
  assert.ok(typeof normalize === 'function', 'manager exposes normalizeWristPivotMode');
  for (const value of ['On', 'Full', 'full', 'FULL', ' full ', true, 'true', 'on', 'ON']) {
    assert.equal(normalize(value), 'On', `${JSON.stringify(value)} normalizes to On`);
  }
  for (const value of ['Off', 'Roll Only', false, undefined, null, 'bogus', '', 0, 123, {}, []]) {
    assert.equal(normalize(value), 'Off', `${JSON.stringify(value)} normalizes to Off`);
  }
}

// ---- Arc On forces the effective pivot config Off; the key carries the arc state ----
{
  const cals = { right: { offset_m: R_OFFSET.slice() } };
  manager.runtimeSettings = { wrist_pivot_compensation: 'On', natural_wrist_arc: 'Off' };
  manager.wristPivotCalibrations = cals;
  const arcOff = manager.getEffectiveWristPivotConfig('right');
  assert.equal(arcOff.mode, 'On', 'pivot On is effective while Arc is Off');
  assert.deepEqual(arcOff.offset, R_OFFSET, 'effective offset matches the calibration');
  manager.runtimeSettings = { wrist_pivot_compensation: 'On', natural_wrist_arc: 'On' };
  const arcOn = manager.getEffectiveWristPivotConfig('right');
  assert.equal(arcOn.mode, 'Off', 'Arc On forces pivot effective Off');
  assert.equal(arcOn.offset, null, 'forced-Off carries no offset (exact baseline path)');
  assert.match(arcOff.key, /arc:Off/, 'key records the arc state');
  assert.match(arcOn.key, /arc:On/, 'key records the arc state');
  assert.notEqual(arcOn.key, arcOff.key,
    'an Arc toggle mid-grip changes the key so the live path relatches with a zero-delta frame');
  // A stale "Roll Only" token can never arm the path, with or without Arc.
  for (const arc of ['Off', 'On']) {
    manager.runtimeSettings = { wrist_pivot_compensation: 'Roll Only', natural_wrist_arc: arc };
    const stale = manager.getEffectiveWristPivotConfig('right');
    assert.equal(stale.mode, 'Off', `Roll Only reads as Off (arc ${arc})`);
    assert.equal(stale.offset, null, `Roll Only carries no offset (arc ${arc})`);
  }
}

// ---- On golden regression: FROZEN vectors against hard-coded outputs ----
// Fixed p0/q0/r/grab-yaw; the expected outputs below were produced by the
// validated helper and are hard-coded (not recomputed) so any future drift
// in the On (Full) math or its THREE/stub plumbing fails loudly. Tolerance
// 1e-9 keeps 3+ orders of margin over double-precision round-trip noise
// while staying far below anything teleop-relevant.
{
  const GOLDEN_R = [0.04034219540944091, 0.029025054499154337, 0.048143076797351375];
  const GOLDEN_Q0 = [0, 0.3826834323650898, 0, 0.9238795325112867];
  const GOLDEN_P0 = [0.24743146398743965, 1.1709749455008456, -0.45551605612862345];
  const GOLDEN_YAW = [0, 0.3826834323650898, 0, 0.9238795325112867];
  const GOLDEN_VECTORS = [
    {
      p: [0.27946872727827421, 1.150550106681411, -0.48755331941945801],
      q: [0.19134171618254486, 0.3314135740355918, 0.46193976625564331, 0.80010314519126557],
      out: [3.9252311467094379e-17, 0, -3.9252311467094373e-17],
    },
    {
      p: [0.24392044063857354, 1.2204248388194345, -0.45200503277975734],
      q: [-0.19134171618254486, 0.3314135740355918, -0.46193976625564331, 0.80010314519126557],
      out: [0, 0, 0],
    },
    {
      p: [0.24288969440977864, 1.2135184832099306, -0.4600578257062844],
      q: [0.35355339059327379, 0.35355339059327379, -0.14644660940672624, 0.85355339059327373],
      out: [0, 0, 0],
    },
    {
      p: [0.25305603027120949, 1.1709749455008456, -0.42349277672980856],
      q: [0, 0.60876142900872066, 0, 0.79335334029123517],
      out: [-3.9252311467094373e-17, 0, -3.9252311467094379e-17],
    },
    {
      p: [0.25005733312043449, 1.1848340644898039, -0.48105758281183658],
      q: [0.32664074121909409, 0.29516030954033023, 0.13529902503654923, 0.88762626801602518],
      out: [0, 0, 0],
    },
    {
      p: [0.29743146398743964, 1.1409749455008455, -0.43551605612862343],
      q: [0, 0.38268343236508978, 0, 0.92387953251128674],
      out: [0.021213203435596406, -0.030000000000000027, 0.049497474683058332],
    },
    {
      p: [0.23859721598160399, 1.1789749455008456, -0.40959025172048941],
      q: [0, 0.56640623692483283, 0, 0.8241261886220157],
      out: [-0.022627416997969541, 0.0080000000000000071, 0.0056568542494923844],
    },
  ];
  GOLDEN_VECTORS.forEach((vec, i) => {
    const got = helper({
      position: { x: vec.p[0], y: vec.p[1], z: vec.p[2] },
      quaternion: new Q(vec.q[0], vec.q[1], vec.q[2], vec.q[3]),
      grabStartPosition: { x: GOLDEN_P0[0], y: GOLDEN_P0[1], z: GOLDEN_P0[2] },
      grabStartQuaternion: new Q(GOLDEN_Q0[0], GOLDEN_Q0[1], GOLDEN_Q0[2], GOLDEN_Q0[3]),
      grabYawQuaternion: new Q(GOLDEN_YAW[0], GOLDEN_YAW[1], GOLDEN_YAW[2], GOLDEN_YAW[3]),
      pivotOffset: GOLDEN_R.slice(),
      mode: 'Full',
    });
    assert.ok(norm3([got[0] - vec.out[0], got[1] - vec.out[1], got[2] - vec.out[2]]) < 1e-9,
      `On golden vector ${i} matches its frozen output (got ${JSON.stringify(got)})`);
  });
}

// ---- Real translation is preserved identically in Off and On ----
for (const compensation of ['Off', 'On', 'Full']) {
  configureBrowser({ compensation, calibrations: { right: { offset_m: R_OFFSET.slice() } } });
  captured.length = 0;
  const inst = makeInstance('right');
  const refQ = yQuat(45);
  const p0 = fixedPivotPos(refQ);
  setPose(inst, p0, refQ);
  definition.onGripDown.call(inst);
  const d = [0.05, -0.03, 0.02];
  setPose(inst, [p0[0] + d[0], p0[1] + d[1], p0[2] + d[2]], refQ);
  definition.tick.call(inst);
  const got = captured.at(-1).pos;
  const inv = yQuat(45).invert();
  const expected = new V(d[0], d[1], d[2]);
  expected.applyQuaternion(inv);
  const err = norm3([got[0] - expected.x, got[1] - expected.y, got[2] - expected.z]);
  assert.ok(err < 1e-6, `mode ${compensation}: translated pos matches Y^-1 d (err ${err})`);
}

// ---- Mode-in-key relatch emits an exact zero frame (Off <-> On) ----
{
  const cals = { right: { offset_m: R_OFFSET.slice() } };
  configureBrowser({ compensation: 'Off', calibrations: cals });
  captured.length = 0;
  const inst = makeInstance('right');
  const refQ = yQuat(0);
  setPose(inst, fixedPivotPos(refQ), refQ);
  definition.onGripDown.call(inst);
  let step = 0;
  const moveAndSwitch = (compensation, label) => {
    step += 1;
    const Rq = yQuat(0).multiply(axisQuat(new V(0, 0, 1), step * 11));
    const base = fixedPivotPos(Rq);
    setPose(inst, [base[0] + 0.01 * step, base[1], base[2]], Rq);
    configureBrowser({ compensation, calibrations: cals });
    definition.tick.call(inst);
    const pos = captured.at(-1).pos;
    assert.ok(pos.length === 3 && pos.every((v) => v === 0),
      `${label}: first pos after mode change is exactly zero (got ${JSON.stringify(pos)})`);
  };
  moveAndSwitch('On', 'Off -> On relatches to exactly zero');
  moveAndSwitch('Off', 'On -> Off relatches to exactly zero');
  moveAndSwitch('On', 'Off -> On relatches to exactly zero');
}

console.log('B6.2 browser pivot production-path checks passed');
