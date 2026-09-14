/* B6.1 HOME readiness, transition cue, and capture gating behavior. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const events = [];
const hapticCalls = [];
const intervalCallbacks = new Map();
const intervalDelays = new Map();
let nextInterval = 1;
let now = 1000;
const sent = [];
const window = {
  location: { origin: 'https://localhost' },
  addEventListener: () => {},
  dispatchEvent: (event) => events.push(event),
  telerobotHaptics: { pulseCalibrationHome: (hand) => hapticCalls.push(hand) },
};
class Socket {
  constructor() { this.readyState = Socket.OPEN; }
  send(value) { sent.push(JSON.parse(value)); }
}
Socket.OPEN = 1;
const context = vm.createContext({
  window,
  WebSocket: Socket,
  performance: { now: () => now },
  setInterval: (callback, delay) => { const id = nextInterval++; intervalCallbacks.set(id, callback); intervalDelays.set(id, delay); return id; },
  clearInterval: (id) => { intervalCallbacks.delete(id); intervalDelays.delete(id); },
  CustomEvent: class CustomEvent { constructor(type, init) { this.type = type; this.detail = init?.detail; } },
  console,
  URL,
});
vm.runInContext(fs.readFileSync('src/telerobot/web_ui/js/websocket-manager.js', 'utf8'), context);
const Manager = vm.runInContext('WebSocketManager', context);
const manager = new Manager();
manager.connectionStatus = Manager.STATUS_CONNECTED;
manager.socket = new Socket();
const livePose = (position, rotation = [0, 0, 0, 1]) => ({
  position,
  rotation,
  capturedAt: now,
});
const freshPress = (position, rotation = [0, 0, 0, 1]) => {
  manager.setWristPivotPrimaryButtonState('right', false);
  return manager.handleWristPivotPrimaryButton('right', livePose(position, rotation));
};

assert.equal(Manager.WRIST_PIVOT_HOME_POSITION_TOLERANCE_M, 0.05);
assert.equal(manager.beginWristPivotCapture('right'), true);
assert.equal(manager.updateWristPivotWorldPose('right', [1, 2, 3], [0, 0, 0, 1]), true);
const capture = manager._wristPivotCapture;
capture.homeCaptured = true;
capture.phase = 2;
capture.stage = 'instruction';

// An obviously misplaced start is blocked without entering countdown.
assert.equal(manager.updateWristPivotCurrentWorldPose('right', [1.25, 2, 3], [0.2, 0.3, 0.4, 0.5]), true);
assert.equal(freshPress([1.25, 2, 3], [0.2, 0.3, 0.4, 0.5]), false);
assert.equal(capture.stage, 'instruction');
assert.equal(events.at(-1).type, 'telerobot-wrist-pivot-home-readiness');
assert.equal(events.at(-1).detail.ready, false);
assert.match(events.at(-1).detail.reason, /MOVE BACK INTO THE BLUE BOX/);
assert.equal(hapticCalls.length, 1, 'initial outside state pulses immediately');
const homePulseTimer = capture.homePulseTimer;
assert.ok(homePulseTimer, 'outside HOME starts a repeat timer');
assert.equal(intervalDelays.get(homePulseTimer), 600, 'HOME repeat cadence is 600 ms');
intervalCallbacks.get(homePulseTimer)();
assert.equal(hapticCalls.length, 2, 'remaining outside repeats the subtle pulse');

// Orientation mismatch alone is ignored; an exactly-boundary position clears.
assert.equal(manager.updateWristPivotWorldPose('right', [1.05, 2, 3], [0.2, 0.3, 0.4, 0.5]), true);
assert.equal(freshPress([1.05, 2, 3], [0.2, 0.3, 0.4, 0.5]), true);
assert.equal(capture.stage, 'countdown');

// Readiness transitions pulse immediately, repeat while outside, reset inside,
// and restart the periodic sequence when the hand leaves HOME again.
capture.stage = 'instruction';
manager.setWristPivotPrimaryButtonState('right', true);
capture.homeInstructionNeedsRelease = true;
assert.equal(manager.handleWristPivotPrimaryButton('right', livePose([1, 2, 3])), false,
  'a button held on instruction entry cannot skip the state');
manager.setWristPivotPrimaryButtonState('right', false);
assert.equal(manager.updateWristPivotCurrentWorldPose('right', [1, 2, 3], [0, 0, 0, 1]), true);
assert.equal(manager.updateWristPivotCurrentWorldPose('right', [1.06, 2, 3], [0, 0, 0, 1]), true);
assert.equal(hapticCalls.length, 3);
const secondPulseTimer = capture.homePulseTimer;
intervalCallbacks.get(secondPulseTimer)();
assert.equal(hapticCalls.length, 4, 'periodic HOME pulse repeats at the intended cadence');
assert.equal(manager.updateWristPivotCurrentWorldPose('right', [1.01, 2, 3], [0, 0, 0, 1]), true);
assert.equal(capture.homePulseTimer, null, 're-entering HOME stops the periodic pulse');
const stoppedCount = hapticCalls.length;
assert.equal(manager.updateWristPivotCurrentWorldPose('right', [1.08, 2, 3], [0, 0, 0, 1]), true);
assert.equal(hapticCalls.length, stoppedCount + 1, 'leaving HOME again produces an immediate cue');
const thirdPulseTimer = capture.homePulseTimer;
intervalCallbacks.get(thirdPulseTimer)();
assert.equal(hapticCalls.length, stoppedCount + 2, 'leaving HOME again restarts periodic pulses');

// Once READY is accepted, countdown and capture do not run HOME checks or
// haptics, and leaving the guide never rejects a valid sample.
assert.equal(manager.updateWristPivotCurrentWorldPose('right', [1.01, 2, 3], [0, 0, 0, 1]), true);
assert.equal(freshPress([1.01, 2, 3]), true);
const cueCountAfterReady = hapticCalls.length;
assert.equal(capture.homePulseTimer, null, 'READY stops HOME periodic haptics immediately');
capture.stage = 'capture';
capture.deadline = now + 5000;
assert.equal(manager.updateWristPivotCurrentWorldPose('right', [4, 5, 6], [0, 0, 0, 1]), true);
assert.equal(manager.collectWristPivotPose('right', [4, 5, 6], [0, 0, 0, 1]), true);
assert.equal(hapticCalls.length, cueCountAfterReady);

// An unavailable current world pose is also blocked before a later gesture.
capture.stage = 'instruction';
assert.equal(manager.clearWristPivotCurrentWorldPose('right'), true);
assert.equal(manager.handleWristPivotPrimaryButton('right', null), false);
assert.equal(capture.stage, 'instruction');
assert.equal(manager.updateWristPivotWorldPose('right', [1.01, 2, 3], [0, 0, 0, 1]), true);
assert.equal(freshPress([1.01, 2, 3]), true);

// HOME readiness is inactive once GO/capture begins; movement is never filtered.
capture.stage = 'capture';
capture.deadline = now + 5000;
capture.positions = [];
assert.equal(manager.collectWristPivotPose('right', [4, 5, 6], [0, 0, 0, 1]), true);
assert.equal(capture.positions.length, 1);
assert.equal(events.filter((event) => event.type === 'telerobot-wrist-pivot-home-readiness').at(-1).detail.ready, true);

console.log('B6.1 HOME readiness behavior passed');
