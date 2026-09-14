/* Real WebXR haptics behavior checks with a deterministic fake Gamepad. */
const fs = require('fs');
const vm = require('vm');
const source = fs.readFileSync('src/telerobot/web_ui/js/haptics.js', 'utf8');
let now = 0;
const timers = [];
const context = {
  window: {},
  performance: { now: () => now },
  setTimeout: (fn, delay) => timers.push({ fn, at: now + delay }),
};
vm.runInNewContext(source, context, { filename: 'haptics.js' });

function advance(ms) {
  now += ms;
  for (let i = 0; i < timers.length;) {
    if (timers[i].at > now) { i += 1; continue; }
    const timer = timers.splice(i, 1)[0];
    timer.fn();
  }
}

function controller(hand, actuator) {
  return { hand, getControllerGamepad: () => ({ hapticActuators: actuator ? [actuator] : [] }) };
}
function actuator() {
  const calls = [];
  return { calls, pulse: (intensity, duration) => { calls.push([intensity, duration]); return Promise.resolve(); } };
}

const rightActuator = actuator();
context.window.telerobotHaptics.registerController('right', controller('right', rightActuator));
context.window.telerobotHaptics.handleEvent({ event: 'joint_clamp', pattern: 'joint', hand: 'right' });
context.window.telerobotHaptics.handleEvent({ event: 'joint_clamp', pattern: 'joint', hand: 'right' });
if (rightActuator.calls.length !== 1) throw new Error('joint pulse was not rate limited');
advance(251);
context.window.telerobotHaptics.handleEvent({ event: 'joint_clamp', pattern: 'joint', hand: 'right' });
if (rightActuator.calls.length !== 2) throw new Error('joint pulse did not recover after cooldown');

advance(251);
context.window.telerobotHaptics.handleEvent({ event: 'ee_clamp', pattern: 'ee', kind: 'step', hand: 'right' });
advance(100);
if (rightActuator.calls.length !== 4) throw new Error('EE cue did not produce exactly two pulses');

advance(251);
context.window.telerobotHaptics.handleEvent({ event: 'clamp', pattern: 'combined', hand: 'right' });
advance(100);
if (rightActuator.calls.length !== 7) throw new Error('combined cue did not produce exactly three pulses');

const unsupported = controller('left', null);
context.window.telerobotHaptics.registerController('left', unsupported);
context.window.telerobotHaptics.handleEvent({ event: 'joint_clamp', pattern: 'joint', hand: 'left' });
context.window.telerobotHaptics.pulseCalibrationHome('left');
if (timers.length !== 0 || rightActuator.calls.length !== 7) throw new Error('unsupported haptics were not a no-op');
advance(251);
context.window.telerobotHaptics.pulseCalibrationHome('right');
if (rightActuator.calls.length !== 8 || rightActuator.calls[7][0] !== 0.18 || rightActuator.calls[7][1] !== 55) {
  throw new Error('calibration HOME cue did not use the subtle local pulse');
}
console.log('B4 haptics behavioral checks passed');
