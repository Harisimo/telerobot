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
// gripper digitally, thumbstick directions drive wrist roll digitally.
function validCustomMap() {
  return {
    grip: 'engage',
    trigger: 'none',
    face_primary: 'gripper_close',
    face_secondary: 'gripper_open',
    thumbstick_x: 'none',
    thumbstick_left: 'wrist_roll_left',
    thumbstick_right: 'wrist_roll_right',
    thumbstick_up: 'none',
    thumbstick_down: 'none',
  };
}

function triggerEngageMap() {
  return {
    grip: 'none',
    trigger: 'engage',
    face_primary: 'none',
    face_secondary: 'none',
    thumbstick_x: 'none',
    thumbstick_left: 'none',
    thumbstick_right: 'none',
    thumbstick_up: 'none',
    thumbstick_down: 'none',
  };
}

function physical(overrides) {
  return Object.assign({
    grip: false, trigger: 0, buttonA: false, buttonB: false, joystickX: 0, joystickY: 0,
  }, overrides || {});
}

function main() {
  // ---- Canonical constants ----
  assert.equal(Bindings.ENGAGE_ON_THRESHOLD, 0.6, 'engage on threshold');
  assert.equal(Bindings.ENGAGE_OFF_THRESHOLD, 0.4, 'engage off threshold');
  assert.deepEqual(Bindings.INPUT_IDS, ['grip', 'trigger', 'face_primary', 'face_secondary',
    'thumbstick_x', 'thumbstick_left', 'thumbstick_right', 'thumbstick_up', 'thumbstick_down']);
  assert.ok(Bindings.COMPATIBILITY.grip.indexOf('gripper_analog') === -1, 'grip cannot be analog');

  // ---- Presets resolve exactly ----
  const std = Bindings.resolveEffectiveConfig('Standard', undefined);
  assert.equal(std.scheme, 'Standard');
  assert.equal(std.fallback, false);
  assert.deepEqual(std.bindings, {
    grip: 'engage', trigger: 'gripper_analog', face_primary: 'none', face_secondary: 'none',
    thumbstick_x: 'wrist_roll_analog', thumbstick_left: 'none', thumbstick_right: 'none',
    thumbstick_up: 'none', thumbstick_down: 'none',
  });
  const alt = Bindings.resolveEffectiveConfig('Alternative', undefined);
  assert.equal(alt.scheme, 'Alternative');
  assert.equal(alt.fallback, false);
  assert.deepEqual(alt.bindings, {
    grip: 'engage', trigger: 'none', face_primary: 'gripper_close', face_secondary: 'gripper_open',
    thumbstick_x: 'wrist_roll_analog', thumbstick_left: 'none', thumbstick_right: 'none',
    thumbstick_up: 'none', thumbstick_down: 'none',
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
  const cases = {
    unknown_input: Object.assign(validCustomMap(), { jetpack: 'engage' }),
    unknown_action: Object.assign(validCustomMap(), { grip: 'fly' }),
    missing_key: (() => { const m = validCustomMap(); delete m.grip; return m; })(),
    extra_key: Object.assign(validCustomMap(), { extra: 'none' }),
    no_engage: Object.assign(validCustomMap(), { grip: 'none' }),
    two_engages: Object.assign(validCustomMap(), { trigger: 'engage' }),
    incompatible: Object.assign(validCustomMap(), { trigger: 'gripper_open' }),
    stick_engage_with_analog: Object.assign(validCustomMap(),
      { grip: 'none', thumbstick_left: 'engage', thumbstick_x: 'wrist_roll_analog' }),
    // Stick-reserve rule (new): a thumbstick engage reserves the whole
    // stick, so any other non-none stick input is invalid — even with
    // thumbstick_x already none.
    stick_engage_with_other_direction: Object.assign(validCustomMap(),
      { grip: 'none', thumbstick_left: 'engage', thumbstick_x: 'none', thumbstick_right: 'wrist_roll_right' }),
    stick_up_engage_with_down_action: Object.assign(validCustomMap(),
      { grip: 'none', thumbstick_up: 'engage', thumbstick_x: 'none', thumbstick_down: 'gripper_open' }),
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

  // ---- Compatibility rejects nonsense ----
  assert.equal(Bindings.isCompatible('face_primary', 'gripper_analog'), false,
    'gripper_analog on a face button is rejected');
  assert.equal(Bindings.isCompatible('grip', 'wrist_roll_analog'), false,
    'wrist_roll_analog on grip is rejected');
  assert.equal(Bindings.isCompatible('trigger', 'gripper_analog'), true);
  assert.equal(Bindings.isCompatible('thumbstick_x', 'wrist_roll_analog'), true);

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

  // ---- Alternative scheme: digital gripper on faces ----
  r = freshResolver();
  r.setConfig({ scheme: 'Alternative', bindings: undefined, gripper_trigger_mode: 'Press Trigger to Open' });
  out = r.sample(physical({ buttonA: true, trigger: 1.0 }));
  assert.equal(out.trigger, 0.0, 'face_primary closes (0.0 in Press Trigger to Open)');
  assert.equal(out.enabled, false, 'face press does not engage');
  out = r.sample(physical({ buttonB: true }));
  assert.equal(out.trigger, 1.0, 'face_secondary opens (1.0 in Press Trigger to Open)');
  out = r.sample(physical({ buttonA: true, buttonB: true }));
  assert.equal(out.trigger, 0.5, 'both faces pressed => 0.5 (no motion)');
  out = r.sample(physical({}));
  assert.equal(out.trigger, 0.5, 'release => 0.5');
  out = r.sample(physical({ trigger: 1.0, joystickX: 0.8 }));
  assert.equal(out.trigger, 0.5, 'raw trigger unused in Alternative even at 1.0');
  assert.equal(out.joystickX, 0.8, 'thumbstick roll pass-through unchanged in Alternative');
  // Direction flip follows gripper_trigger_mode; mode-only change is not a mapping change.
  r.sample(physical({ grip: false }));
  const modeOnly = r.setConfig({ scheme: 'Alternative', bindings: undefined, gripper_trigger_mode: 'Press Trigger to Close' });
  assert.equal(modeOnly.changed, false, 'gripper_trigger_mode alone is not a mapping change');
  assert.equal(modeOnly.forcedRelease, false);
  out = r.sample(physical({ buttonA: true }));
  assert.equal(out.trigger, 1.0, 'face_primary closes (1.0 in Press Trigger to Close)');
  out = r.sample(physical({ buttonB: true }));
  assert.equal(out.trigger, 0.0, 'face_secondary opens (0.0 in Press Trigger to Close)');

  // ---- Digital wrist roll left/right ----
  r = freshResolver();
  r.setConfig({
    scheme: 'Custom',
    bindings: Object.assign(validCustomMap(), { thumbstick_x: 'wrist_roll_analog' }),
  });
  out = r.sample(physical({ buttonA: false, buttonB: false, joystickX: 0.4 }));
  assert.equal(out.joystickX, 0.4, 'analog still works when no digital direction is active');
  // Digital wins over analog.
  out = r.sample(physical({ grip: true, buttonA: false, buttonB: false, joystickX: 0 }));
  assert.equal(out.enabled, true, 'grip still engages on the digital-roll map');
  const rollMap = {
    grip: 'none', trigger: 'none', face_primary: 'wrist_roll_left', face_secondary: 'wrist_roll_right',
    thumbstick_x: 'none', thumbstick_left: 'none', thumbstick_right: 'engage',
    thumbstick_up: 'none', thumbstick_down: 'none',
  };
  assert.equal(Bindings.validateBindings(rollMap).valid, true, 'directional roll/engage map is valid');
  r = freshResolver();
  r.setConfig({ scheme: 'Custom', bindings: rollMap });
  out = r.sample(physical({ buttonA: true }));
  assert.equal(out.joystickX, -1.0, 'digital wrist roll left => -1');
  out = r.sample(physical({ buttonB: true }));
  assert.equal(out.joystickX, 1.0, 'digital wrist roll right => +1');
  out = r.sample(physical({ buttonA: true, buttonB: true }));
  assert.equal(out.joystickX, 0, 'both digital directions active => 0');
  out = r.sample(physical({ joystickX: 0.9 }));
  assert.equal(out.joystickX, 0, 'release => 0 when thumbstick_x is none');
  // Directional thumbstick engage value: full-right deflection engages.
  out = r.sample(physical({ joystickX: 0.0, joystickY: 0 }));
  assert.equal(out.enabled, false);
  out = r.sample(physical({ joystickX: 0.9 }));
  assert.equal(out.enabled, true, 'thumbstick_right engages at high deflection');
  out = r.sample(physical({ joystickX: 0.1 }));
  assert.equal(out.enabled, false, 'thumbstick_right releases at low deflection');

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

  // ---- Stick-reserve rule: ANY directional engage reserves the stick ----
  // A lone directional engage (all other stick inputs none) stays valid;
  // any other non-none stick input (analog axis or another direction's
  // action) is rejected with the error reported on thumbstick_x.
  // Note: validCustomMap() carries wrist-roll actions on left/right, so a
  // lone engage needs the other three directions cleared explicitly.
  const stickAloneMaps = {
    left: Object.assign(validCustomMap(),
      { grip: 'none', thumbstick_left: 'engage', thumbstick_x: 'none', thumbstick_right: 'none' }),
    up: Object.assign(validCustomMap(),
      { grip: 'none', thumbstick_up: 'engage', thumbstick_x: 'none',
        thumbstick_left: 'none', thumbstick_right: 'none' }),
    down: Object.assign(validCustomMap(),
      { grip: 'none', thumbstick_down: 'engage', thumbstick_x: 'none',
        thumbstick_left: 'none', thumbstick_right: 'none' }),
  };
  for (const [name, map] of Object.entries(stickAloneMaps)) {
    assert.equal(Bindings.validateBindings(map).valid, true, `${name} engage alone is valid`);
  }
  for (const name of ['stick_engage_with_analog', 'stick_engage_with_other_direction',
    'stick_up_engage_with_down_action']) {
    const map = {
      stick_engage_with_analog: Object.assign(validCustomMap(),
        { grip: 'none', thumbstick_left: 'engage', thumbstick_x: 'wrist_roll_analog' }),
      stick_engage_with_other_direction: Object.assign(validCustomMap(),
        { grip: 'none', thumbstick_left: 'engage', thumbstick_x: 'none', thumbstick_right: 'wrist_roll_right' }),
      stick_up_engage_with_down_action: Object.assign(validCustomMap(),
        { grip: 'none', thumbstick_up: 'engage', thumbstick_x: 'none', thumbstick_down: 'gripper_open' }),
    }[name];
    const checked = Bindings.validateBindings(map);
    assert.equal(checked.valid, false, `${name} violates the stick-reserve rule`);
    assert.ok(checked.errors.some((entry) => entry.input === 'thumbstick_x'),
      `${name} reports the violation on thumbstick_x`);
    assert.ok(checked.errors.some((entry) => entry.message ===
      'thumbstick_x and other thumbstick directions must be none when a thumbstick direction is the engage input'),
    `${name} uses the stick-reserve error text`);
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
  assert.equal(out.trigger, 0.5, 'movement resumes the new mapping (Alternative ignores raw trigger)');
  // Custom analog -> Standard with the same raw value: no step either way.
  const analogCustom = {
    grip: 'engage', trigger: 'gripper_analog', face_primary: 'none', face_secondary: 'none',
    thumbstick_x: 'wrist_roll_analog', thumbstick_left: 'none', thumbstick_right: 'none',
    thumbstick_up: 'none', thumbstick_down: 'none',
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
  r = freshResolver();
  r.setConfig({ scheme: 'Alternative', bindings: undefined, gripper_trigger_mode: 'Press Trigger to Open' });
  out = r.sample(physical({ buttonA: true, trigger: 0 }));
  assert.equal(out.trigger, 0.0, 'A held: close command under Alternative');
  r.setConfig({ scheme: 'Standard', bindings: undefined });
  out = r.sample(physical({ buttonA: true, trigger: 0 }));
  assert.equal(out.trigger, 0.0, 'held digital button keeps the old command across the change');
  out = r.sample(physical({ buttonA: false, trigger: 0.6 }));
  assert.equal(out.trigger, 0.6, 'release resumes raw synthesis under the new mapping');
  // Draft-only changes (changed===false) never arm the hold.
  r = freshResolver();
  r.setConfig({ scheme: 'Alternative', bindings: undefined });
  r.sample(physical({}));
  const modeFlip = r.setConfig({ scheme: 'Alternative', bindings: undefined, gripper_trigger_mode: 'Press Trigger to Close' });
  assert.equal(modeFlip.changed, false, 'mode-only change is not a mapping change');
  out = r.sample(physical({ buttonA: true }));
  assert.equal(out.trigger, 1.0, 'draft-only change arms no hold: the new mode applies immediately');
  // The hold gates ONLY the gripper output: roll follows the new mapping
  // immediately, and engage still works after a release + fresh press.
  // Note: trigger stays analog here so the held value (0.5) and the
  // resumed synthesis (raw trigger) are distinguishable below.
  const noRollCustom = {
    grip: 'engage', trigger: 'gripper_analog', face_primary: 'none', face_secondary: 'none',
    thumbstick_x: 'none', thumbstick_left: 'none', thumbstick_right: 'none',
    thumbstick_up: 'none', thumbstick_down: 'none',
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

  // ---- Gripper continuity releases on thumbstick motion (stick-mapped gripper) ----
  // The gripper signature tracks the sanitized stick axes: after an effective
  // mapping change into a stick-mapped gripper map, moving the stick releases
  // the hold and the new mapping's synthesis applies (previously the pinned
  // pre-change value stuck with hands off the stick).
  const stickCloseMap = {
    grip: 'engage', trigger: 'none', face_primary: 'none', face_secondary: 'none',
    thumbstick_x: 'none', thumbstick_left: 'gripper_close', thumbstick_right: 'none',
    thumbstick_up: 'none', thumbstick_down: 'none',
  };
  assert.equal(Bindings.validateBindings(stickCloseMap).valid, true, 'stick-close map is valid');
  r = freshResolver();
  out = r.sample(physical({ trigger: 0.7 }));
  assert.equal(out.trigger, 0.7, 'Standard raw pass-through before the stick-map switch');
  r.setConfig({ scheme: 'Custom', bindings: stickCloseMap });
  out = r.sample(physical({ trigger: 0.7, joystickX: 0, joystickY: 0 }));
  assert.equal(out.trigger, 0.7, 'hold pins the pre-change value while no relevant input moves');
  out = r.sample(physical({ trigger: 0.7, joystickX: 'bogus', joystickY: 0 }));
  assert.equal(out.trigger, 0.7, 'malformed stick sanitizes to neutral 0: signature unchanged, hold persists');
  out = r.sample(physical({ trigger: 0.7, joystickX: 0, joystickY: 0 }));
  assert.equal(out.trigger, 0.7, 'hold still suppresses the step while the signature is unchanged');
  out = r.sample(physical({ trigger: 0.7, joystickX: 0, joystickY: -0.9 }));
  assert.equal(out.trigger, 0.5, 'stick Y motion releases the hold (centered X synthesizes neutral)');
  out = r.sample(physical({ trigger: 0.7, joystickX: -0.9, joystickY: -0.9 }));
  assert.equal(out.trigger, 0.0, 'stick-left motion releases the hold: close applies (mode Open)');
  out = r.sample(physical({ trigger: 0.7, joystickX: 0, joystickY: 0 }));
  assert.equal(out.trigger, 0.5, 'releasing the stick returns neutral');
  // Separately: a stick-mapped gripper_open map.
  const stickOpenMap = {
    grip: 'engage', trigger: 'none', face_primary: 'none', face_secondary: 'none',
    thumbstick_x: 'none', thumbstick_left: 'none', thumbstick_right: 'gripper_open',
    thumbstick_up: 'none', thumbstick_down: 'none',
  };
  assert.equal(Bindings.validateBindings(stickOpenMap).valid, true, 'stick-open map is valid');
  r = freshResolver();
  out = r.sample(physical({ trigger: 0.2 }));
  assert.equal(out.trigger, 0.2, 'Standard raw pass-through before the stick-open switch');
  r.setConfig({ scheme: 'Custom', bindings: stickOpenMap });
  out = r.sample(physical({ trigger: 0.2, joystickX: 0, joystickY: 0 }));
  assert.equal(out.trigger, 0.2, 'hold pins the pre-change value while the stick rests');
  out = r.sample(physical({ trigger: 0.2, joystickX: 0.9, joystickY: 0 }));
  assert.equal(out.trigger, 1.0, 'stick-right motion releases the hold: open applies (mode Open)');
  out = r.sample(physical({ trigger: 0.2, joystickX: 0, joystickY: 0 }));
  assert.equal(out.trigger, 0.5, 'releasing the stick returns neutral');
  // Clutch-pin exception unchanged: switching into trigger=engage still pins 0.5.
  r = freshResolver();
  out = r.sample(physical({ trigger: 0.7, joystickX: -0.9 }));
  assert.equal(out.trigger, 0.7, 'Standard raw pass-through before the clutch switch (stick deflected)');
  r.setConfig({ scheme: 'Custom', bindings: triggerEngageMap() });
  out = r.sample(physical({ trigger: 0.7, joystickX: -0.9 }));
  assert.equal(out.trigger, 0.5, 'clutch pin still wins even with a deflected stick');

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
    // Malformed axes must not fire directional engage inputs either.
    r = freshResolver();
    r.setConfig({ scheme: 'Custom', bindings: rollMap });
    for (const bad of [2, -3, 1.5, NaN, Infinity, '0.9', [1], undefined, null]) {
      r.sample(physical({ joystickX: 0, joystickY: 0 }));
      out = r.sample(physical({ joystickX: bad, joystickY: 0 }));
      assert.equal(out.enabled, false, `directional engage axis ${String(bad)} must not engage`);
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
  r = freshResolver();
  r.setConfig({ scheme: 'Alternative', bindings: undefined, gripper_trigger_mode: 'nonsense' });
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
