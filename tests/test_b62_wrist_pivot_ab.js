/* B6.2 fixed-pivot A/B diagnostic test (no robot, no camera).
 *
 * Drives the REAL controller-axes.js onGripDown/tick/onGripUp with accurate
 * THREE stubs and the REAL websocket-manager.js, using the REAL
 * sendControllerData/socket path. Asserts:
 *  - diagnostic OFF/ON vectors equal the production computeGrabDelta helper
 *    over scripted poses (items 15/16);
 *  - the diagnostic never changes the selected mode or the FramePacket
 *    stream; exactly one extra wrist_pivot_ab message appears at release
 *    (item 17);
 *  - fixed-pivot synthetic movement gives off_rms >> on_rms with ON ~0
 *    (item 18), across grab yaws 0/+-45/+-90 (item 19);
 *  - real translation reports movement on both paths with ON net matching
 *    |Y^-1 d| (item 20);
 *  - left/right calibration isolation (item 21) and missing calibration
 *    gives on_available=false with no fabricated ON numbers (item 22);
 *  - exactly one message per grip, none per-frame, none for short grips
 *    (item 24). Item 23 (no camera) holds implicitly: this harness exposes
 *    no sceneEl/XR session/camera anywhere.
 */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

// ---- Accurate minimal THREE stubs (same convention as the B6.2 path test) ----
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
class FakeSocket {
  constructor() { this.readyState = 1; this.sent = []; }
  send(payload) { this.sent.push(JSON.parse(payload)); }
}
const context = vm.createContext({
  window: sandboxWindow,
  WebSocket: class WebSocket { static OPEN = 1; },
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
assert.ok(typeof context.computeGrabDelta === 'function',
  'controller-axes exposes the pure computeGrabDelta helper');
const helper = context.computeGrabDelta;
manager.connectionStatus = 'connected';
manager.socket = new FakeSocket();
const definition = context.componentDefinitions['controller-axes'];
assert.ok(definition, 'controller-axes registers');

const packets = [];
const nativeUpdate = manager.updateControllerData.bind(manager);
manager.updateControllerData = (hand, pos, rot, joystickX, enabled, extra) => {
  packets.push({ hand, pos: pos.slice(), rot: rot.slice(), enabled });
  return nativeUpdate(hand, pos, rot, joystickX, enabled, extra);
};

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
    pivotAbRun: null,
    pivotAbRef: null,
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

const abMessages = () => manager.socket.sent.filter((m) => m && m.type === 'wrist_pivot_ab');
const framePackets = () => manager.socket.sent.filter((m) => m && !m.type);

// Drives one full grip window over scripted poses; returns packets + ab message.
function driveGrip({ hand = 'right', yawDeg = 0, compensation = 'On', calibrations = null, poses = null }) {
  configureBrowser({ compensation, calibrations });
  packets.length = 0;
  manager.socket.sent.length = 0;
  const inst = makeInstance(hand);
  const refQ = yQuat(yawDeg);
  const p0 = fixedPivotPos(refQ);
  setPose(inst, p0, refQ);
  definition.onGripDown.call(inst);
  const script = poses || WRIST_SPIN.map((spin) => {
    const Rq = yQuat(yawDeg).multiply(spin);
    return { p: fixedPivotPos(Rq), q: Rq };
  });
  for (const pose of script) {
    setPose(inst, pose.p, pose.q);
    definition.tick.call(inst);
  }
  const sentDuringGrip = manager.socket.sent.length;
  const abDuringGrip = abMessages().length;
  definition.onGripUp.call(inst);
  return { inst, script, sentDuringGrip, abDuringGrip, ab: abMessages() };
}

// ---- Items 15/16: diagnostic OFF/ON vectors equal the production helper ----
{
  const { inst, script, ab } = driveGrip({
    yawDeg: 45, compensation: 'Off', calibrations: { right: { offset_m: R_OFFSET.slice() } },
  });
  assert.equal(ab.length, 1, 'one ab message at release');
  const msg = ab[0];
  assert.equal(msg.on_available, true, 'ON computable from per-hand record even when mode is Off');
  assert.equal(msg.frames, script.length, 'frames counts grabbing ticks');
  assert.ok(inst.pivotAbRun === null, 'run state cleared at release');
  // Every production packet equals the helper with the production reference.
  const yawQ = inst.grabYawQuaternion;
  script.forEach((pose, i) => {
    const expected = helper({
      position: { x: pose.p[0], y: pose.p[1], z: pose.p[2] },
      quaternion: pose.q,
      grabStartPosition: inst.grabStartPosition,
      grabStartQuaternion: inst.grabStartQuaternion,
      grabYawQuaternion: yawQ,
      pivotOffset: null,
    });
    const got = packets[i].pos;
    assert.ok(norm3([got[0] - expected[0], got[1] - expected[1], got[2] - expected[2]]) < 1e-9,
      `mode-Off packet ${i} equals helper OFF`);
  });
  // Recompute aggregates from the helper over the scripted poses.
  const startPos = { x: fixedPivotPos(yQuat(45))[0], y: fixedPivotPos(yQuat(45))[1], z: fixedPivotPos(yQuat(45))[2] };
  const startQ = yQuat(45);
  const offVecs = script.map((pose) => helper({
    position: { x: pose.p[0], y: pose.p[1], z: pose.p[2] },
    quaternion: pose.q,
    grabStartPosition: startPos, grabStartQuaternion: startQ,
    grabYawQuaternion: yawQ, pivotOffset: null,
  }));
  const onVecs = script.map((pose) => helper({
    position: { x: pose.p[0], y: pose.p[1], z: pose.p[2] },
    quaternion: pose.q,
    grabStartPosition: startPos, grabStartQuaternion: startQ,
    grabYawQuaternion: yawQ, pivotOffset: R_OFFSET.slice(),
  }));
  const rms = (vecs) => Math.sqrt(vecs.reduce((s, v) => s + norm3(v) * norm3(v), 0) / vecs.length) * 1000;
  assert.ok(Math.abs(msg.off_rms_mm - rms(offVecs)) < 1e-6, 'off_rms matches helper recomputation');
  assert.ok(Math.abs(msg.on_rms_mm - rms(onVecs)) < 1e-6, 'on_rms matches helper recomputation');
  assert.ok(Math.abs(msg.off_net_mm - norm3(offVecs.at(-1)) * 1000) < 1e-6, 'off_net matches helper');
  assert.ok(Math.abs(msg.on_net_mm - norm3(onVecs.at(-1)) * 1000) < 1e-6, 'on_net matches helper');
}
{
  // Item 16: mode On production packets equal the helper ON path.
  const { inst, script } = driveGrip({
    yawDeg: -45, compensation: 'On', calibrations: { right: { offset_m: R_OFFSET.slice() } },
  });
  const startQ = yQuat(-45);
  const startPos = (() => { const p = fixedPivotPos(startQ); return { x: p[0], y: p[1], z: p[2] }; })();
  script.forEach((pose, i) => {
    const expected = helper({
      position: { x: pose.p[0], y: pose.p[1], z: pose.p[2] },
      quaternion: pose.q,
      grabStartPosition: startPos, grabStartQuaternion: startQ,
      grabYawQuaternion: inst.grabYawQuaternion, pivotOffset: R_OFFSET.slice(),
    });
    const got = packets[i].pos;
    assert.ok(norm3([got[0] - expected[0], got[1] - expected[1], got[2] - expected[2]]) < 1e-9,
      `mode-On packet ${i} equals helper ON`);
  });
  assert.ok(Math.max(...packets.map((p) => norm3(p.pos))) < 1e-6, 'fixed-pivot ON packets ~0');
}

// ---- Item 17: selected mode and FramePacket stream untouched ----
// Canonical mode tokens are On/Off; legacy "Full" reads as "On" and the
// removed "Roll Only" token falls back to "Off".
for (const [compensation, expectedMode] of [['On', 'On'], ['Off', 'Off'], ['Full', 'On'], ['Roll Only', 'Off']]) {
  configureBrowser({ compensation, calibrations: { right: { offset_m: R_OFFSET.slice() } } });
  const beforeSettings = JSON.parse(JSON.stringify(manager.runtimeSettings));
  const beforeCals = JSON.parse(JSON.stringify(manager.wristPivotCalibrations));
  const beforeSeq = manager.controllerSequence;
  const { ab, sentDuringGrip, abDuringGrip } = driveGrip({
    yawDeg: 0, compensation, calibrations: { right: { offset_m: R_OFFSET.slice() } },
  });
  assert.deepEqual(manager.runtimeSettings, beforeSettings, `mode ${compensation}: runtimeSettings untouched`);
  assert.deepEqual(manager.wristPivotCalibrations, beforeCals, `mode ${compensation}: calibrations untouched`);
  assert.equal(abDuringGrip, 0, `mode ${compensation}: no per-frame diagnostic sends`);
  assert.equal(ab.length, 1, `mode ${compensation}: exactly one ab message at release`);
  assert.equal(ab[0].mode, expectedMode, `ab message reports the canonical token for ${compensation}`);
  assert.equal(framePackets().length, 5, 'FramePacket count equals tick count (stream unchanged)');
  assert.ok(packets.every((p) => p.enabled === true), 'grip packets stay enabled');
  assert.equal(manager.controllerSequence, beforeSeq + 5, 'sequence advances only by FramePackets');
  assert.deepEqual(Object.keys(ab[0]).sort(), ['frames', 'hand', 'mode', 'off_max_mm', 'off_net_mm',
    'off_path_mm', 'off_rms_mm', 'off_step_max_mm', 'on_available', 'on_max_mm', 'on_net_mm',
    'on_path_mm', 'on_rms_mm', 'on_step_max_mm', 'reduction_pct', 'type'].sort(),
    'ab message carries the full metric set');
}

// ---- Legacy "Full" grip emits the canonical "On" token; the ON hypothesis is Full math ----
{
  const { ab, inst, script } = driveGrip({
    yawDeg: 0, compensation: 'Full', calibrations: { right: { offset_m: R_OFFSET.slice() } },
  });
  assert.equal(ab.length, 1, 'one ab message at release for a legacy Full grip');
  assert.equal(ab[0].mode, 'On', 'a Full grip reports the canonical On token');
  assert.equal(ab[0].on_available, true, 'diagnostic ON hypothesis still computable');
  assert.ok(ab[0].off_rms_mm > 1, 'OFF metrics still reported');
  assert.ok(packets.every((p) => p.enabled === true), 'grip packets stay enabled');
  assert.equal(framePackets().length, 5, 'FramePacket count equals tick count (stream unchanged)');
  // The ON hypothesis is the Full helper math from the same raw poses.
  const yawQ = inst.grabYawQuaternion;
  const refQ = yQuat(0);
  const refP = fixedPivotPos(refQ);
  const startPos = { x: refP[0], y: refP[1], z: refP[2] };
  const onVecs = script.map((pose) => helper({
    position: { x: pose.p[0], y: pose.p[1], z: pose.p[2] },
    quaternion: pose.q,
    grabStartPosition: startPos, grabStartQuaternion: refQ,
    grabYawQuaternion: yawQ, pivotOffset: R_OFFSET.slice(),
  }));
  const rms = (vecs) => Math.sqrt(vecs.reduce((s, v) => s + norm3(v) * norm3(v), 0) / vecs.length) * 1000;
  assert.ok(Math.abs(ab[0].on_rms_mm - rms(onVecs)) < 1e-6, 'Full on_rms matches the Full helper path');
}

// ---- Off keeps the OFF-vs-FULL hypothetical and emits "Off" ----
{
  const { ab, inst: offInst, script } = driveGrip({
    yawDeg: 0, compensation: 'Off', calibrations: { right: { offset_m: R_OFFSET.slice() } },
  });
  assert.equal(ab.length, 1, 'one ab message at release in Off');
  assert.equal(ab[0].mode, 'Off', 'an Off grip emits Off even though the hypothesis is Full math');
  const refQ = yQuat(0);
  const refP = fixedPivotPos(refQ);
  const startPos = { x: refP[0], y: refP[1], z: refP[2] };
  const yawQ = offInst.grabYawQuaternion;
  const fullVecs = script.map((pose) => helper({
    position: { x: pose.p[0], y: pose.p[1], z: pose.p[2] },
    quaternion: pose.q,
    grabStartPosition: startPos, grabStartQuaternion: refQ,
    grabYawQuaternion: yawQ, pivotOffset: R_OFFSET.slice(),
  }));
  const rms = (vecs) => Math.sqrt(vecs.reduce((s, v) => s + norm3(v) * norm3(v), 0) / vecs.length) * 1000;
  assert.ok(Math.abs(ab[0].on_rms_mm - rms(fullVecs)) < 1e-6, 'Off on_rms still matches the Full hypothesis');
}

// ---- sendRuntimeSettings can never send Arc On + Pivot On ----
{
  manager.socket.sent.length = 0;
  assert.equal(manager.sendRuntimeSettings('1:1 (Normal)', 'Press Trigger to Open',
    'Balanced', 'Normal', {}, 'On', 'On'), true, 'settings send succeeds while connected');
  const payload = manager.socket.sent.at(-1);
  assert.equal(payload.natural_wrist_arc, 'On', 'arc request is honored');
  assert.equal(payload.wrist_pivot_compensation, 'Off', 'pivot is forced Off when Arc is On');
  manager.socket.sent.length = 0;
  assert.equal(manager.sendRuntimeSettings('1:1 (Normal)', 'Press Trigger to Open',
    'Balanced', 'Normal', {}, 'On', 'Off'), true);
  assert.equal(manager.socket.sent.at(-1).wrist_pivot_compensation, 'On',
    'pivot On is sent when Arc is Off');
  manager.socket.sent.length = 0;
}

// ---- Item 18: fixed-pivot synthetic movement -> off_rms >> on_rms, ON ~0 ----
{
  const { ab } = driveGrip({
    yawDeg: 0, compensation: 'Off', calibrations: { right: { offset_m: R_OFFSET.slice() } },
  });
  const msg = ab[0];
  assert.ok(msg.on_rms_mm < 1e-6, `ON residual ~0 (got ${msg.on_rms_mm})`);
  assert.ok(msg.off_rms_mm > 1, `OFF clearly non-zero (got ${msg.off_rms_mm})`);
  assert.ok(msg.off_rms_mm > 5 * msg.on_rms_mm, 'off/on ratio > 5');
  assert.ok(msg.reduction_pct > 80, `reduction near 100% (got ${msg.reduction_pct})`);
}

// ---- Item 19: non-zero grab yaw handled ----
for (const yaw of [0, 45, -45, 90, -90]) {
  const { ab } = driveGrip({
    yawDeg: yaw, compensation: 'On', calibrations: { right: { offset_m: R_OFFSET.slice() } },
  });
  assert.equal(ab.length, 1, `yaw ${yaw}: one message`);
  assert.ok(ab[0].on_rms_mm < 1e-6, `yaw ${yaw}: ON residual ~0 (got ${ab[0].on_rms_mm})`);
  assert.ok(ab[0].off_rms_mm > 1, `yaw ${yaw}: OFF non-zero`);
}

// ---- Item 20: real translation -> both paths move, ON net matches |Y^-1 d| ----
for (const yaw of [0, 45, -90]) {
  const refQ = yQuat(yaw);
  const p0 = fixedPivotPos(refQ);
  const steps = 6;
  const d = [0.05, -0.03, 0.02];
  const poses = [];
  for (let i = 1; i <= steps; i += 1) {
    poses.push({ p: [p0[0] + (d[0] * i) / steps, p0[1] + (d[1] * i) / steps, p0[2] + (d[2] * i) / steps], q: refQ });
  }
  const { ab } = driveGrip({
    yawDeg: yaw, compensation: 'On', calibrations: { right: { offset_m: R_OFFSET.slice() } }, poses,
  });
  const msg = ab[0];
  const expectedNet = norm3(d) * 1000;
  assert.ok(msg.off_net_mm > 10, `yaw ${yaw}: OFF reports movement`);
  assert.ok(msg.on_net_mm > 10, `yaw ${yaw}: ON reports movement (not falsely ~zero)`);
  assert.ok(Math.abs(msg.off_net_mm - expectedNet) < 0.01, `yaw ${yaw}: OFF net matches |d|`);
  assert.ok(Math.abs(msg.on_net_mm - expectedNet) < 0.01, `yaw ${yaw}: ON net matches |Y^-1 d|`);
}

// ---- Item 21: left/right calibration isolation ----
{
  // Right hand with only a LEFT record: ON unavailable, production baseline.
  configureBrowser({ compensation: 'On', calibrations: { left: { offset_m: R_OFFSET.slice() } } });
  const { ab } = driveGrip({
    yawDeg: 45, compensation: 'On', calibrations: { left: { offset_m: R_OFFSET.slice() } },
  });
  assert.equal(ab[0].on_available, false, 'right hand ignores left record');
  assert.ok(Math.max(...packets.map((p) => norm3(p.pos))) > 0.02, 'production stays baseline');
  // Left hand with its own record: corrected.
  const left = driveGrip({
    hand: 'left', yawDeg: 45, compensation: 'On',
    calibrations: { left: { offset_m: R_OFFSET.slice() } },
  });
  assert.equal(left.ab[0].on_available, true, 'left hand uses its own record');
  assert.equal(left.ab[0].hand, 'left', 'message reports the gripping hand');
  assert.ok(left.ab[0].on_rms_mm < 1e-6, 'left ON residual ~0');
}

// ---- Item 22: missing/malformed calibration -> on_available=false, no fabrication ----
for (const cals of [{}, { right: { offset_m: [R_OFFSET[0], NaN, R_OFFSET[2]] } },
  { right: { offset_m: 'not-an-array' } }]) {
  const { ab } = driveGrip({ yawDeg: 0, compensation: 'On', calibrations: cals });
  assert.equal(ab.length, 1, 'message still emitted once');
  assert.equal(ab[0].on_available, false, `no fabrication for ${JSON.stringify(cals)}`);
  for (const key of ['on_net_mm', 'on_rms_mm', 'on_max_mm', 'on_path_mm', 'on_step_max_mm']) {
    assert.equal(ab[0][key], 0, `${key} is zero when unavailable`);
  }
  assert.equal(ab[0].reduction_pct, 0, 'reduction is zero when unavailable');
  assert.ok(ab[0].off_rms_mm > 1, 'OFF metrics still reported');
}

// ---- Item 24: exactly one message per grip; short grips stay silent ----
{
  // Eight grabbing ticks -> one message; double release stays at one.
  configureBrowser({ compensation: 'On', calibrations: { right: { offset_m: R_OFFSET.slice() } } });
  packets.length = 0;
  manager.socket.sent.length = 0;
  const inst = makeInstance('right');
  const refQ = yQuat(0);
  setPose(inst, fixedPivotPos(refQ), refQ);
  definition.onGripDown.call(inst);
  for (let i = 0; i < 8; i += 1) {
    const Rq = yQuat(0).multiply(WRIST_SPIN[i % WRIST_SPIN.length]);
    setPose(inst, fixedPivotPos(Rq), Rq);
    definition.tick.call(inst);
  }
  assert.equal(abMessages().length, 0, 'no diagnostic send during the grip');
  definition.onGripUp.call(inst);
  assert.equal(abMessages().length, 1, 'exactly one message at release');
  assert.equal(abMessages()[0].frames, 8, 'frames counts all grabbing ticks');
  definition.onGripUp.call(inst);
  assert.equal(abMessages().length, 1, 'spurious second release sends nothing');
  // Short grip (3 frames) stays silent.
  manager.socket.sent.length = 0;
  const short = makeInstance('right');
  setPose(short, fixedPivotPos(refQ), refQ);
  definition.onGripDown.call(short);
  for (let i = 0; i < 3; i += 1) {
    const Rq = yQuat(0).multiply(WRIST_SPIN[i]);
    setPose(short, fixedPivotPos(Rq), Rq);
    definition.tick.call(short);
  }
  definition.onGripUp.call(short);
  assert.equal(abMessages().length, 0, 'grips under 5 frames stay silent');
  assert.ok(framePackets().length >= 3, 'FramePackets still flow for short grips');
}

console.log('B6.2 wrist-pivot A/B diagnostic checks passed');
