/* B7 resolver property fuzz: seeded randomized testing of the REAL
 * src/telerobot/web_ui/js/bindings.js (required directly; it supports
 * module.exports, same as tests/test_b7_bindings.js).
 *
 * Part 1 — sample() fuzz: at least 20,000 `sample()` calls over randomized
 * input objects (including malformed values: NaN, +-Infinity, undefined,
 * null, strings, arrays, objects, out-of-range numbers) against randomized
 * valid and invalid configs (all schemes, valid/invalid Custom maps, mode
 * flips) plus emulated UI suppression. Asserted for every call:
 *  - returned `enabled` is a boolean; `trigger` finite in [0,1];
 *    `joystickX` finite in [-1,1];
 *  - hysteresis cannot get stuck engaged: no `enabled` without a preceding
 *    engage value >= 0.6 or a prior engaged state; every falling edge
 *    requires a value <= 0.4; `requireFreshEngage` holds (no rising without
 *    a <= 0.4 read since the last arming setConfig/forceRelease);
 *  - rising edges are emitted at most once per press and always followed by
 *    a falling edge before another rising;
 *  - forced `setConfig` changes while engaged always produce exactly one
 *    falling (forcedRelease === true) and re-arm the fresh latch;
 *  - the gripper continuity gate never steps the output while the physical
 *    signature is unchanged (transitions into a trigger-engage map arm no
 *    hold, matching production setConfig, so live synthesis applies);
 *  - emulated UI suppression (forceRelease + sample while the engage input
 *    is the trigger) never produces NaN or an engaged state.
 * Malformed scope note: malformed controller data fails NEUTRAL — every
 * malformed value (NaN, +-Infinity, undefined, null, strings, arrays,
 * objects, and finite out-of-range numbers) must never cause an engage;
 * out-of-range finite values are malformed, not saturated. Garbage booleans
 * (e.g. grip='yes') count as not pressed (strict typeof === 'boolean').
 * The no-engage malformed assertion covers trigger/stick injections with an
 * otherwise neutral input, while every malformed value is covered by the
 * validity assertions.
 *
 * Part 2 — validate/resolve fuzz: 10,000 random maps (random key sets,
 * unknown ids, wrong types, case variants, non-objects) must always return
 * a deterministic result where invalid implies the ENTIRE Standard preset
 * (deep-equal to `standardBindings()`, exact 6-key map), never a partial map.
 *
 * Determinism: mulberry32 with printed seeds; every failure reports the
 * seed, call index, config, input, and output. No timers, no network.
 *
 * Run: node tests/test_b7_resolver_fuzz.js
 */
const assert = require('node:assert/strict');
const path = require('node:path');

const Bindings = require(path.join(__dirname, '..', 'src', 'telerobot', 'web_ui', 'js', 'bindings.js'));

const SAMPLE_CALLS = 20000;
const MAP_CALLS = 10000;
const SEED_SAMPLE = 0xB7F025;
const SEED_MAPS = 0xB7CA1D;

function mulberry32(seed) {
  let a = seed >>> 0;
  return function next() {
    a |= 0;
    a = (a + 0x6d2b79f5) | 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

// Mirror of the resolver engage-value computation, used as the independent
// oracle for the hysteresis/fresh-latch assertions. Only grip, trigger, and
// the face buttons can carry engage (compatibility table); the thumbstick
// axes never can, so there are no axis arms here. Strict fail-neutral
// semantics mirror the source exactly (booleans via === true, analogs via
// typeof number + finite + range with the 1e-6 epsilon band; malformed
// neutralizes to 0) so the fuzz tests the hysteresis machine under the same
// policy.
function engageValueOf(physical, engageInput) {
  const p = physical || {};
  const sanitizeTrigger = (v) => {
    if (typeof v !== 'number' || !Number.isFinite(v)) return null;
    if (v >= 0 && v <= 1) return v;
    if (v > -1e-6 && v < 0) return 0;
    if (v > 1 && v < 1 + 1e-6) return 1;
    return null;
  };
  switch (engageInput) {
    case 'grip': return p.grip === true ? 1 : 0;
    case 'trigger': {
      const st = sanitizeTrigger(p.trigger);
      return st === null ? 0 : st;
    }
    case 'face_primary': return p.buttonA === true ? 1 : 0;
    case 'face_secondary': return p.buttonB === true ? 1 : 0;
    default: return 0;
  }
}

// Mirror of the resolver gripper-continuity signature: sanitized trigger
// (malformed => 0.5) + strict booleans + sanitized stick axes (malformed =>
// neutral 0), compared with the 0.001 hold epsilons. Tracks bindings.js
// _gripperSignature/_sameGripperSignature exactly, including the R1 fix that
// stick motion releases the hold for stick-mapped gripper maps.
// gripAnalog mirrors the trigger exactly (same sanitizer band,
// malformed => 0.5): tracks bindings.js _gripperSignature, where squeeze
// motion releases the hold just like trigger motion does.
function gripperSigOf(physical) {
  const p = physical || {};
  const sanitizeTrigger = (v) => {
    if (typeof v !== 'number' || !Number.isFinite(v)) return null;
    if (v >= 0 && v <= 1) return v;
    if (v > -1e-6 && v < 0) return 0;
    if (v > 1 && v < 1 + 1e-6) return 1;
    return null;
  };
  const sanitizeAxis = (v) => {
    if (typeof v !== 'number' || !Number.isFinite(v)) return null;
    if (v >= -1 && v <= 1) return v;
    if (v > -1 - 1e-6 && v < -1) return -1;
    if (v > 1 && v < 1 + 1e-6) return 1;
    return null;
  };
  const st = sanitizeTrigger(p.trigger);
  const sg = sanitizeTrigger(p.gripAnalog);
  const sx = sanitizeAxis(p.joystickX);
  const sy = sanitizeAxis(p.joystickY);
  return {
    trigger: st === null ? 0.5 : st,
    gripAnalog: sg === null ? 0.5 : sg,
    buttonA: p.buttonA === true,
    buttonB: p.buttonB === true,
    grip: p.grip === true,
    joystickX: sx === null ? 0 : sx,
    joystickY: sy === null ? 0 : sy,
  };
}

function sameSig(a, b) {
  return Math.abs(a.trigger - b.trigger) <= 0.001
    && Math.abs(a.gripAnalog - b.gripAnalog) <= 0.001
    && a.buttonA === b.buttonA
    && a.buttonB === b.buttonB
    && a.grip === b.grip
    && Math.abs(a.joystickX - b.joystickX) <= 0.001
    && Math.abs(a.joystickY - b.joystickY) <= 0.001;
}

function engageInputOf(bindings) {
  for (const input of Bindings.INPUT_IDS) {
    if (bindings[input] === 'engage') return input;
  }
  return null;
}

const MALFORMED = [
  NaN, Infinity, -Infinity, undefined, null,
  'bogus', '', '0.9', [0.5], [1], { v: 1 }, {},
  2.5, -2.5, 1.0001, -0.0001, 1e308, -1e308,
];
// Strict fail-neutral policy: NO malformed value may engage. Every entry of
// MALFORMED (including finite out-of-range numbers, numeric strings, and
// single-element numeric arrays) neutralizes, so there is no "risky"
// exception: the no-engage rule below applies to all of them.
function isRiskyMalformed(v) {
  void v;
  return false;
}

function randomPhysical(rng) {
  const maybeMalformed = (base) => (rng() < 0.06 ? MALFORMED[Math.floor(rng() * MALFORMED.length)] : base);
  const num = (lo, hi) => lo + rng() * (hi - lo);
  return {
    grip: rng() < 0.06 ? MALFORMED[Math.floor(rng() * MALFORMED.length)] : rng() < 0.4,
    // gripAnalog mirrors the trigger distribution exactly (Quest squeeze is
    // analog 0.0-1.0 with the same sanitizer band/malformed handling).
    gripAnalog: maybeMalformed(num(-0.2, 1.2)),
    trigger: maybeMalformed(num(-0.2, 1.2)),
    buttonA: rng() < 0.06 ? MALFORMED[Math.floor(rng() * MALFORMED.length)] : rng() < 0.3,
    buttonB: rng() < 0.06 ? MALFORMED[Math.floor(rng() * MALFORMED.length)] : rng() < 0.3,
    joystickX: maybeMalformed(num(-1.3, 1.3)),
    joystickY: maybeMalformed(num(-1.3, 1.3)),
  };
}

function randomValidBindings(rng) {
  const compat = Bindings.COMPATIBILITY;
  // Engage holders are derived from the compatibility table itself (grip /
  // trigger / faces only): axis engage can never be valid, so it is never
  // generated here.
  const engageCapable = Bindings.INPUT_IDS.filter(
    (input) => compat[input].indexOf('engage') !== -1,
  );
  const nonEngage = (input) => {
    const opts = compat[input].filter((a) => a !== 'engage');
    return opts[Math.floor(rng() * opts.length)];
  };
  const out = {};
  for (const input of Bindings.INPUT_IDS) out[input] = nonEngage(input);
  out[engageCapable[Math.floor(rng() * engageCapable.length)]] = 'engage';
  // Duplicate analog holders are LEGAL (arbitrated at runtime): no repair.
  return out;
}

function randomConfig(rng) {
  const roll = rng();
  const mode = rng() < 0.5 ? Bindings.GRIPPER_TRIGGER_MODE_OPEN : Bindings.GRIPPER_TRIGGER_MODE_CLOSE;
  if (roll < 0.25) return { scheme: 'Standard', gripper_trigger_mode: mode };
  if (roll < 0.45) return { scheme: 'Alternative', gripper_trigger_mode: mode };
  const bindings = randomValidBindings(rng);
  // Corrupt into an invalid map ~40% of the time.
  if (rng() < 0.4) {
    const how = Math.floor(rng() * 7);
    if (how === 0) {
      // Second engage.
      const other = Bindings.INPUT_IDS[Math.floor(rng() * Bindings.INPUT_IDS.length)];
      bindings[other] = 'engage';
    } else if (how === 1) {
      // Remove the engage.
      for (const k of Bindings.INPUT_IDS) {
        if (bindings[k] === 'engage') bindings[k] = 'none';
      }
    } else if (how === 2) {
      bindings[Bindings.INPUT_IDS[Math.floor(rng() * Bindings.INPUT_IDS.length)]] = 'fly';
    } else if (how === 3) {
      delete bindings[Bindings.INPUT_IDS[Math.floor(rng() * Bindings.INPUT_IDS.length)]];
    } else if (how === 4) {
      // Duplicate analog holders are LEGAL (arbitrated): keep as a valid
      // stress shape instead of an invalid corruption.
      bindings.trigger = 'gripper_analog';
      bindings.thumbstick_y = 'gripper_analog';
      if (engageInputOf(bindings) === null) bindings.face_primary = 'engage';
    } else if (how === 5) {
      // Grip + trigger duplicate: legal arbitration shape.
      bindings.grip = 'gripper_analog';
      bindings.trigger = 'gripper_analog';
      // Keep exactly-one-engage: re-pin engage on a face when overwritten.
      if (engageInputOf(bindings) === null) bindings.face_primary = 'engage';
    } else {
      // Grip + axis duplicate: legal arbitration shape.
      bindings.grip = 'gripper_analog';
      bindings.thumbstick_x = 'gripper_analog';
      if (engageInputOf(bindings) === null) bindings.face_primary = 'engage';
    }
  }
  return { scheme: 'Custom', bindings, gripper_trigger_mode: mode };
}

function checkValid(out, where) {
  assert.equal(typeof out.enabled, 'boolean', `${where}: enabled is a boolean`);
  assert.equal(typeof out.trigger, 'number', `${where}: trigger is a number`);
  assert.ok(Number.isFinite(out.trigger) && out.trigger >= 0 && out.trigger <= 1,
    `${where}: trigger finite in [0,1], got ${String(out.trigger)}`);
  assert.equal(typeof out.joystickX, 'number', `${where}: joystickX is a number`);
  assert.ok(Number.isFinite(out.joystickX) && out.joystickX >= -1 && out.joystickX <= 1,
    `${where}: joystickX finite in [-1,1], got ${String(out.joystickX)}`);
  assert.equal(typeof out.engageRising, 'boolean', `${where}: engageRising is a boolean`);
  assert.equal(typeof out.engageFalling, 'boolean', `${where}: engageFalling is a boolean`);
}

function fuzzSamples() {
  const rng = mulberry32(SEED_SAMPLE);
  const resolvers = 40;
  const callsPer = Math.ceil(SAMPLE_CALLS / resolvers);
  let calls = 0;
  let malformed = 0;
  let rises = 0;
  let falls = 0;
  let forcedReleases = 0;
  let uiSuppressions = 0;

  for (let r = 0; r < resolvers; r += 1) {
    const resolver = Bindings.createResolver();
    let cfg = randomConfig(rng);
    resolver.setConfig(cfg);
    let eff = resolver.getEffectiveConfig();
    let prevEnabled = false;
    let lastEdge = null; // 'rising' | 'falling' | null
    let seenLowSinceArm = false; // fresh resolvers start with the latch set
    let lastOut = null;
    let lastSig = null;
    // Continuity snapshot armed by the last effective mapping change.
    let hold = null; // {value, sig} | {pin: true} | null
    let uiActive = false;
    // Continuous random walk state for coherent press/release cycles.
    let walk = { grip: false, gripAnalog: 0, trigger: 0, buttonA: false, buttonB: false, joystickX: 0, joystickY: 0 };

    for (let i = 0; i < callsPer; i += 1) {
      const where = `sample fuzz r=${r} i=${i} seed=${SEED_SAMPLE}`;
      // Evolve the walk (mostly coherent, sometimes jumping). The squeeze
      // walks its own analog lane, independent of the boolean grip clutch.
      if (rng() < 0.08) walk.trigger = rng() * 1.2 - 0.1;
      else walk.trigger += (rng() - 0.5) * 0.1;
      if (rng() < 0.08) walk.gripAnalog = rng() * 1.2 - 0.1;
      else walk.gripAnalog += (rng() - 0.5) * 0.1;
      if (rng() < 0.08) walk.joystickX = rng() * 2.6 - 1.3;
      else walk.joystickX += (rng() - 0.5) * 0.15;
      if (rng() < 0.08) walk.joystickY = rng() * 2.6 - 1.3;
      else walk.joystickY += (rng() - 0.5) * 0.15;
      if (rng() < 0.05) walk.grip = !walk.grip;
      if (rng() < 0.05) walk.buttonA = !walk.buttonA;
      if (rng() < 0.05) walk.buttonB = !walk.buttonB;
      let physical = {
        grip: walk.grip, gripAnalog: walk.gripAnalog, trigger: walk.trigger,
        buttonA: walk.buttonA, buttonB: walk.buttonB,
        joystickX: walk.joystickX, joystickY: walk.joystickY,
      };
      // Low-rate malformed injection (replaces, not walks).
      if (rng() < 0.05) {
        const field = ['trigger', 'gripAnalog', 'joystickX', 'joystickY', 'grip', 'buttonA', 'buttonB'][
          Math.floor(rng() * 7)];
        const value = MALFORMED[Math.floor(rng() * MALFORMED.length)];
        physical[field] = value;
        injected = { field, value };
        malformed += 1;
      }
      // Random config changes (~every 25 samples) and mode flips.
      if (rng() < 0.04) {
        cfg = randomConfig(rng);
        const wasEngaged = prevEnabled;
        const result = resolver.setConfig(cfg);
        assert.equal(typeof result.changed, 'boolean', `${where}: setConfig.changed is a boolean`);
        assert.equal(typeof result.forcedRelease, 'boolean', `${where}: setConfig.forcedRelease is a boolean`);
        eff = resolver.getEffectiveConfig();
        if (result.changed) {
          // Continuity snapshot from the last sample (the hold arms with the
          // pre-change output + signature inside setConfig). Production arms
          // NO hold on transitions into a trigger-engage map, so the fuzz
          // tracks none either and live synthesis applies immediately.
          if (lastOut !== null && lastSig !== null) {
            if (eff.bindings.trigger === 'engage') hold = null;
            else hold = { value: lastOut.trigger, sig: { ...lastSig } };
          } else {
            hold = null;
          }
          latchArmed = true;
          seenLowSinceArm = false;
          if (wasEngaged) {
            assert.equal(result.forcedRelease, true,
              `${where}: setConfig while engaged must report exactly one forced release`);
            forcedReleases += 1;
            // The forced release IS the falling edge (the component runs its
            // falling-edge handler for it): account it in the edge order.
            lastEdge = 'falling';
            falls += 1;
            prevEnabled = false;
          }
        }
      }
      // Random UI suppression emulation for trigger-engage maps.
      if (rng() < 0.03) uiActive = !uiActive;
      const engageInput = engageInputOf(eff.bindings);
      const value = engageInput ? engageValueOf(physical, engageInput) : 0;
      if (value <= 0.4) seenLowSinceArm = true;

      let out;
      if (uiActive && engageInput === 'trigger') {
        // Component gate composition: force-release, then sample. Must never
        // produce NaN or an engaged state. A true return is the falling edge.
        if (resolver.forceRelease('ui-button-interaction')) {
          lastEdge = 'falling';
          falls += 1;
          prevEnabled = false;
        }
        seenLowSinceArm = value <= 0.4;
        out = resolver.sample(physical);
        uiSuppressions += 1;
        checkValid(out, `${where} (ui-suppressed)`);
        assert.equal(out.enabled, false, `${where}: UI-suppressed clutch must not be engaged`);
        // Suppression gates engage only: the gripper output follows live
        // synthesis from non-clutch inputs (no trigger-engage pin; the
        // trigger itself contributes nothing while it holds engage). When
        // no analog source holds gripper_analog the output stays
        // digital-exact; when an axis or the grip squeeze does, its
        // continuous unit legitimately applies (same principle as face
        // digitals under a trigger clutch).
        {
          const axisAnalog = eff.bindings.thumbstick_x === 'gripper_analog'
            || eff.bindings.thumbstick_y === 'gripper_analog'
            || eff.bindings.grip === 'gripper_analog';
          if (axisAnalog) {
            assert.ok(out.trigger >= 0 && out.trigger <= 1,
              `${where}: UI-suppressed analog trigger in [0,1], got ${out.trigger}`);
          } else {
            assert.ok(out.trigger === 0 || out.trigger === 0.5 || out.trigger === 1,
              `${where}: UI-suppressed clutch trigger must be digital-exact, got ${out.trigger}`);
          }
        }
        assert.equal(out.engageRising, false, `${where}: UI-suppressed clutch must not rise`);
      } else {
        out = resolver.sample(physical);
      }
      calls += 1;
      checkValid(out, where);

      // Hysteresis: no engaged without >= 0.6 or prior engaged.
      if (out.enabled && !prevEnabled) {
        assert.ok(value >= 0.6,
          `${where}: engaged without a preceding value >= 0.6 (value=${value})`);
        assert.ok(seenLowSinceArm,
          `${where}: engaged without a <= 0.4 read since the last arming`);
      }
      // Every falling requires value <= 0.4.
      if (out.engageFalling) {
        assert.ok(value <= 0.4,
          `${where}: falling edge without value <= 0.4 (value=${value})`);
      }
      // Rising at most once per press, falling before the next rising.
      if (out.engageRising) {
        rises += 1;
        assert.notEqual(lastEdge, 'rising',
          `${where}: two rising edges without an intervening falling edge`);
        lastEdge = 'rising';
      }
      if (out.engageFalling) {
        falls += 1;
        lastEdge = 'falling';
      }
      // Continuity gate: no step while the signature is unchanged.
      // Transitions into a trigger-engage map arm no hold (production
      // setConfig skips it), so live synthesis applies immediately.
      const sig = gripperSigOf(physical);
      if (hold !== null) {
        if (sameSig(sig, hold.sig)) {
          assert.equal(out.trigger, hold.value,
            `${where}: continuity hold stepped ${hold.value} -> ${out.trigger} with unchanged signature`);
        } else {
          hold = null;
        }
      }

      // Malformed no-engage: under the strict fail-neutral policy every
      // malformed value (including finite out-of-range numbers) with an
      // otherwise neutral input and a disengaged start must not engage.
      // (Boolean fields use the source's strict === true check, mirrored
      // in the oracle above.)
      if (injected && (injected.field === 'trigger' || injected.field === 'gripAnalog'
        || injected.field === 'joystickX' || injected.field === 'joystickY')) {
        // The squeeze can never engage (engage reads only the grip
        // boolean), so a malformed gripAnalog with an otherwise neutral
        // input must not engage either.
        const restNeutral = physical.grip === false && physical.buttonA === false
          && physical.buttonB === false
          && (injected.field === 'trigger' || physical.trigger === 0)
          && (injected.field === 'gripAnalog' || physical.gripAnalog === 0)
          && (injected.field === 'joystickX' || physical.joystickX === 0)
          && (injected.field === 'joystickY' || physical.joystickY === 0);
        if (restNeutral && !prevEnabled && !(uiActive && engageInput === 'trigger')
          && !isRiskyMalformed(injected.value)) {
          assert.equal(out.enabled, false,
            `${where}: malformed ${String(injected.value)} in ${injected.field} caused an engage`);
        }
      }

      prevEnabled = out.enabled;
      lastOut = out;
      lastSig = sig;
    }
  }
  console.log(`fuzz sample: calls=${calls} (target>=${SAMPLE_CALLS}) malformed=${malformed} ` +
    `rises=${rises} falls=${falls} forcedReleases=${forcedReleases} uiSuppressions=${uiSuppressions} ` +
    `seed=${SEED_SAMPLE}`);
  assert.ok(calls >= SAMPLE_CALLS, `at least ${SAMPLE_CALLS} sample() calls`);
  assert.ok(rises > 500, `enough rising edges observed (${rises})`);
  assert.ok(falls > 500, `enough falling edges observed (${falls})`);
  assert.ok(forcedReleases > 50, `enough forced releases observed (${forcedReleases})`);
}

function randomMap(rng) {
  const roll = rng();
  if (roll < 0.05) return null;
  if (roll < 0.08) return [];
  if (roll < 0.10) return 'bindings';
  if (roll < 0.12) return 42;
  if (roll < 0.14) return {};
  const map = {};
  // Random key set: random subset of canonical ids + junk.
  for (const id of Bindings.INPUT_IDS) {
    if (rng() < 0.85) {
      const vRoll = rng();
      if (vRoll < 0.7) {
        const compat = Bindings.COMPATIBILITY[id];
        map[id] = compat[Math.floor(rng() * compat.length)];
      } else if (vRoll < 0.8) {
        map[id] = ['fly', '', null, undefined, 42, {}, [], 'ENGAGE', 'Engage'][Math.floor(rng() * 9)];
      } else if (vRoll < 0.9) {
        map[id] = Bindings.ACTION_IDS[Math.floor(rng() * Bindings.ACTION_IDS.length)];
      } else {
        map[id] = 'engage';
      }
    }
  }
  if (rng() < 0.2) map[`extra_${Math.floor(rng() * 100)}`] = 'none';
  if (rng() < 0.1) map.Grip = 'engage'; // case variant: unknown input
  if (rng() < 0.1) map.TRIGGER = 'none'; // case variant: unknown input
  if (rng() < 0.05) map[''] = 'none';
  return map;
}

function fuzzMaps() {
  const rng = mulberry32(SEED_MAPS);
  const standard = Bindings.standardBindings();
  assert.deepEqual(Object.keys(standard).sort(), [...Bindings.INPUT_IDS].sort(),
    'standard preset covers exactly the 6 canonical inputs');
  let invalid = 0;
  let valid = 0;
  for (let i = 0; i < MAP_CALLS; i += 1) {
    const where = `map fuzz i=${i} seed=${SEED_MAPS}`;
    // Half the maps start from a known-valid composition so the valid
    // branch is well covered; the rest are destructive random maps.
    const map = rng() < 0.5 ? randomValidBindings(rng) : randomMap(rng);
    const scheme = ['Standard', 'Alternative', 'Custom', 'Bogus', undefined, null, 42][
      Math.floor(rng() * 7)];
    const first = Bindings.validateBindings(map);
    assert.equal(typeof first.valid, 'boolean', `${where}: valid is a boolean`);
    assert.ok(Array.isArray(first.errors), `${where}: errors is an array`);
    assert.equal(first.valid, first.errors.length === 0, `${where}: valid iff no errors`);
    // Deterministic: same input, same output.
    const second = Bindings.validateBindings(map);
    assert.deepEqual(second, first, `${where}: validateBindings is deterministic`);
    const r1 = Bindings.resolveEffectiveConfig(scheme, map);
    const r2 = Bindings.resolveEffectiveConfig(scheme, map);
    assert.deepEqual(r2, r1, `${where}: resolveEffectiveConfig is deterministic`);
    assert.ok(['Standard', 'Alternative', 'Custom'].includes(r1.scheme), `${where}: scheme is canonical`);
    assert.equal(typeof r1.fallback, 'boolean', `${where}: fallback is a boolean`);
    assert.ok(Array.isArray(r1.errors), `${where}: resolve errors is an array`);
    if (scheme === 'Custom' && first.valid) {
      valid += 1;
      assert.equal(r1.scheme, 'Custom', `${where}: valid custom resolves Custom`);
      assert.equal(r1.fallback, false, `${where}: valid custom is not a fallback`);
      assert.deepEqual(r1.bindings, map, `${where}: valid custom bindings pass through intact`);
    } else if (scheme === 'Standard' || scheme === 'Alternative') {
      assert.equal(r1.fallback, false, `${where}: preset scheme is not a fallback`);
      assert.deepEqual(r1.bindings,
        scheme === 'Standard' ? Bindings.standardBindings() : Bindings.alternativeBindings(),
        `${where}: preset scheme resolves its preset`);
    } else {
      invalid += 1;
      assert.equal(r1.scheme, 'Standard', `${where}: invalid resolves Standard scheme`);
      assert.equal(r1.fallback, true, `${where}: invalid is a fallback`);
      assert.deepEqual(r1.bindings, standard,
        `${where}: invalid yields the ENTIRE Standard preset, never a partial map`);
      assert.deepEqual(Object.keys(r1.bindings).sort(), [...Bindings.INPUT_IDS].sort(),
        `${where}: fallback covers exactly the 6 canonical inputs`);
    }
  }
  console.log(`fuzz maps: calls=${MAP_CALLS} valid=${valid} invalid=${invalid} seed=${SEED_MAPS}`);
  assert.ok(invalid > 3000, `enough invalid maps observed (${invalid})`);
  assert.ok(valid > 500, `enough valid maps observed (${valid})`);
}

function main() {
  // resolveEffectiveConfig warns once per invalid signature; count instead
  // of printing during the fuzz.
  const realWarn = console.warn;
  let warns = 0;
  console.warn = () => { warns += 1; };
  try {
    fuzzSamples();
    fuzzMaps();
  } finally {
    console.warn = realWarn;
  }
  Bindings._clearFallbackLogForTests();
  console.log(`B7 resolver fuzz passed (warns=${warns})`);
}

try {
  main();
} catch (error) {
  console.error(error);
  console.error('B7 resolver fuzz: FAILED');
  process.exit(1);
}
