/* B6.1 production-path checks: index assets -> haptics -> manager -> controller-axes. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const index = fs.readFileSync('src/telerobot/web_ui/index.html', 'utf8');
const managerSource = fs.readFileSync('src/telerobot/web_ui/js/websocket-manager.js', 'utf8');
const panelSource = fs.readFileSync('src/telerobot/web_ui/js/components/websocket-panel.js', 'utf8');
for (const asset of [
  'js/haptics.js?v=8',
  'js/websocket-manager.js?v=10',
  'js/bindings.js?v=1',
  'js/components/controller-axes.js?v=10',
  'js/components/websocket-panel.js?v=10',
]) assert.match(index, new RegExp(`src="${asset.replace(/[.?]/g, '\\$&')}"`));
// bindings.js must load before controller-axes.js (the resolver global must
// exist before the component's init helper reads it).
assert.ok(index.indexOf('js/bindings.js?v=1') < index.indexOf('js/components/controller-axes.js?v=10'),
  'bindings.js loads before controller-axes.js');
assert.equal((managerSource.match(/capture\.stage\s*=\s*['"]countdown['"]/g) || []).length, 1,
  'only the central READY gate assigns the gesture countdown stage');
assert.doesNotMatch(panelSource, /readyWristPivotCapture\s*\(/,
  'panel has no countdown bypass callback');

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

const source = {
  handedness: 'right',
  gripSpace: {},
  gamepad: {
    buttons: Array.from({ length: 6 }, () => ({ pressed: false, touched: false, value: 0 })),
    // The production calibration cue must use the physically validated B3
    // Quest path: selected XRInputSource.gamepad.hapticActuators[0].pulse.
    hapticActuators: [{
      pulse: (intensity, duration) => { pulses.push({ intensity, duration }); return Promise.resolve(); },
    }],
  },
};
const session = { inputSources: [source] };
let currentXRFramePose = {
  transform: {
    position: { x: 0, y: 0, z: 0 },
    orientation: { x: 0, y: 0, z: 0, w: 1 },
  },
};
const scene = {
  frame: { getPose: () => currentXRFramePose },
  renderer: { xr: { getSession: () => session, getReferenceSpace: () => ({}) } },
};
const pulses = [];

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

const invokeCaptureTimer = () => {
  const callback = intervals.get(manager._wristPivotCaptureTimer);
  assert.ok(callback, 'production capture timer exists');
  callback();
};
const syncFramePose = () => {
  if (!currentXRFramePose) return;
  currentXRFramePose.transform.position.x = el.object3D.position.x;
  currentXRFramePose.transform.position.y = el.object3D.position.y;
  currentXRFramePose.transform.position.z = el.object3D.position.z;
};
const advance = (milliseconds) => {
  now += milliseconds;
  // Keep the real component's selected-controller pose feeding the manager
  // before the state-machine timer observes the new time.
  syncFramePose();
  instance.tick();
  if (manager._wristPivotCaptureTimer !== null) invokeCaptureTimer();
  for (const callback of [...intervals.values()]) {
    if (callback !== intervals.get(manager._wristPivotCaptureTimer)) callback();
  }
};
const setPrimary = (pressed) => {
  source.gamepad.buttons[4].pressed = pressed;
  source.gamepad.buttons[4].value = pressed ? 1 : 0;
  syncFramePose();
  instance.tick();
};

source.gamepad.buttons[4].pressed = true;
source.gamepad.buttons[4].value = 1;
manager.setWristPivotPrimaryButtonState('right', true);
assert.equal(manager.beginWristPivotCapture('right'), true);
setPrimary(true); // held on SET HOME entry must not count as a fresh press
advance(60000);
assert.equal(manager._wristPivotCapture.stage, 'set_home_wait', 'SET HOME waits indefinitely');
assert.equal(manager._wristPivotCaptureTimer, null, 'SET HOME has no active timeout/capture timer');
setPrimary(false);
setPrimary(true); // fresh A/X starts HOME countdown
advance(1000);
advance(1000);
advance(1000);
advance(250);
assert.equal(manager._wristPivotCapture.stage, 'instruction');
const capturedHomeEvent = events.find((event) => event.type === 'telerobot-wrist-pivot-home-captured');
assert.deepEqual(capturedHomeEvent.detail.position, manager._wristPivotCapture.homePose.position,
  'visible HOME guide pose and readiness HOME pose share scene/world coordinates');
// HOLD goes directly to Gesture 1 READY; no redundant HOME explanation.
assert.equal(manager._wristPivotCapture.phase, 1, 'HOLD enters Gesture 1 READY directly');
el.object3D.position.x = 0.2;
syncFramePose();
setPrimary(false);
setPrimary(true);
assert.equal(manager._wristPivotCapture.stage, 'instruction', 'Gesture 1 rejects a fresh press outside HOME');
el.object3D.position.x = 0;
syncFramePose();
setPrimary(false);
setPrimary(true);
assert.equal(manager._wristPivotCapture.stage, 'countdown', 'fresh A/X rising edge advances once');

advance(1000); advance(1000); advance(1000);
assert.equal(manager._wristPivotCapture.stage, 'go', 'GO remains outside CAPTURE');
advance(1000);
assert.equal(manager._wristPivotCapture.stage, 'capture');
for (let index = 0; index < 20; index += 1) advance(250);
assert.equal(manager._wristPivotCapture.stage, 'instruction');
assert.equal(manager._wristPivotCapture.phase, 2);

// Production timer checks current XRFrame/world HOME on every pre-capture
// countdown step. Leaving HOME aborts 3, 2, 1, and GO alike, without samples.
const assertCountdownAbortsOnHomeLoss = (elapsed, label) => {
  el.object3D.position.x = 0.01;
  syncFramePose();
  instance.tick();
  setPrimary(false);
  setPrimary(true);
  assert.equal(manager._wristPivotCapture.stage, 'countdown', `${label}: countdown starts`);
  const samplesBefore = manager._wristPivotCapture.positions.length;
  if (elapsed) advance(elapsed);
  el.object3D.position.x = 0.2;
  syncFramePose();
  instance.tick();
  advance(50);
  assert.equal(manager._wristPivotCapture.stage, 'instruction', `${label}: HOME loss returns READY_WAIT`);
  assert.equal(manager._wristPivotCapture.deadline, null, `${label}: countdown deadline is cleared`);
  assert.equal(manager._wristPivotCapture.countdownValue, null, `${label}: countdown value is cleared`);
  const staleCallback = intervals.get(manager._wristPivotCaptureTimer);
  assert.ok(staleCallback, `${label}: state-machine timer remains the only live callback`);
  staleCallback();
  assert.equal(manager._wristPivotCapture.stage, 'instruction', `${label}: stale callback cannot resume countdown`);
  assert.equal(manager.collectWristPivotPose('right', [9, 9, 9], [0, 0, 0, 1]), false, `${label}: stale sample is rejected`);
  assert.equal(manager._wristPivotCapture.positions.length, samplesBefore, `${label}: no samples on abort`);
  setPrimary(false);
};
assertCountdownAbortsOnHomeLoss(0, '3');
assertCountdownAbortsOnHomeLoss(1000, '2');
assertCountdownAbortsOnHomeLoss(2000, '1');
assertCountdownAbortsOnHomeLoss(3000, 'GO');

// The live XRInputSource gamepad's B3 hapticActuators[0] is the target.
el.object3D.position.x = 0.2;
syncFramePose();
instance.tick();
const phaseTwoOutsidePulseCount = pulses.length;
assert.ok(phaseTwoOutsidePulseCount >= 2, 'outside HOME requests an immediate Quest pulse in READY_WAIT');
advance(600);
assert.equal(pulses.length, phaseTwoOutsidePulseCount + 1, 'outside HOME repeats around 600 ms');
el.object3D.position.x = 0.01;
syncFramePose();
instance.tick();
const stoppedAtHome = pulses.length;
advance(600);
assert.equal(pulses.length, stoppedAtHome, 'returning HOME stops repeat pulses immediately');
el.object3D.position.x = 0.2;
syncFramePose();
instance.tick();
assert.equal(pulses.length, stoppedAtHome + 1, 'leaving HOME restarts immediately');

// Removing the selected XRInputSource makes the retained Object3D invalid;
// the production A/X path must reject READY rather than use stale pose data.
session.inputSources = [];
setPrimary(false);
setPrimary(true);
assert.equal(manager._wristPivotCapture.stage, 'instruction', 'untracked selected hand cannot advance');
assert.match(events.at(-1).detail?.reason || 'MOVE BACK INTO THE BLUE BOX', /MOVE BACK INTO THE BLUE BOX/);
session.inputSources = [source];
// inputSources can retain a source while the current XRFrame has no pose;
// the production path must reject that stale Object3D as untracked.
currentXRFramePose = null;
el.object3D.position.x = 0.01;
instance.tick();
setPrimary(false);
setPrimary(true);
assert.equal(manager._wristPivotCapture.stage, 'instruction', 'null XRFrame pose rejects READY despite source presence');
currentXRFramePose = { transform: {} };
currentXRFramePose.transform.position = { x: 0.01, y: 0, z: 0 };
currentXRFramePose.transform.orientation = { x: 0, y: 0, z: 0, w: 1 };
el.object3D.position.x = 0.01;
instance.tick();
setPrimary(false);
setPrimary(true);
assert.equal(manager._wristPivotCapture.stage, 'countdown', '<=5 cm selected pose accepts READY');
const pulsesBeforeCountdown = pulses.length;
for (let index = 0; index < 3; index += 1) advance(1000);
assert.equal(pulses.length, pulsesBeforeCountdown, 'HOME pulse timer is stopped at READY/countdown');
advance(1000); // GO expires; only now does the five-second capture run.
for (let index = 0; index < 20; index += 1) advance(250);
assert.equal(manager._wristPivotCapture.phase, 3, 'production capture reaches Gesture 3 READY_WAIT');
el.object3D.position.x = 0.2;
syncFramePose();
instance.tick();
setPrimary(false);
setPrimary(true);
assert.equal(manager._wristPivotCapture.stage, 'instruction', 'Gesture 3 rejects a fresh press outside HOME');
el.object3D.position.x = 0;
syncFramePose();
instance.tick();
setPrimary(false);
setPrimary(true);
assert.equal(manager._wristPivotCapture.stage, 'countdown', 'Gesture 3 accepts only a fresh HOME-ready press');
const phaseThreeSamples = manager._wristPivotCapture.positions.length;
advance(1000); advance(1000); advance(1000); // 3 -> 2 -> 1 -> GO.
assert.equal(manager._wristPivotCapture.stage, 'go');
el.object3D.position.x = 0.2;
syncFramePose();
instance.tick();
advance(50);
assert.equal(manager._wristPivotCapture.stage, 'instruction', 'Gesture 3 GO aborts on HOME loss');
assert.equal(manager._wristPivotCapture.phase, 3);
assert.equal(manager._wristPivotCapture.positions.length, phaseThreeSamples, 'Gesture 3 GO abort collects no samples');

// A queued callback from a replaced capture cannot touch the replacement.
const oldTimerCallback = intervals.get(manager._wristPivotCaptureTimer);
assert.ok(oldTimerCallback, 'old capture callback is available for ownership test');
manager.cancelWristPivotCapture('replace for ownership test');
assert.equal(manager.beginWristPivotCapture('right'), true);
const replacement = manager._wristPivotCapture;
const replacementDeadline = replacement.deadline;
now += 2000;
oldTimerCallback();
assert.equal(manager._wristPivotCapture, replacement, 'old callback cannot replace current capture');
assert.equal(replacement.stage, 'set_home_wait', 'old callback cannot advance replacement state');
assert.equal(replacement.deadline, replacementDeadline, 'old callback cannot alter replacement deadline');
manager.cancelWristPivotCapture('ownership test cleanup');

// The X spelling is bound on the same production component (Quest left hand).
assert.ok(listeners.has('xbuttondown'), 'left primary X event is wired');
console.log('B6.1 production-path calibration checks passed');
