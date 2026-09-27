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

// E1.3 precision cues use per-direction cooldown namespaces: a legitimate
// second edge inside the generic 250 ms window still gets exactly one cue,
// while same-direction repeats (held-input spam shape) stay gated.
const precisionActuator = actuator();
context.window.telerobotHaptics.registerController('precision-hand', controller('precision-hand', precisionActuator));
context.window.telerobotHaptics.pulsePrecisionFeedback('precision-hand', true);
if (precisionActuator.calls.length !== 1) throw new Error('precision ON edge produced no cue');
advance(100);
context.window.telerobotHaptics.pulsePrecisionFeedback('precision-hand', false);
if (precisionActuator.calls.length !== 2) throw new Error('legitimate precision OFF edge <250ms lost its cue');
if (precisionActuator.calls[0][0] !== 0.5 || precisionActuator.calls[0][1] !== 40) {
  throw new Error('precision ON cue did not use the distinct ON pulse');
}
if (precisionActuator.calls[1][0] !== 0.22 || precisionActuator.calls[1][1] !== 25) {
  throw new Error('precision OFF cue did not use the distinct subtle pulse');
}
advance(100);
context.window.telerobotHaptics.pulsePrecisionFeedback('precision-hand', false);
if (precisionActuator.calls.length !== 2) throw new Error('same-direction precision cue escaped the cooldown');
advance(251);
context.window.telerobotHaptics.pulsePrecisionFeedback('precision-hand', false);
if (precisionActuator.calls.length !== 3) throw new Error('precision cue did not recover after cooldown');
console.log('B4 haptics behavioral checks passed');
