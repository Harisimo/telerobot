// Executable browser-side B3 haptic behavior test; requires only Node.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

let now = 0;
const pulses = [];
const actuator = {
  pulse(intensity, duration) {
    pulses.push({ intensity, duration });
    return Promise.reject(new Error('simulated browser rejection'));
  },
};
const component = {
  hand: 'right',
  getControllerGamepad: () => ({ hapticActuators: [actuator] }),
};
const context = vm.createContext({
  window: {},
  performance: { now: () => now },
  // B3 focuses on primary pulse gating; B4 separately verifies delayed cue
  // components with a deterministic timer queue.
  setTimeout: () => 0,
  console,
});
vm.runInContext(
  fs.readFileSync('src/telerobot/web_ui/js/haptics.js', 'utf8'),
  context,
);

const haptics = context.window.telerobotHaptics;
haptics.registerController('right', component);
haptics.handleEvent({ event: 'ee_clamp', kind: 'boundary', hand: 'right' });
assert.equal(pulses.length, 0, 'workspace clipping is not a step-clamp event');

haptics.handleEvent({ event: 'ee_clamp', kind: 'step', hand: 'right', intensity: 0.3 });
assert.equal(pulses.length, 1, 'actual EE step clamp pulses');
assert.equal(pulses[0].duration, 28);
assert.ok(pulses[0].intensity <= 0.45);

now = 100;
haptics.handleEvent({ event: 'ee_clamp', kind: 'step', hand: 'right' });
assert.equal(pulses.length, 1, 'nearby step event is rate-limited');
now = 250;
haptics.handleEvent({ event: 'ee_clamp', kind: 'step', hand: 'right' });
assert.equal(pulses.length, 2, 'step event resumes after rate limit');

haptics.handleEvent({ event: 'joint_clamp', hand: 'right' });
assert.equal(pulses.length, 2, 'co-firing clamp events share one controller cooldown');
now = 500;
haptics.handleEvent({ event: 'joint_clamp', hand: 'right' });
assert.equal(pulses.length, 3, 'actual joint clamp resumes after cooldown');

haptics.registerController('left', {
  hand: 'left',
  getControllerGamepad: () => ({ hapticActuators: [] }),
});
assert.doesNotThrow(() => haptics.handleEvent({ event: 'joint_clamp', hand: 'left' }));
assert.equal(pulses.length, 3, 'unsupported actuator produces no pulse');
haptics.unregisterController('right', component);
assert.doesNotThrow(() => haptics.handleEvent({ event: 'joint_clamp', hand: 'right' }));
assert.equal(pulses.length, 3, 'unregistered controller produces no pulse');

// Let the rejected pulse promises run through their attached catch handlers.
Promise.resolve().then(() => console.log('B3 haptics Node behavior: OK'));
