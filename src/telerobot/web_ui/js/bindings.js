/**
 * B7 Phase A: configurable controller mapping — browser-side binding resolver.
 *
 * Pure logic only: no websocket, no A-Frame, no DOM dependencies. Loaded as a
 * plain browser script (global `TelerobotBindings`) before controller-axes.js,
 * and loadable in Node vm harnesses the same way.
 *
 * Shape note: one action per input is inherent to the bindings object (each of
 * the 9 input IDs maps to exactly one action ID), so "trigger cannot be both
 * clutch and analog" and "open/close cannot share one input" need no extra
 * rule beyond the compatibility table + the exactly-one-engage check below.
 */

// Engage hysteresis thresholds (fraction of the engage input range).
var ENGAGE_ON_THRESHOLD = 0.6;
var ENGAGE_OFF_THRESHOLD = 0.4;

// Thumbstick Y sign convention: THUMBSTICK_Y_UP_SIGN converts the raw Y axis
// value into "upNormalized" (positive means physically UP) via
// upNormalized = rawY * THUMBSTICK_Y_UP_SIGN.
//
// Chosen value: -1 (WebXR raw gamepad convention: axis[1] negative = up).
// Repo evidence search (`thumbstickmoved`, `axis[1]`, `detail.y` usages in
// src/telerobot/web_ui and A-Frame references) found NO existing Y handling:
// controller-axes.js only ever reads detail.x / axis[0]; nothing in the repo
// reads a thumbstick Y value. So this follows the WebXR/SuperHands raw
// gamepad convention instead of repo evidence. If physical testing shows
// up/down inverted, flip this one constant.
var THUMBSTICK_Y_UP_SIGN = -1;

// Canonical input IDs (9 total).
var INPUT_IDS = [
  'grip',
  'trigger',
  'face_primary',
  'face_secondary',
  'thumbstick_x',
  'thumbstick_left',
  'thumbstick_right',
  'thumbstick_up',
  'thumbstick_down',
];

// Canonical action IDs.
var ACTION_IDS = [
  'none',
  'engage',
  'gripper_analog',
  'gripper_open',
  'gripper_close',
  'wrist_roll_analog',
  'wrist_roll_left',
  'wrist_roll_right',
];

// Canonical scheme names.
var SCHEMES = ['Standard', 'Alternative', 'Custom'];

// Compatibility: input -> allowed actions.
var COMPATIBILITY = {
  grip: ['none', 'engage', 'gripper_open', 'gripper_close'],
  trigger: ['none', 'engage', 'gripper_analog'],
  face_primary: ['none', 'engage', 'gripper_open', 'gripper_close', 'wrist_roll_left', 'wrist_roll_right'],
  face_secondary: ['none', 'engage', 'gripper_open', 'gripper_close', 'wrist_roll_left', 'wrist_roll_right'],
  thumbstick_x: ['none', 'wrist_roll_analog'],
  thumbstick_left: ['none', 'engage', 'gripper_open', 'gripper_close', 'wrist_roll_left', 'wrist_roll_right'],
  thumbstick_right: ['none', 'engage', 'gripper_open', 'gripper_close', 'wrist_roll_left', 'wrist_roll_right'],
  thumbstick_up: ['none', 'engage', 'gripper_open', 'gripper_close', 'wrist_roll_left', 'wrist_roll_right'],
  thumbstick_down: ['none', 'engage', 'gripper_open', 'gripper_close', 'wrist_roll_left', 'wrist_roll_right'],
};

var GRIPPER_TRIGGER_MODE_OPEN = 'Press Trigger to Open';
var GRIPPER_TRIGGER_MODE_CLOSE = 'Press Trigger to Close';

function standardBindings() {
  return {
    grip: 'engage',
    trigger: 'gripper_analog',
    face_primary: 'none',
    face_secondary: 'none',
    thumbstick_x: 'wrist_roll_analog',
    thumbstick_left: 'none',
    thumbstick_right: 'none',
    thumbstick_up: 'none',
    thumbstick_down: 'none',
  };
}

function alternativeBindings() {
  return {
    grip: 'engage',
    trigger: 'none',
    face_primary: 'gripper_close',
    face_secondary: 'gripper_open',
    thumbstick_x: 'wrist_roll_analog',
    thumbstick_left: 'none',
    thumbstick_right: 'none',
    thumbstick_up: 'none',
    thumbstick_down: 'none',
  };
}

function cloneBindings(bindings) {
  var out = {};
  for (var i = 0; i < INPUT_IDS.length; i += 1) {
    out[INPUT_IDS[i]] = bindings ? bindings[INPUT_IDS[i]] : undefined;
  }
  return out;
}

function isCompatible(input, action) {
  var allowed = COMPATIBILITY[input];
  if (!allowed) return false;
  return allowed.indexOf(action) !== -1;
}

/**
 * Validate a bindings object.
 * @param {*} bindings - candidate bindings value
 * @returns {{valid: boolean, errors: Array<{input: string, message: string}>}}
 */
function validateBindings(bindings) {
  var errors = [];
  if (!bindings || typeof bindings !== 'object' || Array.isArray(bindings)) {
    return { valid: false, errors: [{ input: '', message: 'bindings must be a plain object' }] };
  }
  var keys = Object.keys(bindings);
  for (var i = 0; i < INPUT_IDS.length; i += 1) {
    if (!Object.prototype.hasOwnProperty.call(bindings, INPUT_IDS[i])) {
      errors.push({ input: INPUT_IDS[i], message: 'missing input: ' + INPUT_IDS[i] });
    }
  }
  for (var k = 0; k < keys.length; k += 1) {
    if (INPUT_IDS.indexOf(keys[k]) === -1) {
      errors.push({ input: keys[k], message: 'unknown input: ' + keys[k] });
    }
  }
  for (var m = 0; m < INPUT_IDS.length; m += 1) {
    var input = INPUT_IDS[m];
    if (!Object.prototype.hasOwnProperty.call(bindings, input)) continue;
    var action = bindings[input];
    if (ACTION_IDS.indexOf(action) === -1) {
      errors.push({ input: input, message: 'unknown action: ' + String(action) });
    } else if (!isCompatible(input, action)) {
      errors.push({ input: input, message: 'action ' + action + ' is not compatible with input ' + input });
    }
  }
  var engageCount = 0;
  for (var e = 0; e < INPUT_IDS.length; e += 1) {
    if (bindings[INPUT_IDS[e]] === 'engage') engageCount += 1;
  }
  if (engageCount !== 1) {
    errors.push({
      input: '',
      message: 'exactly one input must map to engage, found ' + engageCount,
    });
  }
  // Safety (stick reserve): all four direction predicates read the same
  // stick axes, so a diagonal deflection could fire an engage direction and
  // another direction's action in the same frame. When ANY thumbstick
  // direction holds engage, the whole stick is reserved for the clutch:
  // thumbstick_x and the other three directions must all be none.
  var stickDirections = ['thumbstick_left', 'thumbstick_right', 'thumbstick_up', 'thumbstick_down'];
  var stickEngageInput = null;
  for (var s = 0; s < stickDirections.length; s += 1) {
    if (bindings[stickDirections[s]] === 'engage') stickEngageInput = stickDirections[s];
  }
  if (stickEngageInput !== null) {
    var stickReserved = ['thumbstick_x'].concat(stickDirections);
    for (var t = 0; t < stickReserved.length; t += 1) {
      if (stickReserved[t] !== stickEngageInput && bindings[stickReserved[t]] !== 'none') {
        errors.push({
          input: 'thumbstick_x',
          message: 'thumbstick_x and other thumbstick directions must be none when a thumbstick direction is the engage input',
        });
        break;
      }
    }
  }
  return { valid: errors.length === 0, errors: errors };
}

/**
 * Input currently holding the engage action in a bindings map, or null.
 * Lets callers (e.g. the trigger-as-clutch UI-interaction gate) test the
 * effective engage input without branching on scheme names.
 * @param {*} bindings - candidate bindings map
 * @returns {string|null} the engaged input id, or null when none holds engage
 */
function getEngageInputId(bindings) {
  if (!bindings || typeof bindings !== 'object' || Array.isArray(bindings)) return null;
  for (var i = 0; i < INPUT_IDS.length; i += 1) {
    if (bindings[INPUT_IDS[i]] === 'engage') return INPUT_IDS[i];
  }
  return null;
}

// Fallback log de-dupe: one console.warn per distinct invalid signature so a
// per-frame resolver path cannot spam the console.
var _loggedFallbackSignatures = {};

function _fallbackSignature(scheme, bindings) {
  var encoded;
  try {
    encoded = JSON.stringify(bindings === undefined ? null : bindings);
  } catch (_) {
    encoded = String(bindings);
  }
  return String(scheme) + '|' + encoded;
}

function _warnFallbackOnce(scheme, bindings, errors) {
  var signature = _fallbackSignature(scheme, bindings);
  if (_loggedFallbackSignatures[signature]) return;
  _loggedFallbackSignatures[signature] = true;
  try {
    console.warn('[bindings] invalid control bindings, using Standard preset:', signature,
      errors && errors.length ? errors : '');
  } catch (_) { /* logging must never break teleop */ }
}

function _clearFallbackLogForTests() {
  _loggedFallbackSignatures = {};
}

/**
 * Resolve the effective config for a scheme + bindings pair.
 * Invalid Custom maps fall back to the ENTIRE Standard preset (never partial).
 * @param {*} scheme - 'Standard' | 'Alternative' | 'Custom' (anything else => Standard fallback)
 * @param {*} bindings - candidate bindings (only used for Custom)
 * @returns {{scheme: string, bindings: object, fallback: boolean, errors: Array}}
 */
function resolveEffectiveConfig(scheme, bindings) {
  if (SCHEMES.indexOf(scheme) === -1) {
    _warnFallbackOnce(scheme, bindings, []);
    return { scheme: 'Standard', bindings: standardBindings(), fallback: true, errors: [] };
  }
  if (scheme === 'Standard') {
    return { scheme: 'Standard', bindings: standardBindings(), fallback: false, errors: [] };
  }
  if (scheme === 'Alternative') {
    return { scheme: 'Alternative', bindings: alternativeBindings(), fallback: false, errors: [] };
  }
  var result = validateBindings(bindings);
  if (result.valid) {
    return { scheme: 'Custom', bindings: cloneBindings(bindings), fallback: false, errors: [] };
  }
  _warnFallbackOnce(scheme, bindings, result.errors);
  return { scheme: 'Standard', bindings: standardBindings(), fallback: true, errors: result.errors };
}

// Strict malformed-input policy (fail NEUTRAL, never engage/command motion):
// only well-typed, finite, in-range values are accepted. Boolean inputs
// accept only typeof === 'boolean' (strict-pressed helper below); analog
// inputs accept only typeof === 'number' && Number.isFinite(v) within range
// plus a 1e-6 float-rounding epsilon band clamped into range. Anything else
// (NaN, Infinity, undefined, null, strings, arrays, objects, out-of-range)
// is malformed and neutralizes: trigger contributes 0 to engage evaluation,
// the analog gripper output is exactly 0.5, joystick axes are exactly 0,
// and digital direction predicates see no deflection.
var ANALOG_EPSILON = 1e-6;

function _strictPressed(value) {
  return value === true;
}

// Returns the sanitized trigger value in [0,1], or null when malformed.
function _sanitizeTrigger(value) {
  if (typeof value !== 'number' || !Number.isFinite(value)) return null;
  if (value >= 0 && value <= 1) return value;
  if (value > -ANALOG_EPSILON && value < 0) return 0;
  if (value > 1 && value < 1 + ANALOG_EPSILON) return 1;
  return null;
}

// Returns the sanitized axis value in [-1,1], or null when malformed.
function _sanitizeAxis(value) {
  if (typeof value !== 'number' || !Number.isFinite(value)) return null;
  if (value >= -1 && value <= 1) return value;
  if (value > -1 - ANALOG_EPSILON && value < -1) return -1;
  if (value > 1 && value < 1 + ANALOG_EPSILON) return 1;
  return null;
}

function _normalizeTriggerMode(mode) {
  if (mode === GRIPPER_TRIGGER_MODE_CLOSE) return GRIPPER_TRIGGER_MODE_CLOSE;
  return GRIPPER_TRIGGER_MODE_OPEN;
}

function _sameBindings(a, b) {
  for (var i = 0; i < INPUT_IDS.length; i += 1) {
    if (a[INPUT_IDS[i]] !== b[INPUT_IDS[i]]) return false;
  }
  return true;
}

// Engage input value in [0, 1]-ish range for the single input mapped to engage.
// Malformed inputs neutralize to 0 (never engage).
function _engageInputValue(boundInput, physical) {
  var grip = _strictPressed(physical.grip);
  var sanitizedTrigger = _sanitizeTrigger(physical.trigger);
  var rawTrigger = sanitizedTrigger === null ? 0 : sanitizedTrigger;
  var buttonA = _strictPressed(physical.buttonA);
  var buttonB = _strictPressed(physical.buttonB);
  var sanitizedX = _sanitizeAxis(physical.joystickX);
  var sanitizedY = _sanitizeAxis(physical.joystickY);
  var x = sanitizedX === null ? 0 : sanitizedX;
  var y = sanitizedY === null ? 0 : sanitizedY;
  var upNormalized = y * THUMBSTICK_Y_UP_SIGN;
  switch (boundInput) {
    case 'grip': return grip ? 1 : 0;
    case 'trigger': return rawTrigger;
    case 'face_primary': return buttonA ? 1 : 0;
    case 'face_secondary': return buttonB ? 1 : 0;
    case 'thumbstick_left': return Math.max(0, -x);
    case 'thumbstick_right': return Math.max(0, x);
    case 'thumbstick_up': return Math.max(0, upNormalized);
    case 'thumbstick_down': return Math.max(0, -upNormalized);
    default: return 0;
  }
}

// Whether a digital-action input is currently active. Face buttons and grip
// use their pressed boolean; directional thumbstick inputs use magnitude.
function _digitalActive(input, physical) {
  var grip = _strictPressed(physical.grip);
  var buttonA = _strictPressed(physical.buttonA);
  var buttonB = _strictPressed(physical.buttonB);
  var sanitizedX = _sanitizeAxis(physical.joystickX);
  var sanitizedY = _sanitizeAxis(physical.joystickY);
  var x = sanitizedX === null ? 0 : sanitizedX;
  var y = sanitizedY === null ? 0 : sanitizedY;
  var upNormalized = y * THUMBSTICK_Y_UP_SIGN;
  switch (input) {
    case 'grip': return grip;
    case 'face_primary': return buttonA;
    case 'face_secondary': return buttonB;
    case 'thumbstick_left': return Math.max(0, -x) >= 0.5;
    case 'thumbstick_right': return Math.max(0, x) >= 0.5;
    case 'thumbstick_up': return Math.max(0, upNormalized) >= 0.5;
    case 'thumbstick_down': return Math.max(0, -upNormalized) >= 0.5;
    default: return false;
  }
}

/**
 * Create an independent runtime binding resolver.
 * @returns resolver with setConfig/sample/forceRelease/getEffectiveConfig/isFallbackActive/getValidationErrors
 */
function createResolver() {
  var effective = resolveEffectiveConfig('Standard', undefined);
  var gripperTriggerMode = GRIPPER_TRIGGER_MODE_OPEN;
  var engaged = false;
  // Initial state: disengaged with the fresh-engage latch set, so a stale
  // held input can never engage before it has been seen released once.
  var requireFreshEngage = true;
  // Gripper continuity across effective mapping changes (see setConfig):
  // snapshot of the last emitted gripper value plus the gripper-relevant
  // physical signature at that time. While the signature is unchanged the
  // held snapshot is emitted instead of the new mapping's synthesized
  // value, so the mapping change itself never commands the gripper.
  var lastTriggerOut = 0.5;
  var lastGripperSig = null;
  var gripperHold = null;
  // Analog trigger movement needed to count as "input changed" for the
  // continuity hold above. Digital gripper inputs use exact comparison.
  var GRIPPER_HOLD_TRIGGER_EPSILON = 0.001;
  // Thumbstick axis movement needed to count as "input changed" for the
  // continuity hold. The stick axes feed the digital open/close and
  // stick-engage actions, so any real stick motion must release the hold;
  // sub-epsilon wiggle cannot change digital synthesis (0.5 threshold), so
  // holding through it is correct.
  var GRIPPER_HOLD_STICK_EPSILON = 0.001;

  function _gripperSignature(physical) {
    var input = physical || {};
    var sigTrigger = _sanitizeTrigger(input.trigger);
    var sigX = _sanitizeAxis(input.joystickX);
    var sigY = _sanitizeAxis(input.joystickY);
    return {
      // Malformed trigger neutralizes to the 0.5 hold-neutral in the analog
      // gripper output; the engage evaluation uses 0 for the same input.
      // The signature tracks the sanitized trigger (malformed => 0.5, the
      // emitted gripper value) so unchanged malformed input holds steady.
      trigger: sigTrigger === null ? 0.5 : sigTrigger,
      buttonA: _strictPressed(input.buttonA),
      buttonB: _strictPressed(input.buttonB),
      grip: _strictPressed(input.grip),
      // Sanitized thumbstick axes (malformed => neutral 0): the digital
      // open/close actions can be mapped to thumbstick directions, so stick
      // motion must release the hold and apply the new mapping's synthesis.
      joystickX: sigX === null ? 0 : sigX,
      joystickY: sigY === null ? 0 : sigY,
    };
  }

  function _sameGripperSignature(a, b) {
    if (!a || !b) return false;
    return Math.abs(a.trigger - b.trigger) <= GRIPPER_HOLD_TRIGGER_EPSILON
      && a.buttonA === b.buttonA
      && a.buttonB === b.buttonB
      && a.grip === b.grip
      && Math.abs(a.joystickX - b.joystickX) <= GRIPPER_HOLD_STICK_EPSILON
      && Math.abs(a.joystickY - b.joystickY) <= GRIPPER_HOLD_STICK_EPSILON;
  }

  function findBoundInput(action) {
    for (var i = 0; i < INPUT_IDS.length; i += 1) {
      if (effective.bindings[INPUT_IDS[i]] === action) return INPUT_IDS[i];
    }
    return null;
  }

  function inputsForAction(action) {
    var out = [];
    for (var i = 0; i < INPUT_IDS.length; i += 1) {
      if (effective.bindings[INPUT_IDS[i]] === action) out.push(INPUT_IDS[i]);
    }
    return out;
  }

  return {
    setConfig: function (config) {
      var next = resolveEffectiveConfig(
        config && config.scheme,
        config && config.bindings
      );
      var nextMode = _normalizeTriggerMode(config && config.gripper_trigger_mode);
      var mappingChanged = next.scheme !== effective.scheme
        || !_sameBindings(next.bindings, effective.bindings);
      var forcedRelease = false;
      if (mappingChanged) {
        // Gripper continuity rule: snapshot the current gripper output and
        // the gripper-relevant physical signature (trigger, buttonA,
        // buttonB, grip, joystickX, joystickY). While that signature is
        // unchanged, sample() emits
        // the snapshot instead of the new mapping's synthesized gripper
        // value, so switching e.g. Alternative (rest 0.5) -> Standard (raw
        // 0.0) emits no 0.5->0.0 step the backend would read as a full-scale
        // close velocity. The gate covers ONLY the gripper output: engage
        // state and the roll output always follow the new mapping. Draft-only
        // changes (changed===false, e.g. gripper_trigger_mode) never arm it.
        // No prior sample yet (lastGripperSig null): nothing to hold, so the
        // gate stays disarmed.
        // Clutch-pin precedence: when the NEW mapping pins the trigger as
        // the engage input, its only valid output is the 0.5 hold-neutral.
        // Arming a stale pre-change analog value here would transmit a
        // meaningless gripper command the user cannot be commanding (the
        // trigger is the clutch), so the hold stays disarmed and sample()
        // synthesizes the 0.5 pin immediately. 0.5 is the hold-position
        // neutral, so snapping to it commands no motion.
        if (lastGripperSig !== null && next.bindings.trigger !== 'engage') {
          gripperHold = {
            value: lastTriggerOut,
            sig: {
              trigger: lastGripperSig.trigger,
              buttonA: lastGripperSig.buttonA,
              buttonB: lastGripperSig.buttonB,
              grip: lastGripperSig.grip,
              joystickX: lastGripperSig.joystickX,
              joystickY: lastGripperSig.joystickY,
            },
          };
        } else {
          gripperHold = null;
        }
        // Fresh engage on ANY effective mapping change: even when currently
        // disengaged, a physically-held new engage input must first read
        // at/below the release threshold before it can engage. When engaged,
        // the resolver also performs the forced logical release itself; the
        // caller observes forcedRelease and runs its release handler before
        // the next packet.
        requireFreshEngage = true;
        if (engaged) {
          engaged = false;
          forcedRelease = true;
        }
      }
      effective = next;
      gripperTriggerMode = nextMode;
      return { changed: mappingChanged, forcedRelease: forcedRelease };
    },

    sample: function (physical) {
      var input = physical || {};
      var engageInput = findBoundInput('engage');
      var value = engageInput ? _engageInputValue(engageInput, input) : 0;

      // Gripper trigger synthesis FIRST, before any engage state mutation:
      // if synthesis throws, the component catch path keeps the previous
      // isGrabbing and no partially-mutated engage state or lost edge can
      // result. Engage transitions are applied LAST below with identical
      // 0.6/0.4 hysteresis and fresh-latch semantics.
      var triggerOut;
      if (effective.bindings.trigger === 'engage') {
        // Rule: the trigger cannot also drive the gripper while it is the
        // engage input; hold-neutral so it never moves the gripper.
        triggerOut = 0.5;
      } else if (inputsForAction('gripper_analog').length > 0) {
        // Only `trigger` may carry gripper_analog (compatibility table), so
        // this is the exact Standard/analog pass-through path. Malformed
        // trigger neutralizes to exactly 0.5 (no motion), never 0.
        var sanitizedAnalog = _sanitizeTrigger(input.trigger);
        triggerOut = sanitizedAnalog === null ? 0.5 : sanitizedAnalog;
      } else {
        var openInputs = inputsForAction('gripper_open');
        var closeInputs = inputsForAction('gripper_close');
        var openActive = openInputs.some(function (entry) { return _digitalActive(entry, input); });
        var closeActive = closeInputs.some(function (entry) { return _digitalActive(entry, input); });
        if (openActive && closeActive) {
          triggerOut = 0.5;
        } else if (openActive) {
          // The direction flip uses the current effective
          // gripper_trigger_mode so the logical open/close actions mean the
          // same thing regardless of that preference.
          triggerOut = gripperTriggerMode === GRIPPER_TRIGGER_MODE_OPEN ? 1.0 : 0.0;
        } else if (closeActive) {
          triggerOut = gripperTriggerMode === GRIPPER_TRIGGER_MODE_OPEN ? 0.0 : 1.0;
        } else {
          triggerOut = 0.5;
        }
      }

      // Gripper continuity hold (armed by setConfig on effective mapping
      // changes only): while the gripper-relevant physical signature is
      // unchanged, emit the pre-change snapshot so the change itself never
      // steps the gripper. Any signature change resumes normal synthesis.
      // Engage state and roll output are never gated.
      var gripperSig = _gripperSignature(input);
      if (gripperHold !== null) {
        if (_sameGripperSignature(gripperSig, gripperHold.sig)) {
          triggerOut = gripperHold.value;
        } else {
          gripperHold = null;
        }
      }

      // Wrist roll synthesis. Digital wins over analog; both directions
      // active cancel to 0. No deadzone/rate/limits here: the backend owns
      // those (vr_processor deadzone + rate + limits).
      var rollOut;
      var leftActive = inputsForAction('wrist_roll_left')
        .some(function (entry) { return _digitalActive(entry, input); });
      var rightActive = inputsForAction('wrist_roll_right')
        .some(function (entry) { return _digitalActive(entry, input); });
      if (leftActive && rightActive) {
        rollOut = 0;
      } else if (leftActive) {
        rollOut = -1.0;
      } else if (rightActive) {
        rollOut = 1.0;
      } else if (effective.bindings.thumbstick_x === 'wrist_roll_analog') {
        // Malformed joystickX neutralizes to exactly 0 (no roll command).
        var sanitizedRoll = _sanitizeAxis(input.joystickX);
        rollOut = sanitizedRoll === null ? 0 : sanitizedRoll;
      } else {
        rollOut = 0;
      }

      // Engage state transitions LAST so a thrown synthesis above cannot
      // leave partially-mutated engage state behind. Exact edge semantics:
      // engage at >= 0.6, release at <= 0.4, fresh latch until the bound
      // input reads at/below the release threshold once.
      var engageRising = false;
      var engageFalling = false;
      if (engaged) {
        if (value <= ENGAGE_OFF_THRESHOLD) {
          engaged = false;
          engageFalling = true;
        }
      } else if (requireFreshEngage) {
        // Engage is impossible until the bound input reads at/below the
        // release threshold once; then normal hysteresis resumes.
        if (value <= ENGAGE_OFF_THRESHOLD) requireFreshEngage = false;
      } else if (value >= ENGAGE_ON_THRESHOLD) {
        engaged = true;
        engageRising = true;
      }

      lastTriggerOut = triggerOut;
      lastGripperSig = gripperSig;

      return {
        enabled: engaged,
        trigger: triggerOut,
        joystickX: rollOut,
        engageRising: engageRising,
        engageFalling: engageFalling,
      };
    },

    forceRelease: function (/* reason */) {
      if (!engaged) {
        requireFreshEngage = true;
        return false;
      }
      engaged = false;
      requireFreshEngage = true;
      return true;
    },

    getEngageInputId: function () {
      return getEngageInputId(effective.bindings);
    },

    isTriggerEngage: function () {
      return getEngageInputId(effective.bindings) === 'trigger';
    },

    getEffectiveConfig: function () {
      return {
        scheme: effective.scheme,
        bindings: cloneBindings(effective.bindings),
        gripper_trigger_mode: gripperTriggerMode,
      };
    },

    isFallbackActive: function () {
      return effective.fallback === true;
    },

    getValidationErrors: function () {
      return (effective.errors || []).slice();
    },
  };
}

var TelerobotBindings = {
  INPUT_IDS: INPUT_IDS.slice(),
  ACTION_IDS: ACTION_IDS.slice(),
  SCHEMES: SCHEMES.slice(),
  COMPATIBILITY: COMPATIBILITY,
  ENGAGE_ON_THRESHOLD: ENGAGE_ON_THRESHOLD,
  ENGAGE_OFF_THRESHOLD: ENGAGE_OFF_THRESHOLD,
  THUMBSTICK_Y_UP_SIGN: THUMBSTICK_Y_UP_SIGN,
  GRIPPER_TRIGGER_MODE_OPEN: GRIPPER_TRIGGER_MODE_OPEN,
  GRIPPER_TRIGGER_MODE_CLOSE: GRIPPER_TRIGGER_MODE_CLOSE,
  standardBindings: standardBindings,
  alternativeBindings: alternativeBindings,
  cloneBindings: cloneBindings,
  getEngageInputId: getEngageInputId,
  isCompatible: isCompatible,
  validateBindings: validateBindings,
  resolveEffectiveConfig: resolveEffectiveConfig,
  createResolver: createResolver,
  createBindingResolver: createResolver,
  _clearFallbackLogForTests: _clearFallbackLogForTests,
};

(function (root) {
  try {
    root.TelerobotBindings = TelerobotBindings;
  } catch (_) { /* non-fatal in restricted contexts */ }
  if (typeof module !== 'undefined' && module && module.exports) {
    module.exports = TelerobotBindings;
  }
})(typeof globalThis !== 'undefined' ? globalThis : this);
