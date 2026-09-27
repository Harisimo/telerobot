/**
 * B7 Phase A: configurable controller mapping — browser-side binding resolver.
 *
 * Pure logic only: no websocket, no A-Frame, no DOM dependencies. Loaded as a
 * plain browser script (global `TelerobotBindings`) before controller-axes.js,
 * and loadable in Node vm harnesses the same way.
 *
 * Shape note: one action per input is inherent to the bindings object (each of
 * the 6 input IDs maps to exactly one action ID), so "trigger cannot be both
 * clutch and analog" and "open/close cannot share one input" need no extra
 * rule beyond the compatibility table + the exactly-one-engage check below.
 * There is no global clutch selector: engage (Clutch) is an ordinary action
 * on eligible inputs only (grip, trigger, face_primary, face_secondary).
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

// Canonical input IDs (6 total, in UI order). The thumbstick is two analog
// axes: thumbstick_y (Up / Down) and thumbstick_x (Left / Right, id kept
// stable across the round-3 reshape).
var INPUT_IDS = [
  'grip',
  'trigger',
  'face_primary',
  'face_secondary',
  'thumbstick_y',
  'thumbstick_x',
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
  'precision_toggle',
];

// Canonical scheme names.
var SCHEMES = ['Standard', 'Alternative', 'Custom'];

// Compatibility: input -> allowed actions. Engage (Clutch) is an ordinary
// action on eligible inputs only (grip, trigger, faces); the thumbstick
// rows are exactly two analog axes with no engage and no digital
// pseudo-buttons. Grip offers gripper_analog: Meta Quest Grip/squeeze
// confirmed analog 0.0-1.0 (no longer evidence-pending).
//
// Compatibility-table seam: a future base_rotation_analog action can be
// added to either axis here with one tuple entry + label + synthesis,
// without redesigning Custom mappings.
var COMPATIBILITY = {
  grip: ['none', 'engage', 'gripper_analog', 'precision_toggle'],
  trigger: ['none', 'engage', 'gripper_analog', 'precision_toggle'],
  face_primary: ['none', 'engage', 'gripper_open', 'gripper_close', 'wrist_roll_left', 'wrist_roll_right', 'precision_toggle'],
  face_secondary: ['none', 'engage', 'gripper_open', 'gripper_close', 'wrist_roll_left', 'wrist_roll_right', 'precision_toggle'],
  thumbstick_y: ['none', 'gripper_analog', 'wrist_roll_analog', 'precision_toggle'],
  thumbstick_x: ['none', 'gripper_analog', 'wrist_roll_analog', 'precision_toggle'],
};

// Analog actions: duplicate holders are LEGAL (resolved at runtime by
// deterministic per-action analog arbitration in createResolver). Kept as
// the action list for arbitration/UI metadata; only exactly-one-engage is
// a uniqueness rule.
var ANALOG_ACTIONS = ['gripper_analog', 'wrist_roll_analog'];

var GRIPPER_TRIGGER_MODE_OPEN = 'Press Trigger to Open';
var GRIPPER_TRIGGER_MODE_CLOSE = 'Press Trigger to Close';

function standardBindings() {
  return {
    grip: 'engage',
    trigger: 'gripper_analog',
    face_primary: 'precision_toggle',
    face_secondary: 'none',
    thumbstick_y: 'none',
    thumbstick_x: 'wrist_roll_analog',
  };
}

function alternativeBindings() {
  return {
    grip: 'engage',
    trigger: 'precision_toggle',
    face_primary: 'wrist_roll_right',
    face_secondary: 'wrist_roll_left',
    thumbstick_y: 'gripper_analog',
    thumbstick_x: 'none',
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
  // Duplicate non-Clutch (analog) holders are legal: deterministic
  // per-action arbitration in the resolver picks the owner at runtime.
  // Exactly-one-engage is the ONLY hard uniqueness rule.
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

// E1 session-global Precision Mode: ONE toggle shared by both hand
// resolvers in this browser session. Toggling from either hand slows both
// arms; the binding persists, the active state never does (page load starts
// OFF, lifecycle boundaries reset to OFF, never persisted across restarts).
var _precisionActive = false;
var _precisionListeners = [];

function isPrecisionActive() {
  return _precisionActive === true;
}

function _setPrecisionActive(active) {
  var next = active === true;
  if (next === _precisionActive) return false;
  _precisionActive = next;
  for (var i = 0; i < _precisionListeners.length; i += 1) {
    try {
      _precisionListeners[i](_precisionActive);
    } catch (_) { /* listener failures must never break sampling */ }
  }
  return true;
}

function _resetPrecisionState() {
  _setPrecisionActive(false);
}

// Subscribe to session-global precision changes (UI status text).
// Returns an unsubscribe function. Best-effort; never affects control.
function onPrecisionChange(callback) {
  if (typeof callback !== 'function') return function () {};
  _precisionListeners.push(callback);
  return function () {
    var index = _precisionListeners.indexOf(callback);
    if (index !== -1) _precisionListeners.splice(index, 1);
  };
}

function _resetPrecisionForTests() {
  _precisionListeners = [];
  _resetPrecisionState();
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
// and digital grip/face predicates see no press.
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
// Malformed inputs neutralize to 0 (never engage). Only grip, trigger, and
// the face buttons can carry engage (compatibility table); the thumbstick
// axes never can, so there are no axis arms here.
function _engageInputValue(boundInput, physical) {
  var grip = _strictPressed(physical.grip);
  var sanitizedTrigger = _sanitizeTrigger(physical.trigger);
  var rawTrigger = sanitizedTrigger === null ? 0 : sanitizedTrigger;
  var buttonA = _strictPressed(physical.buttonA);
  var buttonB = _strictPressed(physical.buttonB);
  switch (boundInput) {
    case 'grip': return grip ? 1 : 0;
    case 'trigger': return rawTrigger;
    case 'face_primary': return buttonA ? 1 : 0;
    case 'face_secondary': return buttonB ? 1 : 0;
    default: return 0;
  }
}

// Whether a digital-action input is currently active. Grip and the face
// buttons use their pressed boolean. The thumbstick axes carry analog
// actions only, so there are no axis arms here.
function _digitalActive(input, physical) {
  var grip = _strictPressed(physical.grip);
  var buttonA = _strictPressed(physical.buttonA);
  var buttonB = _strictPressed(physical.buttonB);
  switch (input) {
    case 'grip': return grip;
    case 'face_primary': return buttonA;
    case 'face_secondary': return buttonB;
    default: return false;
  }
}

// Clamp a unit-range value into [0, 1]; used for axis-derived gripper units.
function _clampUnit(value) {
  if (value < 0) return 0;
  if (value > 1) return 1;
  return value;
}

// Per-source meaningful-change threshold for duplicate-analog arbitration
// (output units: gripper wire [0,1] / roll wire [-1,1]).
// Chosen value: 0.01 (1% of range). It sits 10x above the 0.001
// gripper-continuity hold epsilons (sub-epsilon stick/trigger wiggle must
// never steal ownership) and 10000x above the 1e-6 float-sanitizer band
// (which only absorbs float-rounding at the range edges), while staying far
// below any intentional motion. Sub-epsilon noise never steals; any
// intentional move (>1% range) always claims/steals. Deliberately NOT the
// hold epsilons or the sanitizer band.
var ANALOG_SOURCE_EPSILON = 0.01;

// Holder (first in INPUT_IDS order) of an analog action in a bindings map,
// or null. Kept for single-holder fast paths and metadata; multi-holder
// maps use deterministic arbitration below.
function _analogHolder(bindings, action) {
  for (var i = 0; i < INPUT_IDS.length; i += 1) {
    if (bindings[INPUT_IDS[i]] === action) return INPUT_IDS[i];
  }
  return null;
}

// Synthesized gripper contribution of one holder input (number or null when
// the source is malformed/absent). Output-domain units: the exact value
// that source would emit if it owned the action.
function _gripperSourceValue(holder, input) {
  if (holder === 'grip') {
    var sanitizedGrip = _sanitizeTrigger(input.gripAnalog);
    return sanitizedGrip === null ? null : sanitizedGrip;
  }
  if (holder === 'trigger') {
    var sanitizedAnalog = _sanitizeTrigger(input.trigger);
    return sanitizedAnalog === null ? null : sanitizedAnalog;
  }
  if (holder === 'thumbstick_x') {
    var sanitizedGX = _sanitizeAxis(input.joystickX);
    return sanitizedGX === null ? null : _clampUnit((sanitizedGX + 1) / 2);
  }
  if (holder === 'thumbstick_y') {
    var sanitizedGY = _sanitizeAxis(input.joystickY);
    return sanitizedGY === null
      ? null
      : _clampUnit((sanitizedGY * THUMBSTICK_Y_UP_SIGN + 1) / 2);
  }
  return null;
}

// Synthesized roll contribution of one holder input (number or null when
// the source is malformed/absent). Output-domain units: the exact value
// that source would emit if it owned the action.
function _rollSourceValue(holder, input) {
  if (holder === 'thumbstick_x') {
    var sanitizedRollX = _sanitizeAxis(input.joystickX);
    return sanitizedRollX === null ? null : sanitizedRollX;
  }
  if (holder === 'thumbstick_y') {
    var sanitizedRollY = _sanitizeAxis(input.joystickY);
    return sanitizedRollY === null ? null : sanitizedRollY * THUMBSTICK_Y_UP_SIGN;
  }
  return null;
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
  // continuity hold. The stick axes feed the analog gripper/roll actions,
  // so any real stick motion must release the hold; sub-epsilon wiggle
  // cannot change analog synthesis, so holding through it is correct.
  var GRIPPER_HOLD_STICK_EPSILON = 0.001;

  // Deterministic per-action analog arbitration (duplicate holders legal).
  // Per action: {owner: input id or null, last: {input: last sanitized
  // output-domain value, null = not yet observed}, digitalActive: whether a
  // digital gripper command is currently held (gripper only; roll has no
  // digital-interrupt flag)}. First sample after reset/config change
  // establishes baselines WITHOUT claiming ownership (no-owner output is
  // neutral). A source meaningfully changes when |now-last| >
  // ANALOG_SOURCE_EPSILON; the last mover in INPUT_IDS order becomes owner.
  // Owner keeps controlling until another source moves. Owner malformed =>
  // output neutral + ownership cleared (no claim on that tick even if
  // others moved; baselines still advance). A held digital gripper command
  // clears the owner on its rising edge, wins the output while held, and
  // keeps the per-source baselines current without claiming; the release
  // tick emits exactly neutral and the next analog owner must move
  // deliberately to reacquire (see the sample() gripper synthesis).
  var gripperArb = { owner: null, last: {}, digitalActive: false };
  var rollArb = { owner: null, last: {} };

  // E1 precision-toggle edge state (per resolver; the ACTIVE level itself
  // is the module-shared session-global above). The input starts un-rearmed
  // and stays un-rearmed across effective mapping changes until it reads
  // neutral once, so no mapping/preset change can synthesize a toggle.
  var precisionPrevLevel = false;
  var precisionNeedsNeutral = true;
  var precisionLatch = { triggerHeld: false, stickHeld: false };
  var precisionTriggerUiRearm = false;
  var precisionInhibited = false;
  // E1.3 suspension inhibit (UI interaction / mapping-editor open): while
  // set, precision-bound inputs track levels/latches normally but never
  // toggle the session-global and never emit an edge. Set per sample by the
  // component BEFORE sampling (see setPrecisionInhibited).
  // E1.5 UI-consumed trigger rearm: while the trigger is bound to
  // precision_toggle and the component reports the press UI-consumed
  // (physical.triggerUiConsumed === true), the trigger counts as released
  // for precision and arms this trigger-only neutral gate, which clears
  // solely on a valid read at/below the OFF threshold. Other
  // precision-bound inputs are unaffected (no global needsNeutral).

  // Combined pressed level over all precision_toggle-bound inputs. Digital
  // inputs use their pressed boolean; trigger analog reuses the engage
  // hysteresis band (>= ON latches, <= OFF releases); stick analog uses the
  // magnitude band over each bound axis (no direction special-case).
  // Malformed analog input neutralizes (clears its latch, no press).
  function _precisionLevel(physical, boundInputs) {
    var level = false;
    var stickMag = null;
    var triggerBound = false;
    var stickBound = false;
    for (var i = 0; i < boundInputs.length; i += 1) {
      var entry = boundInputs[i];
      if (entry === 'grip' || entry === 'face_primary' || entry === 'face_secondary') {
        if (_digitalActive(entry, physical)) level = true;
      } else if (entry === 'trigger') {
        triggerBound = true;
        var trig = _sanitizeTrigger(physical.trigger);
        var triggerConsumed = physical.triggerUiConsumed === true;
        if (trig === null) {
          precisionLatch.triggerHeld = false;
        } else if (trig <= ENGAGE_OFF_THRESHOLD) {
          precisionLatch.triggerHeld = false;
          precisionTriggerUiRearm = false;
        } else if (triggerConsumed) {
          // E1.5: a UI-consumed press counts as released for precision
          // (never an edge) and arms the trigger-only rearm gate, which a
          // later valid neutral read clears (branch above).
          precisionLatch.triggerHeld = false;
          precisionTriggerUiRearm = true;
        } else if (precisionTriggerUiRearm) {
          // Held through a UI-consumed press: still re-arming, no edge.
          precisionLatch.triggerHeld = false;
        } else if (trig >= ENGAGE_ON_THRESHOLD) {
          precisionLatch.triggerHeld = true;
        }
      } else if (entry === 'thumbstick_x' || entry === 'thumbstick_y') {
        stickBound = true;
        var axis = entry === 'thumbstick_x'
          ? _sanitizeAxis(physical.joystickX)
          : _sanitizeAxis(physical.joystickY);
        if (axis !== null) {
          var mag = Math.abs(axis);
          stickMag = stickMag === null ? mag : Math.max(stickMag, mag);
        }
      }
    }
    // Latches belong to the current binding: an unbound source holds
    // nothing, and malformed input on every bound axis fails neutral.
    if (!triggerBound) {
      precisionLatch.triggerHeld = false;
      precisionTriggerUiRearm = false;
    } else if (precisionLatch.triggerHeld) {
      level = true;
    }
    if (!stickBound) {
      precisionLatch.stickHeld = false;
    } else {
      if (stickMag === null) {
        precisionLatch.stickHeld = false;
      } else if (stickMag >= ENGAGE_ON_THRESHOLD) {
        precisionLatch.stickHeld = true;
      } else if (stickMag <= ENGAGE_OFF_THRESHOLD) {
        precisionLatch.stickHeld = false;
      }
      if (precisionLatch.stickHeld) level = true;
    }
    return level;
  }

  function _clearAnalogArbitration() {
    gripperArb = { owner: null, last: {}, digitalActive: false };
    rollArb = { owner: null, last: {} };
  }

  function _isArbBaseline(state, holders) {
    for (var i = 0; i < holders.length; i += 1) {
      if (Object.prototype.hasOwnProperty.call(state.last, holders[i])) return false;
    }
    return true;
  }

  // Returns the wire value for a multi-holder action, or null-neutral
  // sentinel handling by the caller. Mutates state (baselines/owner).
  // neutralValue: 0.5 for gripper, 0 for roll.
  function _arbitrateAnalog(state, holders, curValues, neutralValue) {
    // Baseline tick: record first observations, claim nothing, emit neutral.
    if (_isArbBaseline(state, holders)) {
      for (var b = 0; b < holders.length; b += 1) {
        var hb = holders[b];
        state.last[hb] = (curValues[hb] === undefined ? null : curValues[hb]);
      }
      state.owner = null;
      return neutralValue;
    }
    // Owner malformed/absent: exactly neutral + clear ownership. Baselines
    // still advance for valid sources; no claim on this tick.
    if (state.owner !== null && (curValues[state.owner] === null || curValues[state.owner] === undefined)) {
      for (var u = 0; u < holders.length; u += 1) {
        var hu = holders[u];
        if (curValues[hu] !== null && curValues[hu] !== undefined) state.last[hu] = curValues[hu];
      }
      state.owner = null;
      return neutralValue;
    }
    // Collect meaningfully-changed sources in INPUT_IDS order.
    var movers = [];
    for (var m = 0; m < holders.length; m += 1) {
      var hm = holders[m];
      var prev = state.last[hm];
      var now = curValues[hm];
      if (prev === null || prev === undefined) {
        // First valid observation after a malformed gap: baseline, not a move.
        continue;
      }
      if (now === null || now === undefined) continue;
      if (Math.abs(now - prev) > ANALOG_SOURCE_EPSILON) movers.push(hm);
    }
    if (movers.length > 0) state.owner = movers[movers.length - 1];
    // Advance baselines for every valid source.
    for (var v = 0; v < holders.length; v += 1) {
      var hv = holders[v];
      if (curValues[hv] !== null && curValues[hv] !== undefined) state.last[hv] = curValues[hv];
      else if (state.last[hv] === undefined) state.last[hv] = null;
    }
    if (state.owner === null) return neutralValue;
    var owned = curValues[state.owner];
    if (owned === null || owned === undefined) {
      state.owner = null;
      return neutralValue;
    }
    return owned;
  }

  function _gripperSignature(physical) {
    var input = physical || {};
    var sigTrigger = _sanitizeTrigger(input.trigger);
    var sigGripAnalog = _sanitizeTrigger(input.gripAnalog);
    var sigX = _sanitizeAxis(input.joystickX);
    var sigY = _sanitizeAxis(input.joystickY);
    return {
      // Malformed trigger neutralizes to the 0.5 hold-neutral in the analog
      // gripper output; the engage evaluation uses 0 for the same input.
      // The signature tracks the sanitized trigger (malformed => 0.5, the
      // emitted gripper value) so unchanged malformed input holds steady.
      // gripAnalog mirrors the trigger exactly: sanitized with the same
      // band (malformed => 0.5) so grip-analog motion releases the hold
      // just like trigger motion does.
      trigger: sigTrigger === null ? 0.5 : sigTrigger,
      gripAnalog: sigGripAnalog === null ? 0.5 : sigGripAnalog,
      buttonA: _strictPressed(input.buttonA),
      buttonB: _strictPressed(input.buttonB),
      grip: _strictPressed(input.grip),
      // Sanitized thumbstick axes (malformed => neutral 0): the analog
      // gripper/roll actions can be mapped to either axis, so stick motion
      // must release the hold and apply the new mapping's synthesis.
      joystickX: sigX === null ? 0 : sigX,
      joystickY: sigY === null ? 0 : sigY,
    };
  }

  function _sameGripperSignature(a, b) {
    if (!a || !b) return false;
    return Math.abs(a.trigger - b.trigger) <= GRIPPER_HOLD_TRIGGER_EPSILON
      && Math.abs(a.gripAnalog - b.gripAnalog) <= GRIPPER_HOLD_TRIGGER_EPSILON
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
        // the gripper-relevant physical signature (trigger, gripAnalog,
        // buttonA, buttonB, grip, joystickX, joystickY). While that signature is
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
        // the engage input, arming a stale pre-change analog value here
        // would transmit a meaningless gripper command the user cannot be
        // commanding (the trigger is the clutch), so the hold stays
        // disarmed and sample() synthesizes live immediately (0.5 when no
        // digital gripper input is active; the trigger itself contributes
        // nothing either way by the single-action-per-input rule).
        if (lastGripperSig !== null && next.bindings.trigger !== 'engage') {
          gripperHold = {
            value: lastTriggerOut,
            sig: {
              trigger: lastGripperSig.trigger,
              gripAnalog: lastGripperSig.gripAnalog,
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
      // Mapping change clears per-action arbitration (owner/last) for both
      // analog actions; the next sample re-establishes baselines neutrally.
      if (mappingChanged) _clearAnalogArbitration();
      // E1: a mapping/preset change never toggles precision and never
      // resets the session-global active state; the (possibly rebound)
      // precision input must read neutral once before it can toggle again.
      if (mappingChanged) precisionNeedsNeutral = true;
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
      // No trigger-as-engage special case here: one input carries exactly
      // one action, so an engage-bound trigger can never appear in the
      // gripper_analog set (only grip, trigger, and the stick axes may carry
      // it) nor in the digital gripper sets below. The trigger itself
      // therefore contributes nothing to the synthesis either way, while
      // digital open/close actions bound to OTHER inputs (faces) keep
      // working under a trigger clutch.
      // (A blanket 0.5 pin here silently disabled those committed-effective
      // digitals; see browser_custom_matrix phase b.)
      //
      // Digital gripper inputs win over analog holders (same order as the
      // wrist-roll synthesis below: digitals first, analog only when no
      // digital is active). When NO analog holder is mapped (digital-only),
      // the digital branch is stateless and touches no arbitration state.
      // When analog holder(s) ARE mapped, a digital press INTERRUPTS analog
      // ownership: the rising edge of any digital gripper command clears
      // gripperArb.owner; while held the digital output wins and the
      // per-source baselines (last) keep tracking the live analog values
      // without ever claiming ownership; the first sample after the final
      // release emits exactly 0.5 with no owner, and the previous analog
      // command never resumes — the next owner must move deliberately
      // beyond ANALOG_SOURCE_EPSILON (multi-holder: normal arbitration from
      // the release baselines; single-holder: the re-acquire gate below).
      var openInputs = inputsForAction('gripper_open');
      var closeInputs = inputsForAction('gripper_close');
      var openActive = openInputs.some(function (entry) { return _digitalActive(entry, input); });
      var closeActive = closeInputs.some(function (entry) { return _digitalActive(entry, input); });
      var gripperHolders = inputsForAction('gripper_analog');
      var digitalGripperNow = openActive || closeActive;
      if (gripperHolders.length === 0) {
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
      } else if (digitalGripperNow) {
        if (!gripperArb.digitalActive) gripperArb.owner = null;
        for (var di = 0; di < gripperHolders.length; di += 1) {
          gripperArb.last[gripperHolders[di]] = _gripperSourceValue(gripperHolders[di], input);
        }
        gripperArb.digitalActive = true;
        if (openActive && closeActive) {
          triggerOut = 0.5;
        } else if (openActive) {
          triggerOut = gripperTriggerMode === GRIPPER_TRIGGER_MODE_OPEN ? 1.0 : 0.0;
        } else {
          triggerOut = gripperTriggerMode === GRIPPER_TRIGGER_MODE_OPEN ? 0.0 : 1.0;
        }
      } else if (gripperArb.digitalActive) {
        // Release tick: exactly neutral, no owner. Baselines track the
        // release-point values so post-release movement is measured from
        // here; movement during the hold never claims.
        for (var ri = 0; ri < gripperHolders.length; ri += 1) {
          gripperArb.last[gripperHolders[ri]] = _gripperSourceValue(gripperHolders[ri], input);
        }
        gripperArb.digitalActive = false;
        gripperArb.owner = null;
        triggerOut = 0.5;
      } else if (gripperHolders.length === 1) {
        // Single holder: direct control, byte-identical to the pre-arbitration
        // path (no neutral gating) — EXCEPT after a digital interrupt: the
        // release tick above leaves a baseline in gripperArb.last, which arms
        // this re-acquire gate. (Analog-only maps, and analog+digital maps
        // whose digitals were never pressed, never populate last, so they
        // stay on the stateless direct path exactly as before.) While armed,
        // the output holds neutral 0.5 until the source moves deliberately
        // beyond ANALOG_SOURCE_EPSILON from the release baseline; that move
        // disarms the gate back to direct control. Malformed input emits
        // 0.5 and re-baselines without claiming.
        // Multi-holder: deterministic arbitration
        // (last mover wins; no owner => neutral 0.5). The holder source maps
        // to the wire trigger unit: grip passes its sanitized gripAnalog
        // through (same sanitizer band/neutral as trigger), trigger passes
        // through, thumbstick_x maps left->0/right->1, thumbstick_y maps
        // down->0/up->1 via the Y-up sign. Malformed single source (or
        // malformed owner, or ownerless arbitration) neutralizes to exactly
        // 0.5 (no motion), never 0. A clutch-bound grip contributes nothing
        // here (single action per input): gripAnalog is read only when grip
        // is an analog holder. Direction/inversion semantics (Trigger
        // Direction setting, velocity path, deadzones) stay backend-side;
        // only the natural axis sign is applied here. No averaging/summing.
        // Parity is exact for real gamepad inputs (numbers); the Python mirror additionally coerces numeric strings via float() while this resolver treats non-numbers as malformed → neutral (pre-existing, unreachable from hardware; pinned by tests on both sides).
        if (Object.prototype.hasOwnProperty.call(gripperArb.last, gripperHolders[0])) {
          var gateNow = _gripperSourceValue(gripperHolders[0], input);
          var gatePrev = gripperArb.last[gripperHolders[0]];
          if (gateNow === null || gatePrev === null || gatePrev === undefined) {
            gripperArb.last[gripperHolders[0]] = gateNow;
            triggerOut = 0.5;
          } else if (Math.abs(gateNow - gatePrev) > ANALOG_SOURCE_EPSILON) {
            delete gripperArb.last[gripperHolders[0]];
            triggerOut = gateNow;
          } else {
            gripperArb.last[gripperHolders[0]] = gateNow;
            triggerOut = 0.5;
          }
        } else {
          var singleGripper = _gripperSourceValue(gripperHolders[0], input);
          triggerOut = singleGripper === null ? 0.5 : singleGripper;
        }
      } else {
        // Multi-holder: deterministic arbitration (last mover wins; no
        // owner => neutral 0.5). Post-digital baselines are current, so a
        // steady hold stays neutral and only deliberate movement acquires.
        var gripperCur = {};
        for (var gi = 0; gi < gripperHolders.length; gi += 1) {
          gripperCur[gripperHolders[gi]] = _gripperSourceValue(gripperHolders[gi], input);
        }
        triggerOut = _arbitrateAnalog(gripperArb, gripperHolders, gripperCur, 0.5);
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
      } else if (_analogHolder(effective.bindings, 'wrist_roll_analog') !== null) {
        // Digital precedence unchanged: this branch runs only when no
        // digital is active. Single holder: direct control, byte-identical
        // to the pre-arbitration path. Multi-holder: deterministic
        // arbitration (last mover wins; no owner => neutral 0). The holder
        // source maps to the wire joystickX: thumbstick_x passes through,
        // thumbstick_y maps up->positive via the Y-up sign. Malformed single
        // source (or malformed owner, or ownerless arbitration) neutralizes
        // to exactly 0 (no roll command). No averaging/summing.
        // Parity is exact for real gamepad inputs (numbers); the Python mirror additionally coerces numeric strings via float() while this resolver treats non-numbers as malformed → neutral (pre-existing, unreachable from hardware; pinned by tests on both sides).
        var rollHolders = inputsForAction('wrist_roll_analog');
        if (rollHolders.length === 1) {
          var singleRoll = _rollSourceValue(rollHolders[0], input);
          rollOut = singleRoll === null ? 0 : singleRoll;
        } else {
          var rollCur = {};
          for (var ri = 0; ri < rollHolders.length; ri += 1) {
            rollCur[rollHolders[ri]] = _rollSourceValue(rollHolders[ri], input);
          }
          rollOut = _arbitrateAnalog(rollArb, rollHolders, rollCur, 0);
        }
      } else {
        rollOut = 0;
      }

      // E1 Precision Mode synthesis: edge-triggered on the combined
      // precision_toggle level (false->true toggles the session-global
      // mode; holding does nothing; neutral is required to re-arm). No
      // frame-count timing. While un-rearmed (fresh resolver, mapping /
      // preset change, lifecycle release) the level is tracked but never
      // toggles, and the active state is left untouched.
      var precisionToggled = false;
      var precisionLevelNow = _precisionLevel(input, inputsForAction('precision_toggle'));
      if (precisionInhibited) {
        // E1.3 suspension inhibit: track the level/latches normally but
        // never toggle the session-global and never emit an edge; force the
        // neutral-rearm requirement so an input held through the suspension
        // cannot toggle until it reads neutral once after resume. No edge
        // is queued: the resume sample re-enters the rearm branch below.
        precisionNeedsNeutral = true;
        precisionPrevLevel = precisionLevelNow;
      } else if (precisionNeedsNeutral) {
        if (!precisionLevelNow) precisionNeedsNeutral = false;
        precisionPrevLevel = precisionLevelNow;
      } else if (precisionLevelNow && !precisionPrevLevel) {
        if (_setPrecisionActive(!_precisionActive)) precisionToggled = true;
        precisionPrevLevel = precisionLevelNow;
      } else {
        precisionPrevLevel = precisionLevelNow;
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
        precision: _precisionActive === true,
        precisionToggled: precisionToggled,
      };
    },

    forceRelease: function (reason) {
      var fell = engaged === true;
      engaged = false;
      requireFreshEngage = true;
      // E1: lifecycle boundaries (connection loss, controller disconnect,
      // rearm/neutral handshake, intentional disconnect) reset the
      // session-global mode to OFF. Mapping-editor, UI-interaction, and
      // missing-object3d suspensions only re-arm: the mode survives, the
      // held input must read neutral once before it can toggle again.
      // (missing-object3d is a pose/engage suspension, not a lifecycle
      // boundary: the camera/object may return at any moment.)
      var keepPrecision = reason === 'mapping-editor-open'
        || reason === 'ui-button-interaction'
        || reason === 'missing-object3d';
      if (!keepPrecision) _resetPrecisionState();
      precisionNeedsNeutral = true;
      return fell;
    },

    getEngageInputId: function () {
      return getEngageInputId(effective.bindings);
    },

    isFreshEngageRequired: function () {
      return requireFreshEngage === true;
    },

    // E1.3 suspension inhibit: while true, sample() tracks precision
    // levels/latches but never toggles the session-global and never emits
    // precisionToggled; the neutral-rearm requirement is forced so a held
    // input cannot toggle until it reads neutral once after resume.
    setPrecisionInhibited: function (inhibited) {
      precisionInhibited = inhibited === true;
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
  ANALOG_ACTIONS: ANALOG_ACTIONS.slice(),
  ENGAGE_ON_THRESHOLD: ENGAGE_ON_THRESHOLD,
  ENGAGE_OFF_THRESHOLD: ENGAGE_OFF_THRESHOLD,
  THUMBSTICK_Y_UP_SIGN: THUMBSTICK_Y_UP_SIGN,
  ANALOG_SOURCE_EPSILON: ANALOG_SOURCE_EPSILON,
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
  isPrecisionActive: isPrecisionActive,
  onPrecisionChange: onPrecisionChange,
  resetPrecisionState: _resetPrecisionState,
  _resetPrecisionForTests: _resetPrecisionForTests,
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
