/* B6.1 behavioral checks for bounded raw-pose capture and guided timing. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const events = [];
const intervals = new Map();
let nextInterval = 1;
let now = 1000;
const window = {
  location: { origin: 'https://localhost' },
  addEventListener: () => {},
  dispatchEvent: (event) => events.push(event),
};
const sent = [];
const ordinaryPackets = () => sent.filter((packet) => !packet.type);
const calibrationPackets = () => sent.filter((packet) => packet.type === 'wrist_pivot_calibrate');
const audioRecords = [];
class FakeOscillator {
  constructor() {
    this.frequency = { setValueAtTime: (value) => { this.frequencyValue = value; } };
    this.type = '';
  }
  connect() {}
  start(value) { this.startTime = value; }
  stop(value) {
    this.stopTime = value;
    audioRecords.push({ frequency: this.frequencyValue, duration: value - this.startTime });
  }
}
class FakeGain {
  constructor() {
    this.gain = {
      setValueAtTime: () => {},
      exponentialRampToValueAtTime: () => {},
    };
  }
  connect() {}
}
class FakeAudioContext {
  constructor() { this.state = 'running'; this.currentTime = 10; this.destination = {}; }
  createOscillator() { return new FakeOscillator(); }
  createGain() { return new FakeGain(); }
}
window.AudioContext = FakeAudioContext;
class Socket {
  constructor() { this.readyState = Socket.OPEN; }
  send(value) { sent.push(JSON.parse(value)); }
}
Socket.OPEN = 1;
const context = vm.createContext({
  window,
  WebSocket: Socket,
  performance: { now: () => now },
  setInterval: (callback) => { const id = nextInterval++; intervals.set(id, callback); return id; },
  clearInterval: (id) => intervals.delete(id),
  CustomEvent: class CustomEvent { constructor(type, init) { this.type = type; this.detail = init?.detail; } },
  console,
  URL,
});
vm.runInContext(fs.readFileSync('src/telerobot/web_ui/js/websocket-manager.js', 'utf8'), context);
const Manager = vm.runInContext('WebSocketManager', context);
const manager = new Manager();
manager.connectionStatus = Manager.STATUS_CONNECTED;
manager.socket = new Socket();

const tick = (ms) => {
  now += ms;
  const capture = manager._wristPivotCapture;
  if (capture && ['countdown', 'go'].includes(capture.stage) && capture.homePose) {
    manager.updateWristPivotWorldPose(capture.hand, capture.homePose.position, capture.homePose.rotation);
  }
  const callback = [...intervals.values()].at(-1);
  if (callback) callback();
};
const last = (type) => events.filter((event) => event.type === type).at(-1);
const livePose = (position, rotation = [0, 0, 0, 1]) => ({
  position,
  rotation,
  capturedAt: now,
});
const freshPress = (hand, position) => {
  manager.setWristPivotPrimaryButtonState(hand, false);
  manager.updateWristPivotWorldPose(hand, position, [0, 0, 0, 1]);
  return manager.handleWristPivotPrimaryButton(hand, livePose(position));
};

manager.setWristPivotPrimaryButtonState('left', true);
assert.equal(manager.beginWristPivotCapture('left'), true);
assert.equal(last('telerobot-wrist-pivot-capture-started').detail.stage, 'set_home_wait');
assert.equal(manager.collectWristPivotPose('left', [1, 2, 3], [0, 0, 0, 1]), false,
  'HOME positioning does not sample');
assert.equal(manager.updateWristPivotHomePose('left', [1, 2, 3], [0, 0, 0, 1]), true);
now += 60000;
tick(0);
assert.equal(manager._wristPivotCapture.stage, 'set_home_wait',
  'SET HOME waits indefinitely without a fresh selected-hand press');
assert.equal(manager._wristPivotCaptureTimer, null,
  'SET HOME has no active timeout/capture timer');
assert.equal(manager.handleWristPivotPrimaryButton('left', livePose([1, 2, 3])), false,
  'a button held on SET HOME entry cannot advance');
manager.setWristPivotPrimaryButtonState('left', false);
assert.equal(freshPress('left', [1, 2, 3]), true,
  'fresh A/X starts HOME countdown');
assert.equal(last('telerobot-wrist-pivot-capture-countdown').detail.value, 3);
assert.equal(manager.collectWristPivotPose('left', [1, 2, 3], [0, 0, 0, 1]), false,
  'countdown does not sample');
tick(1000);
assert.equal(last('telerobot-wrist-pivot-capture-countdown').detail.value, 2);
tick(1000);
assert.equal(last('telerobot-wrist-pivot-capture-countdown').detail.value, 1);
tick(1000);
assert.equal(last('telerobot-wrist-pivot-capture-countdown').detail.value, 'HOLD');
assert.equal(events.filter((event) => event.type === 'telerobot-wrist-pivot-home-captured').length, 1);
tick(250);
assert.equal(last('telerobot-wrist-pivot-capture-phase').detail.phase, 1);
assert.equal(last('telerobot-wrist-pivot-capture-phase').detail.stage, 'instruction');
const homePose = manager._wristPivotCapture.homePose;
assert.equal(manager.updateWristPivotHomePose('left', [9, 9, 9], [0, 0, 0, 1]), false,
  'HOME pose remains fixed after HOLD');
assert.deepEqual(manager._wristPivotCapture.homePose.position, homePose.position);
assert.equal(manager.handleWristPivotPrimaryButton('right'), false,
  'unselected controller cannot advance calibration');
assert.equal(freshPress('left', [1, 2, 3]), true,
  'fresh A/X accepts Gesture 1 READY');
assert.equal(last('telerobot-wrist-pivot-capture-countdown').detail.value, 3);
assert.equal(manager.collectWristPivotPose('left', [1, 2, 3], [0, 0, 0, 1]), false,
  'countdown does not sample');
tick(1000);
assert.equal(last('telerobot-wrist-pivot-capture-countdown').detail.value, 2);
tick(1000);
assert.equal(last('telerobot-wrist-pivot-capture-countdown').detail.value, 1);
tick(1000);
assert.equal(last('telerobot-wrist-pivot-capture-go').detail.phase, 1);
assert.equal(manager._wristPivotCapture.stage, 'go');
assert.equal(manager.collectWristPivotPose('left', [1, 2, 3], [0, 0, 0, 1]), false,
  'GO does not sample before MOVE NOW');
tick(1000);
assert.equal(manager._wristPivotCapture.stage, 'capture');
assert.equal(manager.collectWristPivotPose('right', [1, 2, 3], [0, 0, 0, 1]), false);
assert.equal(manager.collectWristPivotPose('left', [1, 2, 3], [0, 0, 0, 2]), true,
  'GO begins sampling and normalizes the raw quaternion');
now += 1000;
assert.equal(manager.collectWristPivotPose('left', [1.1, 2, 3], [0, 0, 0, 1]), true);
now += 3999;
assert.equal(manager.collectWristPivotPose('left', [1.2, 2, 3], [0, 0, 0, 1]), true);
now += 1;
assert.equal(manager.collectWristPivotPose('left', [1.3, 2, 3], [0, 0, 0, 1]), false);
tick(1);
assert.equal(last('telerobot-wrist-pivot-capture-phase').detail.stage, 'instruction');
assert.equal(last('telerobot-wrist-pivot-capture-phase').detail.phase, 2,
  'phase 2 gets a fresh reading period');
assert.equal(manager.collectWristPivotPose('left', [2, 2, 3], [0, 0, 0, 1]), false);
assert.equal(manager.updateWristPivotWorldPose('left', [1, 2, 3], [0, 0, 0, 1]), true,
  'phase 2 READY uses a current selected-controller world pose');
assert.equal(freshPress('left', [1, 2, 3]), true);
tick(1000);
tick(1000);
tick(1000);
assert.equal(last('telerobot-wrist-pivot-capture-go').detail.phase, 2);
tick(1000);
assert.equal(manager.collectWristPivotPose('left', [2, 2, 3], [0, 0, 0, 1]), true);
now += 1000;
assert.equal(manager.collectWristPivotPose('left', [2.05, 2, 3], [0, 0, 0, 1]), true);
now += 3999;
assert.equal(manager.collectWristPivotPose('left', [2.1, 2, 3], [0, 0, 0, 1]), true);
now += 1;
assert.equal(manager.collectWristPivotPose('left', [2.2, 2, 3], [0, 0, 0, 1]), false);
tick(1);
assert.equal(last('telerobot-wrist-pivot-capture-phase').detail.phase, 3,
  'phase 3 gets a fresh reading period');
assert.equal(manager.collectWristPivotPose('left', [3, 2, 3], [0, 0, 0, 1]), false);
assert.equal(manager.updateWristPivotWorldPose('left', [1, 2, 3], [0, 0, 0, 1]), true,
  'phase 3 READY uses a current selected-controller world pose');
assert.equal(freshPress('left', [1, 2, 3]), true);
tick(1000);
tick(1000);
tick(1000);
assert.equal(last('telerobot-wrist-pivot-capture-go').detail.phase, 3);
tick(1000);
assert.equal(manager.collectWristPivotPose('left', [3, 2, 3], [0, 0, 0, 1]), true);
now += 1000;
assert.equal(manager.collectWristPivotPose('left', [3.05, 2, 3], [0, 0, 0, 1]), true);
now += 3999;
assert.equal(manager.collectWristPivotPose('left', [3.1, 2, 3], [0, 0, 0, 1]), true);
now += 1;
assert.equal(manager.collectWristPivotPose('left', [3.2, 2, 3], [0, 0, 0, 1]), false);
tick(1);
assert.equal(calibrationPackets().length, 1, 'all phases produce one calibration payload');
assert.equal(calibrationPackets()[0].positions.length, 9);
assert.equal(calibrationPackets()[0].action, undefined, 'calibration never enters robot action packets');
assert.equal(ordinaryPackets().filter((packet) => packet.action === 'reset').length, 0);
assert.equal(ordinaryPackets().filter((packet) => packet.action && packet.action !== 'none').length, 0,
  'primary face-button flow cannot emit a robot action');

const cueValues = events.filter((event) => event.type === 'telerobot-wrist-pivot-capture-countdown')
  .map((event) => event.detail.value);
assert.deepEqual(cueValues, [3, 2, 1, 'HOLD', 3, 2, 1, 3, 2, 1, 3, 2, 1]);
assert.equal(events.filter((event) => event.type === 'telerobot-wrist-pivot-capture-go').length, 3);
assert.deepEqual(audioRecords.map((cue) => cue.frequency), [
  440, 440, 440, 440, 440, 440, 440, 880,
  440, 440, 440, 880,
  440, 440, 440, 880,
]);
assert.equal(audioRecords.filter((cue) => cue.frequency === 440).every((cue) => cue.duration < 0.2), true,
  '3/2/1 cues are short beeps');
assert.equal(audioRecords.filter((cue) => cue.frequency === 880).every((cue) => cue.duration > 0.2), true,
  'GO cue is a distinct longer beep');

// Audio is best-effort: unavailable, throwing, and resume-rejected contexts
// must leave the visual state machine running.
const tickManager = (captureManager, ms) => {
  now += ms;
  const capture = captureManager._wristPivotCapture;
  if (capture && ['countdown', 'go'].includes(capture.stage) && capture.homePose) {
    captureManager.updateWristPivotWorldPose(capture.hand, capture.homePose.position, capture.homePose.rotation);
  }
  const callback = intervals.get(captureManager._wristPivotCaptureTimer);
  assert.ok(callback, 'capture timer exists for audio fallback case');
  callback();
};
const beginGesture = (captureManager, hand = 'left') => {
  assert.equal(captureManager.beginWristPivotCapture(hand), true);
  assert.equal(captureManager.updateWristPivotHomePose(hand, [0, 0, 0], [0, 0, 0, 1]), true);
  captureManager.setWristPivotPrimaryButtonState(hand, false);
  assert.equal(captureManager.handleWristPivotPrimaryButton(hand, livePose([0, 0, 0])), true);
  tickManager(captureManager, 1000);
  tickManager(captureManager, 1000);
  tickManager(captureManager, 1000);
  tickManager(captureManager, 250);
  captureManager.setWristPivotPrimaryButtonState(hand, false);
  assert.equal(captureManager.handleWristPivotPrimaryButton(hand, livePose([0, 0, 0])), true);
};
window.AudioContext = undefined;
const silentManager = new Manager();
silentManager.connectionStatus = Manager.STATUS_CONNECTED;
silentManager.socket = new Socket();
beginGesture(silentManager);
tickManager(silentManager, 1000);
assert.equal(silentManager._wristPivotCapture.stage, 'countdown',
  'missing audio does not abort visual countdown');

window.AudioContext = class ThrowingAudioContext { constructor() { throw new Error('audio blocked'); } };
const throwingManager = new Manager();
throwingManager.connectionStatus = Manager.STATUS_CONNECTED;
throwingManager.socket = new Socket();
beginGesture(throwingManager);
tickManager(throwingManager, 1000);
assert.equal(throwingManager._wristPivotCapture.stage, 'countdown');

class ResumeRejectedAudioContext extends FakeAudioContext {
  constructor() { super(); this.state = 'suspended'; }
  resume() { return Promise.reject(new Error('resume blocked')); }
}
window.AudioContext = ResumeRejectedAudioContext;
const resumeRejectedManager = new Manager();
resumeRejectedManager.connectionStatus = Manager.STATUS_CONNECTED;
resumeRejectedManager.socket = new Socket();
beginGesture(resumeRejectedManager);
tickManager(resumeRejectedManager, 1000);
assert.equal(resumeRejectedManager._wristPivotCapture.stage, 'countdown');

// GO has a deterministic initial tracking grace period, but no pose is
// accepted after the exact capture deadline.
window.AudioContext = undefined;
const graceManager = new Manager();
graceManager.connectionStatus = Manager.STATUS_CONNECTED;
graceManager.socket = new Socket();
beginGesture(graceManager);
tickManager(graceManager, 1000);
tickManager(graceManager, 1000);
tickManager(graceManager, 1000);
tickManager(graceManager, 1000);
assert.equal(graceManager._wristPivotCapture.stage, 'capture');
tickManager(graceManager, 50);
assert.ok(graceManager._wristPivotCapture, '50ms before first pose remains within GO grace');
tickManager(graceManager, 301);
assert.equal(graceManager._wristPivotCapture, null, 'tracking-free capture aborts after 350ms grace');

const deadlineManager = new Manager();
deadlineManager.connectionStatus = Manager.STATUS_CONNECTED;
deadlineManager.socket = new Socket();
beginGesture(deadlineManager);
tickManager(deadlineManager, 1000);
tickManager(deadlineManager, 1000);
tickManager(deadlineManager, 1000);
tickManager(deadlineManager, 1000);
assert.equal(deadlineManager.collectWristPivotPose('left', [0, 0, 0], [0, 0, 0, 1]), true);
now += 5000;
assert.equal(deadlineManager.collectWristPivotPose('left', [1, 0, 0], [0, 0, 0, 1]), false,
  'post-deadline pose is not sampled');

// Invalid samples and transport boundaries abort without sending a second
// solver request.
events.length = 0;
assert.equal(manager.beginWristPivotCapture('right'), true);
assert.equal(manager.updateWristPivotHomePose('right', [0, 0, 0], [0, 0, 0, 1]), true);
manager.setWristPivotPrimaryButtonState('right', false);
assert.equal(manager.handleWristPivotPrimaryButton('right', livePose([0, 0, 0])), true);
tick(1000);
tick(1000);
tick(1000);
tick(250);
manager.setWristPivotPrimaryButtonState('right', false);
assert.equal(manager.handleWristPivotPrimaryButton('right', livePose([0, 0, 0])), true);
tick(1000);
tick(1000);
tick(1000);
tick(1000);
assert.equal(manager.collectWristPivotPose('right', [NaN, 0, 0], [0, 0, 0, 1]), false);
assert.equal(last('telerobot-wrist-pivot-capture-failed').detail.reason, 'invalid tracked pose');
assert.equal(calibrationPackets().length, 1);

assert.equal(manager.beginWristPivotCapture('left'), true);
assert.equal(manager.collectWristPivotPose('left', [0, 0, 0], [0, 0, 0, 1]), false,
  'new capture starts in the HOME wait');
assert.equal(manager.abortWristPivotCapture(null, 'WebSocket closed'), true);
assert.match(last('telerobot-wrist-pivot-capture-failed').detail.reason, /WebSocket closed/);

console.log('B6.1 WebXR calibration capture behavior passed');
