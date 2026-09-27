/* B7 Phase A: binding presets, validation, fallback, and resolver behavior.
 *
 * Plain node test (same style as the other JS suites): assert/strict,
 * console.log success line, process.exit(1) on failure. No timers, no
 * network, no hardware.
 */
const assert = require('node:assert/strict');
const path = require('node:path');

const Bindings = require(path.join(__dirname, '..', 'src', 'telerobot', 'web_ui', 'js', 'bindings.js'));

function freshResolver() {
  return Bindings.createResolver();
}

// A valid custom map used across tests: grip engages, faces drive the
// gripper digitally, the X axis drives wrist roll (analog).
function validCustomMap() {
  return {
    grip: 'engage',
    trigger: 'none',
    face_primary: 'gripper_close',
    face_secondary: 'gripper_open',
    thumbstick_y: 'none',
    thumbstick_x: 'wrist_roll_analog',
  };
}

function triggerEngageMap() {
  return {
    grip: 'none',
    trigger: 'engage',
    face_primary: 'none',
    face_secondary: 'none',
    thumbstick_y: 'none',
    thumbstick_x: 'none',
  };
}

// A valid custom map with the Y axis driving the analog gripper.
function axisGripperMap() {
  return {
    grip: 'engage',
    trigger: 'none',
    face_primary: 'none',
    face_secondary: 'none',
    thumbstick_y: 'gripper_analog',
    thumbstick_x: 'wrist_roll_analog',
  };
}

// A valid custom map with the Grip squeeze driving the analog gripper
// (Meta Quest Grip/squeeze confirmed analog 0.0-1.0; the clutch lives on
// the trigger so exactly one engage holder remains).
function gripAnalogMap() {
  return {
    grip: 'gripper_analog',
    trigger: 'engage',
    face_primary: 'none',
    face_secondary: 'none',
    thumbstick_y: 'none',
    thumbstick_x: 'none',
  };
}

function physical(overrides) {
  return Object.assign({
    grip: false, gripAnalog: 0, trigger: 0, buttonA: false, buttonB: false,
    joystickX: 0, joystickY: 0,
  }, overrides || {});
}

function main() {
  // ---- Canonical constants ----
  assert.equal(Bindings.ENGAGE_ON_THRESHOLD, 0.6, 'engage on threshold');
  assert.equal(Bindings.ENGAGE_OFF_THRESHOLD, 0.4, 'engage off threshold');
  assert.deepEqual(Bindings.INPUT_IDS, ['grip', 'trigger', 'face_primary', 'face_secondary',
    'thumbstick_y', 'thumbstick_x']);
  assert.deepEqual(Bindings.COMPATIBILITY.grip, ['none', 'engage', 'gripper_analog', 'precision_toggle'],
    'grip offers the analog squeeze (Quest Grip confirmed 0.0-1.0), never open/close');
  assert.deepEqual(Bindings.COMPATIBILITY.thumbstick_y, ['none', 'gripper_analog', 'wrist_roll_analog', 'precision_toggle']);
  assert.deepEqual(Bindings.COMPATIBILITY.thumbstick_x, ['none', 'gripper_analog', 'wrist_roll_analog', 'precision_toggle']);

  // ---- Presets resolve exactly ----
  const std = Bindings.resolveEffectiveConfig('Standard', undefined);
  assert.equal(std.scheme, 'Standard');
  assert.equal(std.fallback, false);
  assert.deepEqual(std.bindings, {
    grip: 'engage', trigger: 'gripper_analog', face_primary: 'precision_toggle', face_secondary: 'none',
    thumbstick_y: 'none', thumbstick_x: 'wrist_roll_analog',
  });
  const alt = Bindings.resolveEffectiveConfig('Alternative', undefined);
  assert.equal(alt.scheme, 'Alternative');
  assert.equal(alt.fallback, false);
  assert.deepEqual(alt.bindings, {
    grip: 'engage', trigger: 'precision_toggle', face_primary: 'wrist_roll_right', face_secondary: 'wrist_roll_left',
    thumbstick_y: 'gripper_analog', thumbstick_x: 'none',
  });
  // Unknown scheme falls back to Standard.
  const bogus = Bindings.resolveEffectiveConfig('Bogus', undefined);
  assert.equal(bogus.scheme, 'Standard');
  assert.equal(bogus.fallback, true);
  assert.deepEqual(bogus.bindings, std.bindings);
  // Standard ignores bindings entirely.
  const stdIgnore = Bindings.resolveEffectiveConfig('Standard', { nonsense: true });
  assert.equal(stdIgnore.fallback, false);
  assert.deepEqual(stdIgnore.bindings, std.bindings);

  // ---- Standard resolver is pass-through parity ----
  let r = freshResolver();
  let out = r.sample(physical({ grip: false, trigger: 0.2, joystickX: -0.3 }));
  assert.equal(out.enabled, false, 'initial state disengaged (fresh-engage latch)');
  assert.equal(out.trigger, 0.2, 'analog trigger passes through while disengaged');
  assert.equal(out.joystickX, -0.3, 'analog roll passes through while disengaged');
  out = r.sample(physical({ grip: true, trigger: 0.7, joystickX: 0.3 }));
  assert.equal(out.enabled, true, 'grip engages');
  assert.equal(out.engageRising, true, 'rising edge on grip press');
  assert.equal(out.trigger, 0.7, 'engaged trigger sweep transmits raw trigger');
  assert.equal(out.joystickX, 0.3, 'engaged roll transmits joystickX');
  out = r.sample(physical({ grip: true, trigger: 1.0, joystickX: 1 }));
  assert.equal(out.engageRising, false, 'rising edge fires once per press');
  assert.equal(out.enabled, true);
  out = r.sample(physical({ grip: false, trigger: 0.1, joystickX: 0 }));
  assert.equal(out.enabled, false, 'grip release disengages');
  assert.equal(out.engageFalling, true, 'falling edge on release');

  // ---- Valid custom map resolves as-is ----
  const custom = Bindings.resolveEffectiveConfig('Custom', validCustomMap());
  assert.equal(custom.scheme, 'Custom');
  assert.equal(custom.fallback, false);
  assert.deepEqual(custom.bindings, validCustomMap());
  r = freshResolver();
  const setValid = r.setConfig({ scheme: 'Custom', bindings: validCustomMap() });
  assert.equal(setValid.changed, true, 'Standard -> valid custom is a mapping change');
  assert.equal(r.isFallbackActive(), false);
  assert.deepEqual(r.getValidationErrors(), []);
  assert.equal(r.getEffectiveConfig().scheme, 'Custom');

  // ---- Invalid custom map => ENTIRE Standard preset (never partial) ----
  // Duplicate analog holders are LEGAL (arbitrated at runtime) and are NOT
  // in this invalid set; only exactly-one-engage + compatibility + shape
  // rules fall back.
  const cases = {
    unknown_input: Object.assign(validCustomMap(), { jetpack: 'engage' }),
    unknown_action: Object.assign(validCustomMap(), { grip: 'fly' }),
    missing_key: (() => { const m = validCustomMap(); delete m.grip; return m; })(),
    missing_axis_key: (() => { const m = validCustomMap(); delete m.thumbstick_y; return m; })(),
    extra_key: Object.assign(validCustomMap(), { extra: 'none' }),
    old_direction_key: Object.assign(validCustomMap(), { thumbstick_left: 'none' }),
    no_engage: Object.assign(validCustomMap(), { grip: 'none' }),
    two_engages: Object.assign(validCustomMap(), { trigger: 'engage' }),
    incompatible: Object.assign(validCustomMap(), { trigger: 'gripper_open' }),
    grip_open_removed: Object.assign(validCustomMap(), { grip: 'gripper_open' }),
    grip_close_removed: Object.assign(validCustomMap(), { grip: 'gripper_close' }),
    // Axis engage is never valid (compatibility table): rejected on the
    // axis input itself. The old stick-reserve rule is gone.
    axis_y_engage: Object.assign(validCustomMap(), { grip: 'none', thumbstick_y: 'engage' }),
    axis_x_engage: Object.assign(validCustomMap(), { grip: 'none', thumbstick_x: 'engage' }),
    axis_digital: Object.assign(validCustomMap(), { thumbstick_x: 'gripper_open' }),
  };
  for (const [name, map] of Object.entries(cases)) {
    const v = Bindings.validateBindings(map);
    assert.equal(v.valid, false, `${name} is invalid`);
    assert.ok(v.errors.length > 0, `${name} reports errors`);
    const resolved = Bindings.resolveEffectiveConfig('Custom', map);
    assert.equal(resolved.fallback, true, `${name} falls back`);
    assert.equal(resolved.scheme, 'Standard', `${name} falls back to Standard scheme`);
    assert.deepEqual(resolved.bindings, std.bindings, `${name} falls back to the ENTIRE Standard preset`);
  }
  // Non-object bindings are invalid too.
  assert.equal(Bindings.validateBindings(null).valid, false, 'null bindings invalid');
  assert.equal(Bindings.validateBindings([]).valid, false, 'array bindings invalid');

  // ---- Duplicate analog holders are VALID (arbitrated at runtime) ----
  {
    const dupes = {
      both_axes_same_roll: Object.assign(validCustomMap(), { thumbstick_y: 'wrist_roll_analog' }),
      both_axes_same_gripper: Object.assign(triggerEngageMap(),
        { thumbstick_y: 'gripper_analog', thumbstick_x: 'gripper_analog' }),
      trigger_plus_axis_gripper: Object.assign(axisGripperMap(), { trigger: 'gripper_analog' }),
      grip_plus_trigger_gripper: Object.assign(gripAnalogMap(),
        { trigger: 'gripper_analog', face_primary: 'engage' }),
      grip_plus_axis_gripper: Object.assign(gripAnalogMap(),
        { thumbstick_x: 'gripper_analog', trigger: 'none', face_primary: 'engage' }),
    };
    for (const [name, map] of Object.entries(dupes)) {
      const v = Bindings.validateBindings(map);
      assert.equal(v.valid, true, `${name} is valid (duplicate analog legal)`);
      assert.deepEqual(v.errors, [], `${name} reports no errors`);
      const resolved = Bindings.resolveEffectiveConfig('Custom', map);
      assert.equal(resolved.fallback, false, `${name} does not fall back`);
      assert.equal(resolved.scheme, 'Custom', `${name} resolves Custom`);
      assert.deepEqual(resolved.bindings, map, `${name} passes through intact`);
    }
    assert.deepEqual(Bindings.ANALOG_ACTIONS, ['gripper_analog', 'wrist_roll_analog'],
      'analog action list kept for arbitration/UI metadata');
  }

  // ---- Compatibility rejects nonsense ----
  assert.equal(Bindings.isCompatible('face_primary', 'gripper_analog'), false,
    'gripper_analog on a face button is rejected');
  assert.equal(Bindings.isCompatible('grip', 'wrist_roll_analog'), false,
    'wrist_roll_analog on grip is rejected');
  assert.equal(Bindings.isCompatible('trigger', 'gripper_analog'), true);
  assert.equal(Bindings.isCompatible('thumbstick_x', 'wrist_roll_analog'), true);
  assert.equal(Bindings.isCompatible('thumbstick_y', 'gripper_analog'), true);
  assert.equal(Bindings.isCompatible('thumbstick_x', 'gripper_analog'), true);
  assert.equal(Bindings.isCompatible('grip', 'gripper_analog'), true,
    'grip analog enabled (Quest squeeze confirmed 0.0-1.0)');
  assert.equal(Bindings.isCompatible('grip', 'gripper_open'), false,
    'gripper_open removed from grip');
  assert.equal(Bindings.isCompatible('grip', 'gripper_close'), false,
    'gripper_close removed from grip');
  assert.equal(Bindings.isCompatible('thumbstick_x', 'engage'), false,
    'axis engage is never compatible');
  assert.equal(Bindings.isCompatible('thumbstick_y', 'engage'), false,
    'axis engage is never compatible');
  assert.equal(Bindings.isCompatible('thumbstick_x', 'gripper_open'), false,
    'axis digitals are never compatible');

  // ---- Trigger clutch+analog is inherently impossible (one action per input) ----
  // trigger=engage is a VALID map; the transmitted trigger is then always 0.5.
  assert.equal(Bindings.validateBindings(triggerEngageMap()).valid, true, 'trigger engage map is valid');
  r = freshResolver();
  r.setConfig({ scheme: 'Custom', bindings: triggerEngageMap() });

  // ---- Trigger clutch hysteresis 0.6/0.4 ----
  out = r.sample(physical({ trigger: 0.0 }));
  assert.equal(out.enabled, false, 'latch re-arms at/below 0.4');
  out = r.sample(physical({ trigger: 0.61 }));
  assert.equal(out.enabled, true, '0.61 engages');
  assert.equal(out.engageRising, true, 'rising edge at 0.61');
  assert.equal(out.trigger, 0.5, 'transmitted trigger is 0.5 while trigger is the clutch');
  out = r.sample(physical({ trigger: 0.61 }));
  assert.equal(out.engageRising, false, 'rising edge counted once per press');
  assert.equal(out.enabled, true);
  out = r.sample(physical({ trigger: 0.5 }));
  assert.equal(out.enabled, true, '0.5 holds engage (hysteresis band)');
  assert.equal(out.engageRising, false);
  assert.equal(out.engageFalling, false);
  out = r.sample(physical({ trigger: 0.39 }));
  assert.equal(out.enabled, false, '0.39 disengages');
  assert.equal(out.engageFalling, true, 'deterministic falling edge at 0.39');
  assert.equal(out.trigger, 0.5);
  // forceRelease on a disengaged resolver: no edge, but latch is set.
  assert.equal(r.forceRelease('test-idle'), false, 'forceRelease while disengaged reports no edge');
  out = r.sample(physical({ trigger: 1.0 }));
  assert.equal(out.enabled, false, 'held input cannot re-engage after forceRelease');
  assert.equal(out.trigger, 0.5);
  out = r.sample(physical({ trigger: 0.4 }));
  assert.equal(out.enabled, false, 're-arm at <=0.4 produces no rising edge');
  out = r.sample(physical({ trigger: 0.61 }));
  assert.equal(out.enabled, true, 'engage re-arms only after input goes <=0.4');
  assert.equal(out.engageRising, true);
  // forceRelease while engaged: edge reported, neutral achievable after release.
  assert.equal(r.forceRelease('test-engaged'), true, 'forceRelease while engaged reports the edge');
  out = r.sample(physical({ trigger: 0.0, joystickX: 0 }));
  assert.deepEqual([out.enabled, out.trigger, out.joystickX], [false, 0.5, 0],
    'neutral (enabled false + trigger 0.5 + joystickX 0) achievable after release');

  // ---- Alternative scheme: face-button roll + stick-Y gripper ----
  r = freshResolver();
  r.setConfig({ scheme: 'Alternative', bindings: undefined, gripper_trigger_mode: 'Press Trigger to Open' });
  out = r.sample(physical({ buttonA: true, trigger: 1.0 }));
  assert.equal(out.joystickX, 1.0, 'face_primary rolls right under Alternative');
  assert.equal(out.trigger, 0.5, 'raw trigger is Precision Mode (not gripper) in Alternative even at 1.0');
  assert.equal(out.enabled, false, 'face press does not engage');
  out = r.sample(physical({ buttonB: true }));
  assert.equal(out.joystickX, -1.0, 'face_secondary rolls left under Alternative');
  out = r.sample(physical({ buttonA: true, buttonB: true }));
  assert.equal(out.joystickX, 0, 'both faces pressed => 0 roll (no motion)');
  out = r.sample(physical({}));
  assert.equal(out.joystickX, 0, 'release => 0 roll');
  out = r.sample(physical({ joystickY: -1 }));
  assert.equal(out.trigger, 1.0, 'stick up opens the gripper under Alternative');
  out = r.sample(physical({ joystickY: 1 }));
  assert.equal(out.trigger, 0.0, 'stick down closes the gripper under Alternative');
  out = r.sample(physical({ joystickX: 0.8 }));
  assert.equal(out.joystickX, 0, 'freed thumbstick X commands no roll under Alternative');
  // Mode flip changes no Alternative behavior: roll is digital and the
  // stick wire is mode-independent (the backend interprets it).
  // A mode-only change is not a mapping change.
  r.sample(physical({ grip: false }));
  const modeOnly = r.setConfig({ scheme: 'Alternative', bindings: undefined, gripper_trigger_mode: 'Press Trigger to Close' });
  assert.equal(modeOnly.changed, false, 'gripper_trigger_mode alone is not a mapping change');
  assert.equal(modeOnly.forcedRelease, false);
  out = r.sample(physical({ buttonA: true }));
  assert.equal(out.joystickX, 1.0, 'face_primary still rolls right (Press Trigger to Close)');
  out = r.sample(physical({ buttonB: true }));
  assert.equal(out.joystickX, -1.0, 'face_secondary still rolls left (Press Trigger to Close)');
  out = r.sample(physical({ joystickY: -1 }));
  assert.equal(out.trigger, 1.0, 'stick up still wires 1.0 (Press Trigger to Close)');

  // ---- Analog wrist roll on either axis (valid Custom paths) ----
  r = freshResolver();
  r.setConfig({ scheme: 'Custom', bindings: validCustomMap() });
  assert.equal(r.isFallbackActive(), false, 'axis roll in Custom is valid (no fallback)');
  out = r.sample(physical({ buttonA: false, buttonB: false, joystickX: 0.4 }));
  assert.equal(out.joystickX, 0.4, 'X-axis analog roll passes through');
  out = r.sample(physical({ buttonA: false, buttonB: false, joystickX: -0.7 }));
  assert.equal(out.joystickX, -0.7, 'X-axis analog roll passes through (negative)');
  // Y-axis roll maps up->positive via THUMBSTICK_Y_UP_SIGN (-1).
  const yRollMap = Object.assign(validCustomMap(), { thumbstick_y: 'wrist_roll_analog', thumbstick_x: 'none' });
  assert.equal(Bindings.validateBindings(yRollMap).valid, true, 'Y-axis roll map is valid');
  r = freshResolver();
  r.setConfig({ scheme: 'Custom', bindings: yRollMap });
  out = r.sample(physical({ joystickY: -1 }));
  assert.equal(out.joystickX, 1, 'stick up => +1 roll');
  out = r.sample(physical({ joystickY: 1 }));
  assert.equal(out.joystickX, -1, 'stick down => -1 roll');
  out = r.sample(physical({ joystickY: 0.5 }));
  assert.equal(out.joystickX, -0.5, 'stick half-down => -0.5 roll');
  out = r.sample(physical({ joystickY: 'bogus' }));
  assert.equal(out.joystickX, 0, 'malformed Y => 0 roll');
  // Digital wins over analog.
  out = r.sample(physical({ grip: true, buttonA: false, buttonB: false, joystickX: 0 }));
  assert.equal(out.enabled, true, 'grip still engages on the digital-roll map');
  const rollMap = {
    grip: 'engage', trigger: 'none', face_primary: 'wrist_roll_left', face_secondary: 'wrist_roll_right',
    thumbstick_y: 'none', thumbstick_x: 'none',
  };
  assert.equal(Bindings.validateBindings(rollMap).valid, true, 'face digital-roll map is valid');
  r = freshResolver();
  r.setConfig({ scheme: 'Custom', bindings: rollMap });
  out = r.sample(physical({ buttonA: true }));
  assert.equal(out.joystickX, -1.0, 'digital wrist roll left => -1');
  out = r.sample(physical({ buttonB: true }));
  assert.equal(out.joystickX, 1.0, 'digital wrist roll right => +1');
  out = r.sample(physical({ buttonA: true, buttonB: true }));
  assert.equal(out.joystickX, 0, 'both digital directions active => 0');
  out = r.sample(physical({ joystickX: 0.9 }));
  assert.equal(out.joystickX, 0, 'release => 0 when no axis holds roll');
  // Axis engage never validates: the map falls back to the entire Standard
  // preset, so a full stick deflection cannot engage.
  const stickEngageMap = Object.assign(validCustomMap(), { grip: 'none', thumbstick_x: 'engage' });
  assert.equal(Bindings.validateBindings(stickEngageMap).valid, false,
    'axis engage is invalid');
  r = freshResolver();
  r.setConfig({ scheme: 'Custom', bindings: stickEngageMap });
  assert.equal(r.isFallbackActive(), true, 'axis engage falls back to Standard');
  assert.equal(r.getEffectiveConfig().scheme, 'Standard');
  out = r.sample(physical({ grip: false, joystickX: 0.0, joystickY: 0 }));
  assert.equal(out.enabled, false);
  out = r.sample(physical({ grip: false, joystickX: 0.9 }));
  assert.equal(out.enabled, false, 'stick deflection cannot engage after fallback');
  assert.equal(out.joystickX, 0.9, 'fallback Standard still passes analog roll through');

  // ---- Axis-driven analog gripper (X and Y, correct signs) ----
  const xGripMap = Object.assign(triggerEngageMap(),
    { grip: 'engage', trigger: 'none', thumbstick_x: 'gripper_analog' });
  assert.equal(Bindings.validateBindings(xGripMap).valid, true, 'X-axis gripper map is valid');
  r = freshResolver();
  r.setConfig({ scheme: 'Custom', bindings: xGripMap });
  out = r.sample(physical({ grip: false, joystickX: -1 }));
  assert.equal(out.trigger, 0, 'stick left => 0 gripper');
  out = r.sample(physical({ grip: false, joystickX: 1 }));
  assert.equal(out.trigger, 1, 'stick right => 1 gripper');
  out = r.sample(physical({ grip: false, joystickX: 0 }));
  assert.equal(out.trigger, 0.5, 'stick center => 0.5 gripper');
  out = r.sample(physical({ grip: false, joystickX: 'bogus' }));
  assert.equal(out.trigger, 0.5, 'malformed X => 0.5 gripper');
  assert.equal(Bindings.validateBindings(axisGripperMap()).valid, true, 'Y-axis gripper map is valid');
  r = freshResolver();
  r.setConfig({ scheme: 'Custom', bindings: axisGripperMap() });
  out = r.sample(physical({ grip: false, joystickY: -1 }));
  assert.equal(out.trigger, 1, 'stick up => 1 gripper');
  out = r.sample(physical({ grip: false, joystickY: 1 }));
  assert.equal(out.trigger, 0, 'stick down => 0 gripper');
  out = r.sample(physical({ grip: false, joystickY: 0 }));
  assert.equal(out.trigger, 0.5, 'stick center => 0.5 gripper');
  out = r.sample(physical({ grip: false, joystickY: 'bogus' }));
  assert.equal(out.trigger, 0.5, 'malformed Y => 0.5 gripper');

  // ---- Grip-analog holder: Quest squeeze drives the wire trigger ----
  // (a) The grip holder transmits the sanitized gripAnalog with exactly the
  // same semantics as the trigger holder (same sweep values, same 0.5
  // hold-neutral; raw 0.0 on either holder is a full-scale direction
  // command, not neutral).
  assert.equal(Bindings.validateBindings(gripAnalogMap()).valid, true, 'grip-analog map is valid');
  r = freshResolver();
  r.setConfig({ scheme: 'Custom', bindings: gripAnalogMap() });
  assert.equal(r.isFallbackActive(), false, 'grip-analog Custom is valid (no fallback)');
  const triggerAnalogOnlyMap = {
    grip: 'engage', trigger: 'gripper_analog', face_primary: 'none', face_secondary: 'none',
    thumbstick_y: 'none', thumbstick_x: 'none',
  };
  assert.equal(Bindings.validateBindings(triggerAnalogOnlyMap).valid, true, 'trigger-analog reference map is valid');
  const gripRes = freshResolver();
  gripRes.setConfig({ scheme: 'Custom', bindings: gripAnalogMap() });
  const trigRes = freshResolver();
  trigRes.setConfig({ scheme: 'Custom', bindings: triggerAnalogOnlyMap });
  // (a1) Dual-resolver lockstep in BOTH gripper_trigger_mode values: the
  // analog wire bypasses the open/close flip, so wire parity is
  // mode-independent (asserted explicitly below; raw 0.0 is a full-scale
  // direction command on both holders, half-press 0.5 is hold-neutral).
  for (const mode of [Bindings.GRIPPER_TRIGGER_MODE_OPEN, Bindings.GRIPPER_TRIGGER_MODE_CLOSE]) {
    const gripMode = freshResolver();
    gripMode.setConfig({ scheme: 'Custom', bindings: gripAnalogMap(), gripper_trigger_mode: mode });
    const trigMode = freshResolver();
    trigMode.setConfig({ scheme: 'Custom', bindings: triggerAnalogOnlyMap, gripper_trigger_mode: mode });
    for (const value of [0.0, 0.25, 0.5, 0.75, 1.0]) {
      const gripOut = gripMode.sample(physical({ grip: false, gripAnalog: value, trigger: 0 }));
      const trigOut = trigMode.sample(physical({ grip: false, gripAnalog: 0, trigger: value }));
      assert.equal(gripOut.trigger, value, `grip holder transmits ${value} in ${mode}`);
      assert.equal(trigOut.trigger, value, `trigger holder transmits ${value} in ${mode}`);
      assert.equal(gripOut.trigger, trigOut.trigger,
        `grip and trigger holders agree at ${value} in ${mode}`);
    }
  }
  // (a2) Mode-independence: the same holder value wires byte-identical under
  // Open and Close (the analog path never consults the direction flip).
  for (const value of [0.0, 0.25, 0.5, 0.75, 1.0]) {
    const gripOpen = freshResolver();
    gripOpen.setConfig({ scheme: 'Custom', bindings: gripAnalogMap(), gripper_trigger_mode: Bindings.GRIPPER_TRIGGER_MODE_OPEN });
    const gripClose = freshResolver();
    gripClose.setConfig({ scheme: 'Custom', bindings: gripAnalogMap(), gripper_trigger_mode: Bindings.GRIPPER_TRIGGER_MODE_CLOSE });
    const trigOpen = freshResolver();
    trigOpen.setConfig({ scheme: 'Custom', bindings: triggerAnalogOnlyMap, gripper_trigger_mode: Bindings.GRIPPER_TRIGGER_MODE_OPEN });
    const trigClose = freshResolver();
    trigClose.setConfig({ scheme: 'Custom', bindings: triggerAnalogOnlyMap, gripper_trigger_mode: Bindings.GRIPPER_TRIGGER_MODE_CLOSE });
    const goOut = gripOpen.sample(physical({ grip: false, gripAnalog: value, trigger: 0 }));
    const gcOut = gripClose.sample(physical({ grip: false, gripAnalog: value, trigger: 0 }));
    const toOut = trigOpen.sample(physical({ grip: false, gripAnalog: 0, trigger: value }));
    const tcOut = trigClose.sample(physical({ grip: false, gripAnalog: 0, trigger: value }));
    assert.equal(goOut.trigger, gcOut.trigger,
      `grip holder wire is mode-independent at ${value}`);
    assert.equal(toOut.trigger, tcOut.trigger,
      `trigger holder wire is mode-independent at ${value}`);
    assert.equal(goOut.trigger, toOut.trigger,
      `grip and trigger holders agree across modes at ${value}`);
  }
  for (const value of [0.0, 0.25, 0.5, 0.75, 1.0]) {
    const gripOut = gripRes.sample(physical({ grip: false, gripAnalog: value, trigger: 0 }));
    const trigOut = trigRes.sample(physical({ grip: false, gripAnalog: 0, trigger: value }));
    assert.equal(gripOut.trigger, value, `grip holder transmits ${value}`);
    assert.equal(trigOut.trigger, value, `trigger holder transmits ${value}`);
    assert.equal(gripOut.trigger, trigOut.trigger,
      `grip and trigger holders agree at ${value}`);
  }
  // (a3) Malformed lockstep: both holders neutralize to exactly 0.5 in BOTH
  // modes (never a motion command).
  for (const mode of [Bindings.GRIPPER_TRIGGER_MODE_OPEN, Bindings.GRIPPER_TRIGGER_MODE_CLOSE]) {
    const gripBad = freshResolver();
    gripBad.setConfig({ scheme: 'Custom', bindings: gripAnalogMap(), gripper_trigger_mode: mode });
    const trigBad = freshResolver();
    trigBad.setConfig({ scheme: 'Custom', bindings: triggerAnalogOnlyMap, gripper_trigger_mode: mode });
    for (const bad of [NaN, 'bogus', 2.5, -0.5, 1 + 2e-6]) {
      const gripOut = gripBad.sample(physical({ grip: false, gripAnalog: bad, trigger: 0 }));
      const trigOut = trigBad.sample(physical({ grip: false, gripAnalog: 0, trigger: bad }));
      assert.equal(gripOut.trigger, 0.5, `malformed grip ${String(bad)} => 0.5 in ${mode}`);
      assert.equal(trigOut.trigger, 0.5, `malformed trigger ${String(bad)} => 0.5 in ${mode}`);
      assert.equal(gripOut.trigger, trigOut.trigger,
        `malformed holders agree at ${String(bad)} in ${mode}`);
    }
  }
  // (b) Grip as Clutch: the analog squeeze must not leak into gripper
  // control, engaged or not (Standard holds trigger=analog here).
  r = freshResolver(); // Standard: grip engage, trigger analog
  for (const value of [0.0, 0.25, 0.5, 0.75, 1.0]) {
    out = r.sample(physical({ grip: false, gripAnalog: value, trigger: 0.3 }));
    assert.equal(out.trigger, 0.3, `clutch grip ignores squeeze ${value} (disengaged)`);
    assert.equal(out.enabled, false);
  }
  out = r.sample(physical({ grip: false, gripAnalog: 0, trigger: 0.3 }));
  out = r.sample(physical({ grip: true, gripAnalog: 0.9, trigger: 0.3 }));
  assert.equal(out.enabled, true, 'clutch grip still engages on the boolean');
  assert.equal(out.trigger, 0.3, 'clutch grip ignores squeeze 0.9 while engaged');
  out = r.sample(physical({ grip: true, gripAnalog: 0.0, trigger: 0.8 }));
  assert.equal(out.trigger, 0.8, 'wire follows the trigger holder, never the clutch squeeze');
  r = freshResolver();
  r.setConfig({ scheme: 'Alternative', bindings: undefined });
  for (const value of [0.0, 0.5, 1.0]) {
    out = r.sample(physical({ grip: false, gripAnalog: value, trigger: 0.9 }));
    assert.equal(out.trigger, 0.5, `Alternative ignores squeeze ${value} (trigger is Precision Mode: no gripper output)`);
  }
  // (c) Grip not the holder: gripAnalog has zero effect on the wire.
  r = freshResolver();
  r.setConfig({ scheme: 'Custom', bindings: axisGripperMap() }); // Y-axis holder
  for (const value of [0.0, 0.5, 1.0]) {
    out = r.sample(physical({ grip: false, gripAnalog: value, joystickY: 0 }));
    assert.equal(out.trigger, 0.5, `axis holder ignores squeeze ${value}`);
  }
  r = freshResolver();
  r.setConfig({ scheme: 'Custom', bindings: triggerAnalogOnlyMap });
  for (const value of [0.0, 0.5, 1.0]) {
    out = r.sample(physical({ grip: false, gripAnalog: value, trigger: 0.42 }));
    assert.equal(out.trigger, 0.42, `trigger holder ignores squeeze ${value}`);
  }
  // (d) Malformed grip analog neutralizes to exactly 0.5 (never commands),
  // with the same 1e-6 epsilon band as the trigger path.
  r = freshResolver();
  r.setConfig({ scheme: 'Custom', bindings: gripAnalogMap() });
  for (const bad of [NaN, Infinity, -Infinity, undefined, null, 'bogus', '', '0.9', [0.5], { v: 1 }, {}, 2.5, -0.5, 1.0001]) {
    out = r.sample(physical({ grip: false, gripAnalog: bad, trigger: 0 }));
    assert.equal(out.enabled, false, `malformed squeeze ${String(bad)} must not engage`);
    assert.equal(out.trigger, 0.5, `malformed squeeze ${String(bad)} => gripper exactly 0.5`);
  }
  out = r.sample(physical({ grip: false, gripAnalog: 1 + 5e-7, trigger: 0 }));
  assert.equal(out.trigger, 1, 'squeeze 1+5e-7 clamps to 1');
  out = r.sample(physical({ grip: false, gripAnalog: -5e-7, trigger: 0 }));
  assert.equal(out.trigger, 0, 'squeeze -5e-7 clamps to 0');
  out = r.sample(physical({ grip: false, gripAnalog: 1 + 2e-6, trigger: 0 }));
  assert.equal(out.trigger, 0.5, 'squeeze 1+2e-6 is malformed => 0.5');
  // Gripper continuity covers the squeeze: a mapping change holds the
  // pre-change value, and squeeze motion releases the hold.
  const gripFaceClutchMap = {
    grip: 'gripper_analog', trigger: 'none', face_primary: 'engage', face_secondary: 'none',
    thumbstick_y: 'none', thumbstick_x: 'none',
  };
  assert.equal(Bindings.validateBindings(gripFaceClutchMap).valid, true, 'grip-analog face-clutch map is valid');
  r = freshResolver();
  out = r.sample(physical({ trigger: 0.7, gripAnalog: 0 }));
  assert.equal(out.trigger, 0.7, 'Standard raw pass-through before the grip-map switch');
  r.setConfig({ scheme: 'Custom', bindings: gripFaceClutchMap });
  out = r.sample(physical({ trigger: 0.7, gripAnalog: 0 }));
  assert.equal(out.trigger, 0.7, 'hold pins the pre-change value while the squeeze rests');
  out = r.sample(physical({ trigger: 0.7, gripAnalog: 0.9 }));
  assert.equal(out.trigger, 0.9, 'squeeze motion releases the hold: new synthesis applies');
  out = r.sample(physical({ trigger: 0.7, gripAnalog: 0 }));
  assert.equal(out.trigger, 0, 'releasing the squeeze returns the holder synthesis');
  // (e) Symmetric continuity-hold for the trigger holder: the same
  // mapping-apply-then-move sequence pins and releases identically. The
  // trigger face-clutch map mirrors gripFaceClutchMap holder-for-holder.
  const trigFaceClutchMap = {
    grip: 'none', trigger: 'gripper_analog', face_primary: 'engage', face_secondary: 'none',
    thumbstick_y: 'none', thumbstick_x: 'none',
  };
  assert.equal(Bindings.validateBindings(trigFaceClutchMap).valid, true, 'trigger-analog face-clutch map is valid');
  r = freshResolver();
  out = r.sample(physical({ trigger: 0.7, gripAnalog: 0 }));
  assert.equal(out.trigger, 0.7, 'Standard raw pass-through before the trigger-map switch');
  r.setConfig({ scheme: 'Custom', bindings: trigFaceClutchMap });
  out = r.sample(physical({ trigger: 0.7, gripAnalog: 0 }));
  assert.equal(out.trigger, 0.7, 'hold pins the pre-change value while the trigger rests');
  out = r.sample(physical({ trigger: 0.2, gripAnalog: 0 }));
  assert.equal(out.trigger, 0.2, 'trigger motion releases the hold: new synthesis applies');
  out = r.sample(physical({ trigger: 0, gripAnalog: 0 }));
  assert.equal(out.trigger, 0, 'releasing the trigger returns the holder synthesis');
  // (f) Presets are frozen: Standard (grip=engage, trigger analog, A =
  // precision, X analog roll) and Alternative (grip=engage, trigger
  // precision, A/B digital roll, Y analog gripper, X none).
  assert.deepEqual(Bindings.standardBindings(), {
    grip: 'engage', trigger: 'gripper_analog', face_primary: 'precision_toggle', face_secondary: 'none',
    thumbstick_y: 'none', thumbstick_x: 'wrist_roll_analog',
  }, 'Standard preset frozen');
  assert.deepEqual(Bindings.alternativeBindings(), {
    grip: 'engage', trigger: 'precision_toggle', face_primary: 'wrist_roll_right', face_secondary: 'wrist_roll_left',
    thumbstick_y: 'gripper_analog', thumbstick_x: 'none',
  }, 'Alternative preset frozen');

  // ---- Mapping change while engaged: one falling edge + fresh-engage latch ----
  r = freshResolver();
  r.sample(physical({ grip: false }));
  r.sample(physical({ grip: true }));
  assert.equal(r.sample(physical({ grip: true })).enabled, true, 'precondition: engaged on Standard');
  const change = r.setConfig({ scheme: 'Alternative', bindings: undefined });
  assert.equal(change.changed, true, 'Standard -> Alternative is an effective mapping change');
  assert.equal(change.forcedRelease, true, 'exactly one forced logical release');
  out = r.sample(physical({ grip: true }));
  assert.equal(out.enabled, false, 'held grip cannot re-engage immediately');
  assert.equal(out.engageFalling, false, 'no second falling edge on the next sample');
  assert.equal(out.engageRising, false);
  out = r.sample(physical({ grip: true }));
  assert.equal(out.enabled, false, 'still latched while held');
  out = r.sample(physical({ grip: false }));
  assert.equal(out.enabled, false, 'release re-arms without engaging');
  out = r.sample(physical({ grip: true }));
  assert.equal(out.enabled, true, 'engage works again after input goes <=0.4');
  assert.equal(out.engageRising, true);
  // No-op setConfig while engaged: no release.
  const noop = r.setConfig({ scheme: 'Alternative', bindings: undefined });
  assert.deepEqual(noop, { changed: false, forcedRelease: false }, 'identical setConfig is a no-op');

  // ---- Axis engage is unreachable: no stick-reserve rule ----
  // Neither thumbstick axis can carry engage (compatibility table), so every
  // axis-engage map is rejected with an incompatibility error on the axis
  // input itself — never with a stick-reserve error.
  const stickProbeMaps = {
    x: Object.assign(validCustomMap(), { grip: 'none', thumbstick_x: 'engage' }),
    y: Object.assign(validCustomMap(), { grip: 'none', thumbstick_y: 'engage' }),
  };
  for (const [name, map] of Object.entries(stickProbeMaps)) {
    const checked = Bindings.validateBindings(map);
    assert.equal(checked.valid, false, `${name} engage is invalid`);
    assert.ok(checked.errors.some((entry) => entry.message.indexOf('is not compatible with input') !== -1),
      `${name} reports an incompatibility error`);
    assert.ok(!checked.errors.some((entry) => entry.message ===
      'thumbstick_x and other thumbstick directions must be none when a thumbstick direction is the engage input'),
    `${name} never reports the removed stick-reserve error`);
  }

  // ---- Deterministic per-action analog arbitration (duplicate holders) ----
  // Duplicate non-Clutch actions are LEGAL. Per action: owner + per-source
  // last; first sample baselines without claiming (neutral out); a source
  // claims/steals when |now-last| > 0.01 (ANALOG_SOURCE_EPSILON); last mover
  // in INPUT_IDS order wins ties; owner holds until another moves; owner
  // malformed => neutral + cleared; single-holder maps bypass (byte-identical).
  assert.equal(Bindings.ANALOG_SOURCE_EPSILON, 0.01, 'arbitration epsilon is 0.01');
  {
    const dupeGripMap = {
      grip: 'gripper_analog', trigger: 'gripper_analog', face_primary: 'engage',
      face_secondary: 'none', thumbstick_y: 'none', thumbstick_x: 'none',
    };
    assert.equal(Bindings.validateBindings(dupeGripMap).valid, true, 'dupe gripper map is valid');
    const runSeq = (resolver, seq) => seq.map((p) => resolver.sample(physical(p)).trigger);
    // (1) First-mover claims, second static source ignored.
    r = freshResolver();
    r.setConfig({ scheme: 'Custom', bindings: dupeGripMap });
    let seqOut = runSeq(r, [
      { gripAnalog: 0.5, trigger: 0.5 }, // baseline => neutral
      { gripAnalog: 0.8, trigger: 0.5 }, // grip moves => claims
      { gripAnalog: 0.8, trigger: 0.5 }, // static => owner holds
    ]);
    assert.deepEqual(seqOut, [0.5, 0.8, 0.8], 'first-mover claims, static ignored');
    // (2) Second meaningful move steals and stays owner.
    seqOut = runSeq(r, [
      { gripAnalog: 0.8, trigger: 0.2 }, // trigger moves => steals
      { gripAnalog: 0.8, trigger: 0.25 }, // trigger moves again => holds
      { gripAnalog: 0.8, trigger: 0.25 }, // static => holds
    ]);
    assert.deepEqual(seqOut, [0.2, 0.25, 0.25], 'second mover steals and holds');
    // (3) Sub-epsilon noise never steals.
    seqOut = runSeq(r, [
      { gripAnalog: 0.805, trigger: 0.25 }, // grip +0.005 => no steal
      { gripAnalog: 0.809, trigger: 0.25 }, // grip +0.004 => no steal
      { gripAnalog: 0.809, trigger: 0.251 }, // trigger +0.001 => holds trivially
    ]);
    assert.deepEqual(seqOut, [0.25, 0.25, 0.251], 'sub-epsilon noise never steals');
    // (4) Malformed owner => neutral + cleared, next mover claims.
    seqOut = runSeq(r, [
      { gripAnalog: 0.809, trigger: 'bogus' }, // owner (trigger) malformed => neutral
      { gripAnalog: 0.809, trigger: 0.251 }, // trigger back at same value => no claim (neutral)
      { gripAnalog: 0.3, trigger: 0.251 }, // grip moves => claims
    ]);
    assert.deepEqual(seqOut, [0.5, 0.5, 0.3], 'malformed owner neutral+cleared, next mover claims');
    // setConfig mapping change clears arbitration: baselines re-establish neutrally.
    r.setConfig({ scheme: 'Standard', bindings: undefined });
    r.setConfig({ scheme: 'Custom', bindings: dupeGripMap });
    out = r.sample(physical({ gripAnalog: 0.9, trigger: 0.1 }));
    assert.equal(out.trigger, 0.5, 'post-config first sample baselines neutrally (no claim)');
    out = r.sample(physical({ gripAnalog: 0.9, trigger: 0.4 }));
    assert.equal(out.trigger, 0.4, 'next mover claims after reset');
    // (5) Single-source streams byte-identical (no neutral gating).
    const singleMap = {
      grip: 'engage', trigger: 'gripper_analog', face_primary: 'none', face_secondary: 'none',
      thumbstick_y: 'none', thumbstick_x: 'none',
    };
    r = freshResolver();
    r.setConfig({ scheme: 'Custom', bindings: singleMap });
    for (const v of [0, 0.25, 0.5, 0.75, 1]) {
      out = r.sample(physical({ trigger: v }));
      assert.equal(out.trigger, v, `single-source transmits ${v} immediately`);
    }
    // Roll arbitration vectors (both axes share wrist_roll_analog).
    const dupeRollMap = {
      grip: 'engage', trigger: 'none', face_primary: 'none', face_secondary: 'none',
      thumbstick_y: 'wrist_roll_analog', thumbstick_x: 'wrist_roll_analog',
    };
    assert.equal(Bindings.validateBindings(dupeRollMap).valid, true, 'dupe roll map is valid');
    const runRoll = (resolver, seq) => seq.map((p) => resolver.sample(physical(p)).joystickX);
    r = freshResolver();
    r.setConfig({ scheme: 'Custom', bindings: dupeRollMap });
    let rollOut = runRoll(r, [
      { joystickX: 0, joystickY: 0 }, // baseline => neutral
      { joystickX: 0.6, joystickY: 0 }, // X moves => claims
      { joystickX: 0.6, joystickY: 0 }, // static => holds
    ]);
    assert.deepEqual(rollOut, [0, 0.6, 0.6], 'roll first-mover claims');
    rollOut = runRoll(r, [
      { joystickX: 0.6, joystickY: -0.5 }, // Y moves (roll +0.5) => steals
      { joystickX: 0.6, joystickY: -0.5 }, // static => holds
    ]);
    assert.deepEqual(rollOut, [0.5, 0.5], 'roll second mover steals');
    rollOut = runRoll(r, [
      { joystickX: 0.605, joystickY: -0.5 }, // X +0.005 => no steal
    ]);
    assert.deepEqual(rollOut, [0.5], 'roll sub-epsilon never steals');
    rollOut = runRoll(r, [
      { joystickX: 0.605, joystickY: 'bogus' }, // owner (Y) malformed => neutral
      { joystickX: 0.605, joystickY: -0.5 }, // Y back at same => neutral (no claim)
      { joystickX: 0.1, joystickY: -0.5 }, // X moves => claims
    ]);
    assert.deepEqual(rollOut, [0, 0, 0.1], 'roll malformed neutral+cleared, next mover claims');
    // (5b) Same-tick tie-break: BOTH mapped sources move meaningfully on the
    // same tick => the LATER holder in INPUT_IDS order wins, pinned
    // explicitly (trigger beats grip; thumbstick_x beats thumbstick_y).
    r = freshResolver();
    r.setConfig({ scheme: 'Custom', bindings: dupeGripMap });
    seqOut = runSeq(r, [
      { gripAnalog: 0.5, trigger: 0.5 }, // baseline => neutral
      { gripAnalog: 0.8, trigger: 0.2 }, // BOTH move => trigger (later) wins
    ]);
    assert.deepEqual(seqOut, [0.5, 0.2], 'tie-break: later INPUT_IDS holder (trigger) wins');
    r = freshResolver();
    r.setConfig({ scheme: 'Custom', bindings: dupeRollMap });
    rollOut = runRoll(r, [
      { joystickX: 0, joystickY: 0 }, // baseline => neutral
      { joystickX: 0.6, joystickY: -0.5 }, // BOTH move (roll 0 -> 0.5) => thumbstick_x (later) wins
    ]);
    assert.deepEqual(rollOut, [0, 0.6], 'tie-break: later INPUT_IDS holder (thumbstick_x) wins');
    // (5c) Same-tick no-claim: the owner goes malformed on the EXACT tick a
    // healthy source also moves => output exactly neutral, ownership cleared,
    // NO claim that tick; the healthy source holding still stays neutral,
    // then claims on its next meaningful move.
    r = freshResolver();
    r.setConfig({ scheme: 'Custom', bindings: dupeGripMap });
    seqOut = runSeq(r, [
      { gripAnalog: 0.5, trigger: 0.5 }, // baseline => neutral
      { gripAnalog: 0.8, trigger: 0.5 }, // grip moves => claims
      { gripAnalog: 'bogus', trigger: 0.2 }, // owner malformed + trigger moves => neutral, cleared
      { gripAnalog: 0.8, trigger: 0.2 }, // healthy holds => still neutral (no claim)
      { gripAnalog: 0.8, trigger: 0.4 }, // healthy moves => claims
    ]);
    assert.deepEqual(seqOut, [0.5, 0.8, 0.5, 0.5, 0.4],
      'malformed-owner tick claims nothing; next healthy move claims');
    r = freshResolver();
    r.setConfig({ scheme: 'Custom', bindings: dupeRollMap });
    rollOut = runRoll(r, [
      { joystickX: 0, joystickY: 0 }, // baseline => neutral
      { joystickX: 0.6, joystickY: 0 }, // X moves => claims
      { joystickX: 'bogus', joystickY: -0.5 }, // owner malformed + Y moves => neutral, cleared
      { joystickX: 0.6, joystickY: -0.5 }, // healthy holds => still neutral (no claim)
      { joystickX: 0.6, joystickY: -0.8 }, // healthy moves (roll 0.5 -> 0.8) => claims
    ]);
    assert.deepEqual(rollOut, [0, 0.6, 0, 0, 0.8],
      'roll malformed-owner tick claims nothing; next healthy move claims');
    // (6) Digital precedence unchanged.
    const digRollMap = {
      grip: 'engage', trigger: 'none', face_primary: 'wrist_roll_left', face_secondary: 'none',
      thumbstick_y: 'none', thumbstick_x: 'wrist_roll_analog',
    };
    r = freshResolver();
    r.setConfig({ scheme: 'Custom', bindings: digRollMap });
    out = r.sample(physical({ buttonA: true, joystickX: 0.9 }));
    assert.equal(out.joystickX, -1, 'digital left beats analog');
    out = r.sample(physical({ buttonA: false, joystickX: 0.9 }));
    assert.equal(out.joystickX, 0.9, 'analog applies with no digital');
    const anaPlusDigGrip = {
      grip: 'engage', trigger: 'gripper_analog', face_primary: 'gripper_close', face_secondary: 'none',
      thumbstick_y: 'none', thumbstick_x: 'none',
    };
    r = freshResolver();
    r.setConfig({ scheme: 'Custom', bindings: anaPlusDigGrip });
    out = r.sample(physical({ trigger: 0.7, buttonA: true }));
    assert.equal(out.trigger, 0.0, 'digital close beats analog');
    out = r.sample(physical({ trigger: 0.7 }));
    assert.equal(out.trigger, 0.5, 'release tick is exactly neutral (no analog resume)');
    r.setConfig({
      scheme: 'Custom',
      bindings: Object.assign({}, anaPlusDigGrip, { face_secondary: 'gripper_open' }),
    });
    out = r.sample(physical({ trigger: 0.7, buttonA: true, buttonB: true }));
    assert.equal(out.trigger, 0.5, 'both digitals cancel to 0.5 over analog');
    out = r.sample(physical({ trigger: 0.7, buttonB: true }));
    assert.equal(out.trigger, 1.0, 'digital open beats analog');
  }

  // ---- Grip-analog cold start + digital override combos (regression) ----
  // (a) Single-source Grip cold start: the first sample transmits
  // immediately (no baseline wait; the single-holder path is stateless).
  {
    r = freshResolver();
    r.setConfig({ scheme: 'Custom', bindings: gripAnalogMap() });
    out = r.sample(physical({ gripAnalog: 0.0 }));
    assert.equal(out.trigger, 0.0, 'grip cold start transmits 0.0 immediately');
    out = r.sample(physical({ gripAnalog: 0.9 }));
    assert.equal(out.trigger, 0.9, 'grip squeeze follows on the next tick');
  }
  // (b) Post-setConfig squeeze: a mapping apply at rest holds the snapshot
  // until the grip moves, then transmits.
  {
    r = freshResolver();
    out = r.sample(physical({ grip: false, gripAnalog: 0.0, trigger: 0.0 }));
    assert.equal(out.trigger, 0.0, 'precondition: Standard rest reads trigger 0.0');
    r.setConfig({ scheme: 'Custom', bindings: gripAnalogMap() });
    out = r.sample(physical({ gripAnalog: 0.0 }));
    assert.equal(out.trigger, 0.0, 'mapping change itself never steps the gripper');
    out = r.sample(physical({ gripAnalog: 0.65 }));
    assert.equal(out.trigger, 0.65, 'grip motion releases the hold and transmits');
  }
  // (d) Digital override combos on the real sample path: every analog
  // source yields to a digital hold, and a digital press INTERRUPTS analog
  // ownership. The release tick emits exactly 0.5 — the previous analog
  // command never resumes on its own. Single-holder maps then hold neutral
  // until the source moves deliberately beyond ANALOG_SOURCE_EPSILON (the
  // re-acquire gate); multi-holder maps re-arbitrate from the release
  // baselines, so movement during the hold never claims.
  {
    // Trigger analog active -> Open held overrides -> release neutral ->
    // steady holds neutral -> sub-epsilon drift holds neutral -> deliberate
    // move reacquires.
    r = freshResolver();
    r.setConfig({
      scheme: 'Custom',
      bindings: {
        grip: 'engage', trigger: 'gripper_analog',
        face_primary: 'gripper_open', face_secondary: 'gripper_close',
        thumbstick_y: 'none', thumbstick_x: 'none',
      },
    });
    out = r.sample(physical({ trigger: 0.8 }));
    assert.equal(out.trigger, 0.8, 'trigger analog drives the wire');
    out = r.sample(physical({ trigger: 0.8, buttonA: true }));
    assert.equal(out.trigger, 1.0, 'digital open overrides trigger analog');
    out = r.sample(physical({ trigger: 0.8 }));
    assert.equal(out.trigger, 0.5, 'release tick is exactly neutral (no resume)');
    out = r.sample(physical({ trigger: 0.8 }));
    assert.equal(out.trigger, 0.5, 'steady analog does not resume after a digital interrupt');
    out = r.sample(physical({ trigger: 0.805 }));
    assert.equal(out.trigger, 0.5, 'sub-epsilon drift does not reacquire');
    out = r.sample(physical({ trigger: 0.9 }));
    assert.equal(out.trigger, 0.9, 'deliberate trigger move reacquires after release');
    out = r.sample(physical({ trigger: 0.9, buttonB: true }));
    assert.equal(out.trigger, 0.0, 'digital close overrides trigger analog');
    out = r.sample(physical({ trigger: 0.9 }));
    assert.equal(out.trigger, 0.5, 'second release tick is exactly neutral');
    out = r.sample(physical({ trigger: 0.7 }));
    assert.equal(out.trigger, 0.7, 'deliberate move the other way reacquires too');
    // Thumbstick analog -> Close held overrides -> release neutral -> steady
    // holds neutral -> deliberate stick move reacquires.
    r = freshResolver();
    r.setConfig({
      scheme: 'Custom',
      bindings: {
        grip: 'engage', trigger: 'none', face_primary: 'none', face_secondary: 'gripper_close',
        thumbstick_y: 'gripper_analog', thumbstick_x: 'none',
      },
    });
    out = r.sample(physical({ joystickY: 0.5 }));
    assert.equal(out.trigger, 0.25, 'stick analog drives the wire (Y 0.5 -> 0.25 via Y-up sign)');
    out = r.sample(physical({ joystickY: 0.5, buttonB: true }));
    assert.equal(out.trigger, 0.0, 'digital close overrides stick analog');
    out = r.sample(physical({ joystickY: 0.5 }));
    assert.equal(out.trigger, 0.5, 'release tick is exactly neutral (no resume)');
    out = r.sample(physical({ joystickY: 0.5 }));
    assert.equal(out.trigger, 0.5, 'steady stick does not resume after a digital interrupt');
    out = r.sample(physical({ joystickY: -0.5 }));
    assert.equal(out.trigger, 0.75, 'deliberate stick move reacquires (Y -0.5 -> 0.75 via Y-up sign)');
    // Grip analog -> face override -> release neutral -> steady holds neutral
    // -> deliberate squeeze reacquires (clutch on trigger).
    r = freshResolver();
    r.setConfig({
      scheme: 'Custom',
      bindings: {
        grip: 'gripper_analog', trigger: 'engage',
        face_primary: 'gripper_close', face_secondary: 'none',
        thumbstick_y: 'none', thumbstick_x: 'none',
      },
    });
    out = r.sample(physical({ gripAnalog: 0.3, trigger: 0.0 }));
    assert.equal(out.trigger, 0.3, 'grip analog drives the wire');
    out = r.sample(physical({ gripAnalog: 0.3, trigger: 0.0, buttonA: true }));
    assert.equal(out.trigger, 0.0, 'digital close overrides grip analog');
    out = r.sample(physical({ gripAnalog: 0.3, trigger: 0.0 }));
    assert.equal(out.trigger, 0.5, 'release tick is exactly neutral (no resume)');
    out = r.sample(physical({ gripAnalog: 0.3, trigger: 0.0 }));
    assert.equal(out.trigger, 0.5, 'steady grip does not resume after a digital interrupt');
    out = r.sample(physical({ gripAnalog: 0.45, trigger: 0.0 }));
    assert.equal(out.trigger, 0.45, 'deliberate squeeze reacquires after release');
    // Close-mode digitals keep their flipped values over analog; release is
    // still exactly neutral and still needs a deliberate re-move.
    r = freshResolver();
    r.setConfig({
      scheme: 'Custom',
      bindings: {
        grip: 'engage', trigger: 'gripper_analog',
        face_primary: 'gripper_open', face_secondary: 'none',
        thumbstick_y: 'none', thumbstick_x: 'none',
      },
      gripper_trigger_mode: 'Press Trigger to Close',
    });
    out = r.sample(physical({ trigger: 0.8, buttonA: true }));
    assert.equal(out.trigger, 0.0, 'close-mode digital open reads 0.0 over analog');
    out = r.sample(physical({ trigger: 0.8 }));
    assert.equal(out.trigger, 0.5, 'close-mode release tick is exactly neutral');
    out = r.sample(physical({ trigger: 0.8 }));
    assert.equal(out.trigger, 0.5, 'close-mode steady analog does not resume');
    out = r.sample(physical({ trigger: 0.6 }));
    assert.equal(out.trigger, 0.6, 'close-mode deliberate move reacquires');
    // Multiple analogs + digitals: the digital press INTERRUPTS analog
    // ownership (behavioral: release is neutral, owner steady stays neutral,
    // and only a deliberate move claims).
    r = freshResolver();
    r.setConfig({
      scheme: 'Custom',
      bindings: {
        grip: 'gripper_analog', trigger: 'gripper_analog',
        face_primary: 'engage', face_secondary: 'gripper_close',
        thumbstick_y: 'none', thumbstick_x: 'none',
      },
    });
    const ownSeq = [
      { gripAnalog: 0.5, trigger: 0.5 }, // baseline => neutral
      { gripAnalog: 0.8, trigger: 0.5 }, // grip moves => claims
      { gripAnalog: 0.8, trigger: 0.5, buttonB: true }, // digital close => 0.0
      { gripAnalog: 0.8, trigger: 0.5 }, // release tick => neutral, owner cancelled
      { gripAnalog: 0.8, trigger: 0.5 }, // owner steady => still neutral (no resume)
      { gripAnalog: 0.8, trigger: 0.2 }, // trigger moves => claims
    ].map((p) => r.sample(physical(p)).trigger);
    assert.deepEqual(ownSeq, [0.5, 0.8, 0.0, 0.5, 0.5, 0.2], 'digital press interrupts analog ownership');
  }

  // ---- Digital-interrupt regressions (neutral-then-reacquire) ----
  // A. Trigger owns (multi-holder) -> digital Open wins -> release -> 0.5 ->
  //    steady Trigger stays 0.5 -> deliberate Trigger move reacquires.
  {
    r = freshResolver();
    r.setConfig({
      scheme: 'Custom',
      bindings: {
        grip: 'engage', trigger: 'gripper_analog',
        face_primary: 'gripper_open', face_secondary: 'gripper_close',
        thumbstick_y: 'gripper_analog', thumbstick_x: 'none',
      },
    });
    const seqA = [
      { trigger: 0.5, joystickY: 0 }, // baseline => neutral
      { trigger: 0.8, joystickY: 0 }, // trigger moves => owns
      { trigger: 0.8, joystickY: 0, buttonA: true }, // digital open => 1.0
      { trigger: 0.8, joystickY: 0 }, // release tick => neutral
      { trigger: 0.8, joystickY: 0 }, // steady => still neutral (no resume)
      { trigger: 0.95, joystickY: 0 }, // trigger moves => reacquires
    ].map((p) => r.sample(physical(p)).trigger);
    assert.deepEqual(seqA, [0.5, 0.8, 1.0, 0.5, 0.5, 0.95], 'A: trigger re-move reacquires after digital open');
  }
  // B. Thumbstick owns (multi-holder) -> digital Close wins -> release ->
  //    0.5 -> steady stick stays 0.5 -> deliberate stick move reacquires.
  {
    r = freshResolver();
    r.setConfig({
      scheme: 'Custom',
      bindings: {
        grip: 'engage', trigger: 'gripper_analog',
        face_primary: 'none', face_secondary: 'gripper_close',
        thumbstick_y: 'gripper_analog', thumbstick_x: 'none',
      },
    });
    const seqB = [
      { trigger: 0.5, joystickY: 0 }, // baseline => neutral
      { trigger: 0.5, joystickY: -0.5 }, // stick moves (0.75) => owns
      { trigger: 0.5, joystickY: -0.5, buttonB: true }, // digital close => 0.0
      { trigger: 0.5, joystickY: -0.5 }, // release tick => neutral
      { trigger: 0.5, joystickY: -0.5 }, // steady => still neutral (no resume)
      { trigger: 0.5, joystickY: 0.5 }, // stick moves (0.25) => reacquires
    ].map((p) => r.sample(physical(p)).trigger);
    assert.deepEqual(seqB, [0.5, 0.75, 0.0, 0.5, 0.5, 0.25], 'B: stick re-move reacquires after digital close');
  }
  // C. Grip owns (single-holder) -> digital Open, then digital Close ->
  //    each release is neutral and Grip must move again each time.
  {
    r = freshResolver();
    r.setConfig({
      scheme: 'Custom',
      bindings: {
        grip: 'gripper_analog', trigger: 'engage',
        face_primary: 'gripper_open', face_secondary: 'gripper_close',
        thumbstick_y: 'none', thumbstick_x: 'none',
      },
    });
    const seqC = [
      { gripAnalog: 0.3, trigger: 0.0 }, // grip drives
      { gripAnalog: 0.3, trigger: 0.0, buttonA: true }, // digital open => 1.0
      { gripAnalog: 0.3, trigger: 0.0 }, // release tick => neutral
      { gripAnalog: 0.3, trigger: 0.0 }, // steady => still neutral
      { gripAnalog: 0.6, trigger: 0.0 }, // grip moves => reacquires
      { gripAnalog: 0.6, trigger: 0.0, buttonB: true }, // digital close => 0.0
      { gripAnalog: 0.6, trigger: 0.0 }, // release tick => neutral
      { gripAnalog: 0.6, trigger: 0.0 }, // steady => still neutral
      { gripAnalog: 0.2, trigger: 0.0 }, // grip moves => reacquires
    ].map((p) => r.sample(physical(p)).trigger);
    assert.deepEqual(seqC, [0.3, 1.0, 0.5, 0.5, 0.6, 0.0, 0.5, 0.5, 0.2],
      'C: grip re-move reacquires after each digital release');
  }
  // D. Two analog holders: trigger owns -> digital held WHILE the thumbstick
  //    moves -> release is neutral and the in-hold stick motion never claims;
  //    only a post-release deliberate move acquires.
  {
    r = freshResolver();
    r.setConfig({
      scheme: 'Custom',
      bindings: {
        grip: 'engage', trigger: 'gripper_analog',
        face_primary: 'gripper_open', face_secondary: 'none',
        thumbstick_y: 'gripper_analog', thumbstick_x: 'none',
      },
    });
    const seqD = [
      { trigger: 0.5, joystickY: 0 }, // baseline => neutral
      { trigger: 0.8, joystickY: 0 }, // trigger moves => owns
      { trigger: 0.8, joystickY: 0, buttonA: true }, // digital open => 1.0
      { trigger: 0.8, joystickY: -0.5, buttonA: true }, // stick moves under hold => still 1.0
      { trigger: 0.8, joystickY: -0.5 }, // release tick => neutral
      { trigger: 0.8, joystickY: -0.5 }, // steady => still neutral (in-hold move claimed nothing)
      { trigger: 0.8, joystickY: 0.5 }, // post-release stick move (0.25) => acquires
    ].map((p) => r.sample(physical(p)).trigger);
    assert.deepEqual(seqD, [0.5, 0.8, 1.0, 1.0, 0.5, 0.5, 0.25],
      'D: in-hold motion never claims; post-release move acquires');
  }
  // E. Both digital Open+Close held -> neutral with ownership cancelled ->
  //    release both -> still neutral.
  {
    r = freshResolver();
    r.setConfig({
      scheme: 'Custom',
      bindings: {
        grip: 'gripper_analog', trigger: 'engage',
        face_primary: 'gripper_open', face_secondary: 'gripper_close',
        thumbstick_y: 'none', thumbstick_x: 'none',
      },
    });
    const seqE = [
      { gripAnalog: 0.3, trigger: 0.0 }, // grip drives
      { gripAnalog: 0.3, trigger: 0.0, buttonA: true, buttonB: true }, // both => neutral
      { gripAnalog: 0.3, trigger: 0.0 }, // release both => still neutral
      { gripAnalog: 0.3, trigger: 0.0 }, // steady => still neutral
      { gripAnalog: 0.55, trigger: 0.0 }, // deliberate move => reacquires
    ].map((p) => r.sample(physical(p)).trigger);
    assert.deepEqual(seqE, [0.3, 0.5, 0.5, 0.5, 0.55], 'E: both-held cancels ownership; release stays neutral');
  }
  // F. Digital-only mapping (no analog holders) is exactly as before:
  //    digitals win, both cancel, release rests at 0.5 — with no analog
  //    arbitration bookkeeping involved.
  {
    r = freshResolver();
    r.setConfig({
      scheme: 'Custom',
      bindings: {
        grip: 'engage', trigger: 'none',
        face_primary: 'gripper_open', face_secondary: 'gripper_close',
        thumbstick_y: 'none', thumbstick_x: 'none',
      },
    });
    const seqF = [
      { buttonA: true }, // open => 1.0
      { buttonB: true }, // close => 0.0
      { buttonA: true, buttonB: true }, // both => 0.5
      {}, // release => 0.5
    ].map((p) => r.sample(physical(p)).trigger);
    assert.deepEqual(seqF, [1.0, 0.0, 0.5, 0.5], 'F: digital-only behavior unchanged');
  }

  // ---- Fresh engage on ANY effective mapping change (even disengaged) ----
  // A physically-held NEW engage input must first read <= 0.4 before it can
  // engage; the latch arms on every effective change, not just while engaged.
  r = freshResolver();
  out = r.sample(physical({ grip: false, trigger: 0.9 }));
  assert.equal(out.enabled, false, 'precondition: disengaged with trigger held');
  r.setConfig({ scheme: 'Custom', bindings: triggerEngageMap() });
  out = r.sample(physical({ trigger: 0.9 }));
  assert.equal(out.enabled, false, 'held new engage input cannot engage without a fresh press');
  assert.equal(out.engageRising, false);
  out = r.sample(physical({ trigger: 0.9 }));
  assert.equal(out.enabled, false, 'still latched while held');
  out = r.sample(physical({ trigger: 0.4 }));
  assert.equal(out.enabled, false, 'release re-arms without engaging');
  out = r.sample(physical({ trigger: 0.9 }));
  assert.equal(out.enabled, true, 'fresh press engages after release');
  assert.equal(out.engageRising, true);
  // Reverse direction: Custom trigger-engage -> Standard while grip is held.
  r = freshResolver();
  r.setConfig({ scheme: 'Custom', bindings: triggerEngageMap() });
  r.sample(physical({ trigger: 0 })); // clear the latch (trigger is the engage input)
  r.setConfig({ scheme: 'Standard', bindings: undefined });
  out = r.sample(physical({ grip: true, trigger: 0 }));
  assert.equal(out.enabled, false, 'held grip cannot engage Standard without a fresh press');
  out = r.sample(physical({ grip: false }));
  assert.equal(out.enabled, false);
  out = r.sample(physical({ grip: true }));
  assert.equal(out.enabled, true, 'grip engages after release');
  assert.equal(out.engageRising, true);

  // ---- Gripper continuity across effective mapping changes ----
  // The mapping change itself must never step the gripper: the pre-change
  // value is held until a gripper-relevant physical input changes.
  r = freshResolver();
  r.setConfig({ scheme: 'Alternative', bindings: undefined });
  out = r.sample(physical({ trigger: 0, buttonA: false, buttonB: false, grip: false }));
  assert.equal(out.trigger, 0.5, 'Alternative rest holds neutral');
  r.setConfig({ scheme: 'Standard', bindings: undefined });
  out = r.sample(physical({ trigger: 0 }));
  assert.equal(out.trigger, 0.5, 'Alternative -> Standard at rest: no 0.5 -> 0.0 step');
  assert.equal(out.enabled, false);
  out = r.sample(physical({ trigger: 0 }));
  assert.equal(out.trigger, 0.5, 'hold persists while the signature is unchanged');
  out = r.sample(physical({ trigger: 0.3 }));
  assert.equal(out.trigger, 0.3, 'trigger movement resumes normal synthesis');
  // Standard -> Alternative at rest holds the pre-change raw value.
  r = freshResolver();
  out = r.sample(physical({ trigger: 0.2 }));
  assert.equal(out.trigger, 0.2, 'Standard raw pass-through');
  r.setConfig({ scheme: 'Alternative', bindings: undefined });
  out = r.sample(physical({ trigger: 0.2 }));
  assert.equal(out.trigger, 0.2, 'Standard -> Alternative at rest holds the pre-change value');
  out = r.sample(physical({ trigger: 0.25 }));
  assert.equal(out.trigger, 0.5, 'movement resumes the new mapping (Alternative trigger is Precision Mode, not gripper)');
  // Custom analog -> Standard with the same raw value: no step either way.
  const analogCustom = {
    grip: 'engage', trigger: 'gripper_analog', face_primary: 'none', face_secondary: 'none',
    thumbstick_y: 'none', thumbstick_x: 'none',
  };
  assert.equal(Bindings.validateBindings(analogCustom).valid, true, 'analog custom map is valid');
  r = freshResolver();
  r.setConfig({ scheme: 'Custom', bindings: analogCustom });
  out = r.sample(physical({ grip: false, trigger: 0.3 }));
  assert.equal(out.trigger, 0.3);
  r.setConfig({ scheme: 'Standard', bindings: undefined });
  out = r.sample(physical({ grip: false, trigger: 0.3 }));
  assert.equal(out.trigger, 0.3, 'same raw value across the change produces no step');
  // A held digital button keeps the old command until release/re-press.
  // (E1 Alternative carries no digital gripper action, so this uses an
  // equivalent Custom digital-close map; faces still allow gripper_close.)
  const digitalCloseMap = {
    grip: 'engage', trigger: 'none', face_primary: 'gripper_close', face_secondary: 'none',
    thumbstick_y: 'none', thumbstick_x: 'none',
  };
  assert.equal(Bindings.validateBindings(digitalCloseMap).valid, true, 'digital-close map is valid');
  r = freshResolver();
  r.setConfig({ scheme: 'Custom', bindings: digitalCloseMap, gripper_trigger_mode: 'Press Trigger to Open' });
  out = r.sample(physical({ buttonA: true, trigger: 0 }));
  assert.equal(out.trigger, 0.0, 'A held: close command under the digital-close map');
  r.setConfig({ scheme: 'Standard', bindings: undefined });
  out = r.sample(physical({ buttonA: true, trigger: 0 }));
  assert.equal(out.trigger, 0.0, 'held digital button keeps the old command across the change');
  out = r.sample(physical({ buttonA: false, trigger: 0.6 }));
  assert.equal(out.trigger, 0.6, 'release resumes raw synthesis under the new mapping');
  // Draft-only changes (changed===false) never arm the hold.
  r = freshResolver();
  r.setConfig({ scheme: 'Custom', bindings: digitalCloseMap });
  r.sample(physical({}));
  const modeFlip = r.setConfig({ scheme: 'Custom', bindings: digitalCloseMap, gripper_trigger_mode: 'Press Trigger to Close' });
  assert.equal(modeFlip.changed, false, 'mode-only change is not a mapping change');
  out = r.sample(physical({ buttonA: true }));
  assert.equal(out.trigger, 1.0, 'draft-only change arms no hold: the new mode applies immediately');
  // The hold gates ONLY the gripper output: roll follows the new mapping
  // immediately, and engage still works after a release + fresh press.
  // Note: trigger stays analog here so the held value (0.5) and the
  // resumed synthesis (raw trigger) are distinguishable below.
  const noRollCustom = {
    grip: 'engage', trigger: 'gripper_analog', face_primary: 'none', face_secondary: 'none',
    thumbstick_y: 'none', thumbstick_x: 'none',
  };
  assert.equal(Bindings.validateBindings(noRollCustom).valid, true, 'no-roll custom map is valid');
  r = freshResolver();
  r.setConfig({ scheme: 'Alternative', bindings: undefined });
  r.sample(physical({ grip: false, joystickX: 0.7 }));
  r.setConfig({ scheme: 'Custom', bindings: noRollCustom });
  out = r.sample(physical({ grip: false, joystickX: 0.7 }));
  assert.equal(out.trigger, 0.5, 'gripper held while the signature is unchanged');
  assert.equal(out.joystickX, 0, 'roll follows the new mapping immediately');
  out = r.sample(physical({ grip: false, joystickX: 0 }));
  assert.equal(out.enabled, false, 'release re-arms the fresh-engage latch');
  out = r.sample(physical({ grip: true, trigger: 0.4 }));
  assert.equal(out.enabled, true, 'engage works after release despite the armed gripper hold');
  assert.equal(out.trigger, 0.4, 'the grip change clears the hold: raw synthesis resumes');
  // NOTE: UI-interaction neutralization (manager pins trigger to 0.5 while a
  // vr-button interaction is active) is applied downstream in
  // updateControllerData and therefore wins over any held resolver value;
  // the wire-level precedence is covered in test_b7_controller_axes_mapping.js.
  // ---- Clutch-pin precedence over the continuity hold ----
  // Switching INTO a trigger-engage (clutch) map must never transmit a stale
  // pre-change analog value: the 0.5 clutch pin wins, and the held trigger
  // still needs a fresh release + press to engage (FIX4 latch intact).
  r = freshResolver();
  out = r.sample(physical({ trigger: 0.7 }));
  assert.equal(out.trigger, 0.7, 'Standard raw pass-through before the clutch switch');
  const intoClutch = r.setConfig({ scheme: 'Custom', bindings: triggerEngageMap() });
  assert.equal(intoClutch.changed, true, 'Standard -> clutch is an effective mapping change');
  out = r.sample(physical({ trigger: 0.7 }));
  assert.equal(out.trigger, 0.5, 'clutch pin wins over the hold: no stale 0.7 transmitted');
  assert.equal(out.enabled, false, 'held trigger does not engage after the switch');
  assert.equal(out.engageRising, false);
  out = r.sample(physical({ trigger: 0.7 }));
  assert.equal(out.trigger, 0.5, 'pin persists while the trigger is held');
  assert.equal(out.enabled, false);
  out = r.sample(physical({ trigger: 0.4 }));
  assert.equal(out.enabled, false, 'release re-arms without engaging');
  out = r.sample(physical({ trigger: 0.65 }));
  assert.equal(out.enabled, true, 'fresh press engages after release');
  assert.equal(out.engageRising, true);
  assert.equal(out.trigger, 0.5, 'clutch trigger still transmits 0.5 while engaged');
  // Reverse direction: clutch (0.5) -> analog map with the trigger at rest
  // still holds 0.5 until the trigger physically moves (continuity intact).
  r = freshResolver();
  r.setConfig({ scheme: 'Custom', bindings: triggerEngageMap() });
  r.sample(physical({ trigger: 0 }));
  r.setConfig({ scheme: 'Standard', bindings: undefined });
  out = r.sample(physical({ trigger: 0 }));
  assert.equal(out.trigger, 0.5, 'clutch -> Standard at rest holds 0.5, no 0.5 -> 0.0 step');
  out = r.sample(physical({ trigger: 0 }));
  assert.equal(out.trigger, 0.5, 'hold persists while the signature is unchanged');
  out = r.sample(physical({ trigger: 0.3 }));
  assert.equal(out.trigger, 0.3, 'trigger movement resumes raw synthesis');

  // ---- Gripper continuity releases on thumbstick motion (axis-mapped gripper) ----
  // The gripper signature tracks the sanitized stick axes: after an effective
  // mapping change into an axis-mapped gripper map, moving the stick releases
  // the hold and the new mapping's synthesis applies (previously the pinned
  // pre-change value stuck with hands off the stick).
  const stickAxisMap = {
    grip: 'engage', trigger: 'none', face_primary: 'none', face_secondary: 'none',
    thumbstick_y: 'none', thumbstick_x: 'gripper_analog',
  };
  assert.equal(Bindings.validateBindings(stickAxisMap).valid, true, 'axis-gripper map is valid');
  r = freshResolver();
  out = r.sample(physical({ trigger: 0.7 }));
  assert.equal(out.trigger, 0.7, 'Standard raw pass-through before the axis-map switch');
  r.setConfig({ scheme: 'Custom', bindings: stickAxisMap });
  out = r.sample(physical({ trigger: 0.7, joystickX: 0, joystickY: 0 }));
  assert.equal(out.trigger, 0.7, 'hold pins the pre-change value while no relevant input moves');
  out = r.sample(physical({ trigger: 0.7, joystickX: 'bogus', joystickY: 0 }));
  assert.equal(out.trigger, 0.7, 'malformed stick sanitizes to neutral 0: signature unchanged, hold persists');
  out = r.sample(physical({ trigger: 0.7, joystickX: 0, joystickY: 0 }));
  assert.equal(out.trigger, 0.7, 'hold still suppresses the step while the signature is unchanged');
  out = r.sample(physical({ trigger: 0.7, joystickX: 0, joystickY: -1 }));
  assert.equal(out.trigger, 0.5, 'stick Y motion releases the hold: centered X synthesizes 0.5');
  out = r.sample(physical({ trigger: 0.7, joystickX: -1, joystickY: -1 }));
  assert.equal(out.trigger, 0, 'stick-left motion releases the hold: axis unit (-1+1)/2 = 0 applies');
  out = r.sample(physical({ trigger: 0.7, joystickX: 0, joystickY: 0 }));
  assert.equal(out.trigger, 0.5, 'releasing the stick returns neutral');
  // Separately: a Y-axis gripper map.
  const stickYMap = {
    grip: 'engage', trigger: 'none', face_primary: 'none', face_secondary: 'none',
    thumbstick_y: 'gripper_analog', thumbstick_x: 'none',
  };
  assert.equal(Bindings.validateBindings(stickYMap).valid, true, 'Y-axis gripper map is valid');
  r = freshResolver();
  out = r.sample(physical({ trigger: 0.2 }));
  assert.equal(out.trigger, 0.2, 'Standard raw pass-through before the Y-map switch');
  r.setConfig({ scheme: 'Custom', bindings: stickYMap });
  out = r.sample(physical({ trigger: 0.2, joystickX: 0, joystickY: 0 }));
  assert.equal(out.trigger, 0.2, 'hold pins the pre-change value while the stick rests');
  out = r.sample(physical({ trigger: 0.2, joystickX: 0, joystickY: -1 }));
  assert.equal(out.trigger, 1, 'stick-up motion releases the hold: up=>1 applies');
  out = r.sample(physical({ trigger: 0.2, joystickX: 0, joystickY: 0 }));
  assert.equal(out.trigger, 0.5, 'releasing the stick returns neutral');
  // Clutch-pin exception unchanged: switching into trigger=engage still pins 0.5.
  r = freshResolver();
  out = r.sample(physical({ trigger: 0.7, joystickX: -0.9 }));
  assert.equal(out.trigger, 0.7, 'Standard raw pass-through before the clutch switch (stick deflected)');
  r.setConfig({ scheme: 'Custom', bindings: triggerEngageMap() });
  out = r.sample(physical({ trigger: 0.7, joystickX: -0.9 }));
  assert.equal(out.trigger, 0.5, 'clutch pin still wins even with a deflected stick');

  // ---- Trigger clutch + digital gripper on other inputs ----
  // Regression for the over-broad trigger-engage pin (browser_custom_matrix
  // phase b): with the trigger as the clutch and A/B bound as digital
  // gripper, both directions command the gripper while the trigger engage
  // itself still works and the wire output rests at 0.5 with no digital
  // active. The single-action-per-input rule already keeps the engage-bound
  // trigger out of every gripper set, so no special case is needed.
  const triggerClutchFaceGripper = {
    grip: 'none', trigger: 'engage', face_primary: 'gripper_close', face_secondary: 'gripper_open',
    thumbstick_y: 'none', thumbstick_x: 'none',
  };
  assert.equal(Bindings.validateBindings(triggerClutchFaceGripper).valid, true,
    'trigger-clutch face-gripper map is valid');
  r = freshResolver();
  r.setConfig({ scheme: 'Custom', bindings: triggerClutchFaceGripper });
  out = r.sample(physical({ trigger: 0 }));
  assert.equal(out.enabled, false, 'clutch latch clears on release');
  assert.equal(out.trigger, 0.5, 'no digital active: wire rests at 0.5');
  out = r.sample(physical({ trigger: 1.0 }));
  assert.equal(out.enabled, true, 'trigger press engages the clutch');
  assert.equal(out.engageRising, true);
  assert.equal(out.trigger, 0.5, 'engaged with no digital: still 0.5');
  out = r.sample(physical({ trigger: 1.0, buttonB: true }));
  assert.equal(out.enabled, true, 'B does not disengage the clutch');
  assert.equal(out.trigger, 1.0, 'B opens the gripper under a trigger clutch (mode Open)');
  out = r.sample(physical({ trigger: 1.0, buttonA: true }));
  assert.equal(out.trigger, 0.0, 'A closes the gripper under a trigger clutch (mode Open)');
  out = r.sample(physical({ trigger: 1.0, buttonA: true, buttonB: true }));
  assert.equal(out.trigger, 0.5, 'both digitals cancel to neutral');
  out = r.sample(physical({ trigger: 0.0, buttonA: false, buttonB: false }));
  assert.equal(out.enabled, false, 'trigger release disengages');
  assert.equal(out.engageFalling, true);
  assert.equal(out.trigger, 0.5, 'disengaged rest returns to 0.5');
  // Frozen Standard parity spot-check: raw analog pass-through untouched.
  r = freshResolver();
  r.sample(physical({ grip: false }));
  out = r.sample(physical({ grip: true, trigger: 0.7, joystickX: 0.3 }));
  assert.equal(out.enabled, true, 'Standard grip still engages');
  assert.equal(out.trigger, 0.7, 'Standard raw trigger untouched');
  assert.equal(out.joystickX, 0.3, 'Standard raw roll untouched');

  // ---- Malformed controller input fails neutral (never engages/commands) ----
  // Only well-typed, in-range values are accepted: booleans via
  // typeof === 'boolean', analogs via typeof === 'number' + finite + range
  // (1e-6 epsilon band clamped in). Anything else neutralizes: no engage,
  // analog gripper exactly 0.5, joystick axes exactly 0, digital directions
  // inactive.
  {
    const malformedTrigger = [NaN, Infinity, -Infinity, undefined, null,
      'bogus', '', '0.9', [0.5], [1], { v: 1 }, {}, 2.5, -0.5, 1.0001, -2.5];
    for (const bad of malformedTrigger) {
      r = freshResolver();
      r.sample(physical({ grip: false, trigger: 0, joystickX: 0 }));
      out = r.sample(physical({ grip: false, trigger: bad, joystickX: 0 }));
      assert.equal(out.enabled, false, `malformed trigger ${String(bad)} must not engage`);
      assert.equal(out.engageRising, false, `malformed trigger ${String(bad)} must not rise`);
      assert.equal(out.trigger, 0.5, `malformed trigger ${String(bad)} => gripper exactly 0.5`);
      assert.equal(out.joystickX, 0, `malformed trigger ${String(bad)} leaves roll at 0`);
    }
    // Out-of-range trigger must NOT engage even when the trigger is the clutch.
    for (const bad of [2.5, -0.5, 1.0001, NaN, Infinity, '0.9', [1], { v: 1 }, undefined, null]) {
      r = freshResolver();
      r.setConfig({ scheme: 'Custom', bindings: triggerEngageMap() });
      r.sample(physical({ trigger: 0 }));
      out = r.sample(physical({ trigger: bad }));
      assert.equal(out.enabled, false, `clutch trigger ${String(bad)} must not engage`);
      assert.equal(out.engageRising, false, `clutch trigger ${String(bad)} must not rise`);
      assert.equal(out.trigger, 0.5, `clutch trigger ${String(bad)} still transmits 0.5`);
    }
    // Malformed axes: roll exactly 0 and digital directions inactive.
    const malformedAxes = [NaN, Infinity, -Infinity, undefined, null,
      'bogus', '', '0.9', [0.5], { v: 1 }, {}, 2, -3, 1.5, -1.5];
    for (const bad of malformedAxes) {
      r = freshResolver();
      r.sample(physical({ grip: false, joystickX: 0, joystickY: 0 }));
      out = r.sample(physical({ grip: false, joystickX: bad, joystickY: bad }));
      assert.equal(out.joystickX, 0, `malformed axis ${String(bad)} => roll exactly 0`);
      assert.equal(out.enabled, false, `malformed axis ${String(bad)} must not engage`);
    }
    // Malformed axes must not fire engage inputs either (Standard preset:
    // stick deflection is roll-only, so no axis value can engage).
    r = freshResolver();
    for (const bad of [2, -3, 1.5, NaN, Infinity, '0.9', [1], undefined, null]) {
      r.sample(physical({ joystickX: 0, joystickY: 0 }));
      out = r.sample(physical({ joystickX: bad, joystickY: 0 }));
      assert.equal(out.enabled, false, `axis ${String(bad)} must not engage`);
      assert.equal(out.engageRising, false);
    }
    // Truthy non-booleans count as not pressed.
    for (const bad of ['yes', 'true', 1, 0.5, [true], { pressed: true }, {}]) {
      r = freshResolver();
      r.sample(physical({ grip: false }));
      out = r.sample(physical({ grip: bad, trigger: 0, joystickX: 0 }));
      assert.equal(out.enabled, false, `grip ${String(bad)} must not engage`);
      assert.equal(out.engageRising, false);
    }
    r = freshResolver();
    r.setConfig({ scheme: 'Alternative', bindings: undefined, gripper_trigger_mode: 'Press Trigger to Open' });
    out = r.sample(physical({ buttonA: 'yes', buttonB: 1, trigger: 0 }));
    assert.equal(out.trigger, 0.5, `truthy non-boolean faces stay neutral (got ${out.trigger})`);
    // Float-rounding epsilon band clamps into range; just outside is malformed.
    r = freshResolver();
    out = r.sample(physical({ grip: false, trigger: 1 + 5e-7, joystickX: 1 + 5e-7 }));
    assert.equal(out.trigger, 1, 'trigger 1+5e-7 clamps to 1');
    assert.equal(out.joystickX, 1, 'axis 1+5e-7 clamps to 1');
    out = r.sample(physical({ grip: false, trigger: -5e-7, joystickX: -1 - 5e-7 }));
    assert.equal(out.trigger, 0, 'trigger -5e-7 clamps to 0');
    assert.equal(out.joystickX, -1, 'axis -1-5e-7 clamps to -1');
    r = freshResolver();
    r.sample(physical({ grip: false, trigger: 0, joystickX: 0 }));
    out = r.sample(physical({ grip: false, trigger: 1 + 2e-6, joystickX: 1 + 2e-6 }));
    assert.equal(out.trigger, 0.5, 'trigger 1+2e-6 is malformed => 0.5');
    assert.equal(out.joystickX, 0, 'axis 1+2e-6 is malformed => 0');
  }

  // ---- Fallback logging fires exactly once per distinct invalid signature ----
  Bindings._clearFallbackLogForTests();
  const realWarn = console.warn;
  let warnCount = 0;
  console.warn = () => { warnCount += 1; };
  try {
    const bad = Object.assign(validCustomMap(), { grip: 'none' });
    const rr = freshResolver();
    for (let i = 0; i < 20; i += 1) {
      rr.setConfig({ scheme: 'Custom', bindings: bad });
      rr.sample(physical({ grip: true }));
    }
    assert.equal(warnCount, 1, 'same invalid map warns exactly once across many setConfig/sample calls');
    const bad2 = Object.assign(validCustomMap(), { grip: 'none', trigger: 'gripper_open' });
    for (let i = 0; i < 20; i += 1) {
      rr.setConfig({ scheme: 'Custom', bindings: bad2 });
      rr.sample(physical({ grip: true }));
    }
    assert.equal(warnCount, 2, 'a different invalid map logs again');
  } finally {
    console.warn = realWarn;
  }
  Bindings._clearFallbackLogForTests();

  // ---- Accessors ----
  r = freshResolver();
  assert.equal(r.isFallbackActive(), false, 'Standard starts without fallback');
  assert.deepEqual(r.getValidationErrors(), []);
  r.setConfig({ scheme: 'Custom', bindings: { grip: 'none' } });
  assert.equal(r.isFallbackActive(), true, 'invalid custom activates fallback');
  assert.ok(r.getValidationErrors().length > 0, 'validation errors are exposed');
  assert.equal(r.getEffectiveConfig().scheme, 'Standard');

  // ---- Unknown gripper_trigger_mode defaults to Press Trigger to Open ----
  // (E1 Alternative carries no digital gripper action, so this uses the
  // Custom digital-close map.)
  r = freshResolver();
  r.setConfig({ scheme: 'Custom', bindings: digitalCloseMap, gripper_trigger_mode: 'nonsense' });
  assert.equal(r.getEffectiveConfig().gripper_trigger_mode, 'Press Trigger to Open');
  out = r.sample(physical({ buttonA: true }));
  assert.equal(out.trigger, 0.0, 'unknown mode behaves as Press Trigger to Open');

  console.log('B7 bindings checks passed');
}

try {
  main();
} catch (error) {
  console.error(error);
  process.exit(1);
}
