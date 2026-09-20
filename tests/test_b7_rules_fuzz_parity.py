"""B7 randomized (seeded) rule-parity fuzz: browser JS vs both Python mirrors.

Seeded PRNGs (``FUZZ_SEED``) generate ``N_MAP_CASES`` (3000) binding maps
covering every rule class plus ``N_RESOLVER_CASES`` (2000) resolver input
sequences, and compare the three implementations:

* ``src/telerobot/web_ui/js/bindings.js`` (via a node batch harness, skipped
  cleanly when node is unavailable -- the same convention as the existing
  dashboard harnesses),
* ``launcher/control_bindings.py`` (canonical),
* ``src/telerobot/control_bindings.py`` (mirror).

Per map the comparison covers: validity, the full error list (normalized to
a sorted list of ``[input, message]`` pairs so ordering differences do not
matter), ``normalize_control_bindings`` output (Python pair only -- the JS
module exposes no normalizer, so there is nothing to compare against), the
``effective_control_config`` tuple (effective scheme + effective bindings +
fallback flag + resolution errors), and the canonical serialization
(``json.dumps(..., sort_keys=True)``) of the effective bindings.

The resolver sequences have no Python counterpart, so the node harness
asserts the documented language-agnostic invariants directly: ``enabled``
is boolean, ``trigger`` is finite in [0, 1], ``joystickX`` is finite in
[-1, 1], and invalid Custom maps / unknown schemes always resolve to the
entire Standard preset with the fallback flag set. Python only asserts the
harness reported zero violations.

Deliberate, documented comparison boundaries (NOT divergences):

* Mapping keys are always strings. JSON transport cannot preserve non-string
  object keys, so key-stringification artifacts are out of scope; unknown /
  missing / extra *string* keys are fully covered.
* ``unknown action: <payload>`` messages for *non-string* raw values are
  compared as ``[input, "unknown action: <non-string>"]``. Rendering an
  arbitrary value to text is language-idiom territory -- JS ``String()``
  gives ``null`` / ``true`` / ``""`` / ``[object Object]`` where Python
  ``str()`` gives ``None`` / ``True`` / ``[]`` / ``{}`` -- while the rule
   outcome (invalid + offending input) agrees exactly. Every other message
   class (missing/unknown input, incompatibility, engage count,
   plain-object) is compared literally, and string-valued payloads
   (the whole realistic input space) are compared literally too.
* "Duplicate engage bindings" means two or more *inputs* mapping to the
  ``engage`` action (duplicate object keys cannot exist in either language).
"""

import json
import random
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "src"))

import launcher.control_bindings as canonical
import telerobot.control_bindings as mirror

BINDINGS_JS = PROJECT_ROOT / "src" / "telerobot" / "web_ui" / "js" / "bindings.js"

FUZZ_SEED = 4707
MAP_SEED = FUZZ_SEED
SEQ_SEED = FUZZ_SEED + 1
N_MAP_CASES = 3000
N_RESOLVER_CASES = 2000

RUNNER_CJS = r"""
const fs = require('node:fs');
const [bindingsPath, payloadPath, outPath] = process.argv.slice(2);
// Fallback warnings are once-per-signature by design; silence them here so
// the harness output stays a single success line.
console.warn = () => {};
const Bindings = require(bindingsPath);
const payload = JSON.parse(fs.readFileSync(payloadPath, 'utf8'));
const IDS = Bindings.INPUT_IDS;
const KNOWN_SCHEMES = ['Standard', 'Alternative', 'Custom'];
const std = Bindings.standardBindings();
function sameBindings(a, b) {
  for (const id of IDS) {
    if (a[id] !== b[id]) return false;
  }
  return true;
}
const mapResults = payload.maps.map(({ scheme, bindings }) => {
  const validated = Bindings.validateBindings(bindings);
  const resolved = Bindings.resolveEffectiveConfig(scheme, bindings);
  return {
    valid: validated.valid,
    errors: validated.errors,
    scheme: resolved.scheme,
    fallback: resolved.fallback,
    bindings: resolved.bindings,
    resolveErrors: resolved.errors,
  };
});
const seqResults = payload.seqs.map(({ scheme, bindings, samples }) => {
  const violations = [];
  const resolver = Bindings.createResolver();
  resolver.setConfig({ scheme: scheme, bindings: bindings });
  const validated = Bindings.validateBindings(bindings);
  const eff = resolver.getEffectiveConfig();
  const fallback = resolver.isFallbackActive();
  if (scheme === 'Custom' && !validated.valid) {
    if (eff.scheme !== 'Standard' || fallback !== true || !sameBindings(eff.bindings, std)) {
      violations.push(
        'invalid Custom map did not resolve to entire Standard preset: '
        + JSON.stringify({ scheme: eff.scheme, fallback: fallback, bindings: eff.bindings }),
      );
    }
  }
  if (KNOWN_SCHEMES.indexOf(scheme) === -1) {
    if (eff.scheme !== 'Standard' || fallback !== true || !sameBindings(eff.bindings, std)) {
      violations.push(
        'unknown scheme did not resolve to entire Standard preset: '
        + JSON.stringify({ scheme: eff.scheme, fallback: fallback, bindings: eff.bindings }),
      );
    }
  }
  samples.forEach((sample, si) => {
    const out = resolver.sample(sample);
    if (typeof out.enabled !== 'boolean') {
      violations.push('sample ' + si + ': enabled not boolean: ' + JSON.stringify(out.enabled));
    }
    if (typeof out.trigger !== 'number' || !Number.isFinite(out.trigger)
        || out.trigger < 0 || out.trigger > 1) {
      violations.push('sample ' + si + ': trigger not finite in [0,1]: ' + JSON.stringify(out.trigger));
    }
    if (typeof out.joystickX !== 'number' || !Number.isFinite(out.joystickX)
        || out.joystickX < -1 || out.joystickX > 1) {
      violations.push('sample ' + si + ': joystickX not finite in [-1,1]: ' + JSON.stringify(out.joystickX));
    }
  });
  return { count: violations.length, violations: violations.slice(0, 5) };
});
fs.writeFileSync(outPath, JSON.stringify({ mapResults: mapResults, seqResults: seqResults }));
console.log('B7-FUZZ PASS maps=' + mapResults.length + ' seqs=' + seqResults.length);
"""

_MISSING = object()

_UNKNOWN_INPUTS = [
    "jetpack", "extra", "", "grip ", "GRIP", "Trigger",
    "thumbstick_X", "thumbstick_left", "thumbstick_right", "thumbstick_up",
    "thumbstick_down", "custom1", "engage", "null",
]

_UNKNOWN_ACTIONS = [
    "fly", "Engage", "ENGAGE", "None", "NONE", "none ",
    " engage", "", "gripperAnalog", "wrist-roll", "engage!", "Grip",
]

# JSON-safe non-string values (survive the node-harness round-trip
# unchanged). Small ints / simple floats stringify identically in JS and
# Python; None/bool/containers exercise the documented <non-string>
# payload carve-out.
_NONSTRING_VALUES = [
    None, True, False, 0, 1, -3, 42, 0.5, 1.5, -0.5, [], [1], {}, {"a": 1},
]

_NON_MAPPINGS = [
    None, True, False, 42, 0.5, "engage", ["engage"], [["grip", "engage"]],
    {}, {"jetpack": "engage"}, {"grip": 5}, {"grip": "engage"},
]

_SCHEME_POOL = [
    "Standard", "Alternative", "Custom", "Bogus", "", "standard", "STANDARD",
    " Custom", "Custom ", "custom", "ALTERNATIVE", None, 42, True, False, 0,
    ["Custom"], {"scheme": "Custom"},
]

# Inputs that can carry engage under the current compatibility table
# (grip/trigger/faces only: the thumbstick axes never can).
_ENGAGE_CAPABLE = ("grip", "trigger", "face_primary", "face_secondary")
# The thumbstick is exactly two analog axes (no engage, no digitals).
_STICK_AXES = ("thumbstick_y", "thumbstick_x")

_BOOL_POOL = [True, False, True, False, 1, 0, "true", "false", None, [], "yes"]
_TRIGGER_POOL = [
    0.0, 0.25, 0.5, 0.6, 0.75, 1.0, -0.5, 1.5,
    -0.0000005, 1.0000005, None, "0.5", 0, 1, [], {},
]
_AXIS_POOL = [
    0.0, 0.5, -0.5, 1.0, -1.0, 1.5, -1.5,
    None, "0", 0.499, -0.499, [], {},
]


def _standard():
    return canonical.standard_control_bindings()


def _alternative():
    return canonical.alternative_control_bindings()


def _trigger_engage():
    return {
        "grip": "none",
        "trigger": "engage",
        "face_primary": "none",
        "face_secondary": "none",
        "thumbstick_y": "none",
        "thumbstick_x": "none",
    }


def _repaired_valid(rng):
    """Build a random but guaranteed-valid map (compatible actions, exactly
    one engage on an engage-capable input). Duplicate analog holders are
    legal (arbitrated at runtime), so no analog repair is applied."""
    compat = canonical.CONTROL_BINDING_COMPATIBILITY
    holder = rng.choice(list(_ENGAGE_CAPABLE))
    bindings = {}
    for inp in canonical.CONTROL_INPUT_IDS:
        if inp == holder:
            bindings[inp] = "engage"
        else:
            choices = [a for a in compat[inp] if a != "engage"]
            bindings[inp] = rng.choice(choices)
    return bindings


def _clear_engage(bindings):
    return {
        k: ("none" if v == "engage" else v) for k, v in bindings.items()
    }


def _pick_scheme(rng):
    roll = rng.random()
    if roll < 0.70:
        return "Custom"
    if roll < 0.80:
        return "Standard"
    if roll < 0.90:
        return "Alternative"
    return rng.choice(_SCHEME_POOL)


def _sc_valid(rng):
    return _pick_scheme(rng), _repaired_valid(rng)


def _sc_unknown_input(rng):
    bindings = _repaired_valid(rng)
    for key in rng.sample(_UNKNOWN_INPUTS, rng.randint(1, 2)):
        bindings[key] = rng.choice(
            list(canonical.CONTROL_ACTION_IDS) + ["fly", None, 5]
        )
    return _pick_scheme(rng), bindings


def _sc_unknown_action(rng):
    bindings = _repaired_valid(rng)
    for inp in rng.sample(list(canonical.CONTROL_INPUT_IDS), rng.randint(1, 2)):
        bindings[inp] = rng.choice(_UNKNOWN_ACTIONS)
    return _pick_scheme(rng), bindings


def _sc_nonstring_value(rng):
    bindings = _repaired_valid(rng)
    for inp in rng.sample(list(canonical.CONTROL_INPUT_IDS), rng.randint(1, 3)):
        bindings[inp] = rng.choice(_NONSTRING_VALUES)
    return _pick_scheme(rng), bindings


def _sc_missing_keys(rng):
    bindings = _repaired_valid(rng)
    for inp in rng.sample(list(canonical.CONTROL_INPUT_IDS), rng.randint(1, 3)):
        del bindings[inp]
    return _pick_scheme(rng), bindings


def _sc_extra_keys(rng):
    bindings = _repaired_valid(rng)
    for key in rng.sample(_UNKNOWN_INPUTS, rng.randint(1, 2)):
        bindings[key] = rng.choice(["none", "engage", "gripper_open"])
    return _pick_scheme(rng), bindings


def _sc_zero_engage(rng):
    return _pick_scheme(rng), _clear_engage(_repaired_valid(rng))


def _sc_multi_engage(rng):
    bindings = _clear_engage(_repaired_valid(rng))
    holders = rng.sample(list(_ENGAGE_CAPABLE), rng.randint(2, 3))
    for inp in holders:
        bindings[inp] = "engage"
    return _pick_scheme(rng), bindings


def _sc_compat_violation(rng):
    bindings = _repaired_valid(rng)
    inp = rng.choice(list(canonical.CONTROL_INPUT_IDS))
    allowed = set(canonical.CONTROL_BINDING_COMPATIBILITY[inp])
    bad = [a for a in canonical.CONTROL_ACTION_IDS if a not in allowed]
    bindings[inp] = rng.choice(bad)
    return _pick_scheme(rng), bindings


def _sc_analog_violation(rng):
    # Axis engage is unreachable via the compatibility table (incompatibility
    # error on the axis). Duplicate analog holders are LEGAL (arbitrated at
    # runtime), so this scenario now yields a mix: axis-engage stays invalid,
    # while duplicate-holder maps are valid and exercise parity on them.
    # Grip joins the gripper_analog pool, so grip conflicts are covered too.
    bindings = _clear_engage(_repaired_valid(rng))
    roll = rng.random()
    if roll < 0.3:
        bindings[rng.choice(list(_STICK_AXES))] = "engage"
    elif roll < 0.55:
        bindings["thumbstick_y"] = "wrist_roll_analog"
        bindings["thumbstick_x"] = "wrist_roll_analog"
    elif roll < 0.8:
        bindings["trigger"] = "gripper_analog"
        bindings[rng.choice(list(_STICK_AXES))] = "gripper_analog"
    elif roll < 0.9:
        bindings["grip"] = "gripper_analog"
        bindings["trigger"] = "gripper_analog"
    else:
        bindings["grip"] = "gripper_analog"
        bindings[rng.choice(list(_STICK_AXES))] = "gripper_analog"
    return _pick_scheme(rng), bindings


def _sc_non_mapping(rng):
    return _pick_scheme(rng), rng.choice(_NON_MAPPINGS)


def _sc_scheme_variety(rng):
    bindings = rng.choice(
        [
            _standard(),
            _alternative(),
            _repaired_valid(rng),
            _trigger_engage(),
            None,
            {"nonsense": True},
            _repaired_valid(rng),
        ]
    )
    return rng.choice(_SCHEME_POOL), bindings


def _sc_random_free(rng):
    pool_keys = list(canonical.CONTROL_INPUT_IDS) + _UNKNOWN_INPUTS
    value_pool = (
        list(canonical.CONTROL_ACTION_IDS)
        + _UNKNOWN_ACTIONS
        + _NONSTRING_VALUES
    )
    keys = rng.sample(pool_keys, rng.randint(0, 11))
    return _pick_scheme(rng), {k: rng.choice(value_pool) for k in keys}


SCENARIOS = (
    _sc_valid,
    _sc_unknown_input,
    _sc_unknown_action,
    _sc_nonstring_value,
    _sc_missing_keys,
    _sc_extra_keys,
    _sc_zero_engage,
    _sc_multi_engage,
    _sc_compat_violation,
    _sc_analog_violation,
    _sc_non_mapping,
    _sc_scheme_variety,
    _sc_random_free,
)


def _gen_maps(seed, count):
    rng = random.Random(seed)
    cases = []
    for index in range(count):
        scenario = SCENARIOS[index % len(SCENARIOS)]
        cases.append(scenario(rng))
    return cases


def _gen_physical(rng):
    sample = {
        "grip": rng.choice(_BOOL_POOL),
        # gripAnalog mirrors the trigger pool exactly (same sanitizer band /
        # neutral semantics in both resolvers): present ~90% of the time so
        # the grip-analog holder path is fuzzed aggressively, absent (or
        # malformed) otherwise so the neutral path is covered too.
        "gripAnalog": rng.choice(_TRIGGER_POOL),
        "trigger": rng.choice(_TRIGGER_POOL),
        "buttonA": rng.choice(_BOOL_POOL),
        "buttonB": rng.choice(_BOOL_POOL),
        "joystickX": rng.choice(_AXIS_POOL),
        "joystickY": rng.choice(_AXIS_POOL),
    }
    if rng.random() < 0.10:
        del sample["gripAnalog"]
    roll = rng.random()
    if roll < 0.10:
        del sample[rng.choice(list(sample.keys()))]
    elif roll < 0.15:
        sample["trigger_raw"] = 0.5
    return sample


def _gen_sequences(seed, count, maps):
    rng = random.Random(seed)
    valid_maps = [
        bindings for _, bindings in maps
        if isinstance(bindings, dict)
        and canonical.validate_control_bindings(bindings)[0]
    ]
    invalid_maps = [
        bindings for _, bindings in maps
        if isinstance(bindings, dict)
        and not canonical.validate_control_bindings(bindings)[0]
    ]
    assert valid_maps, "fuzz produced no valid maps"
    assert invalid_maps, "fuzz produced no invalid maps"
    seqs = []
    for _ in range(count):
        roll = rng.random()
        if roll < 0.40:
            scheme = rng.choice(["Standard", "Alternative"])
            bindings = rng.choice(
                [None, {"nonsense": True}, rng.choice(maps)[1]]
            )
        elif roll < 0.80:
            scheme = "Custom"
            bindings = rng.choice(valid_maps)
        elif roll < 0.90:
            scheme = "Custom"
            bindings = rng.choice(invalid_maps)
        else:
            scheme = rng.choice(
                [s for s in _SCHEME_POOL
                 if s not in ("Standard", "Alternative", "Custom")]
            )
            bindings = rng.choice(maps)[1]
        samples = [_gen_physical(rng) for _ in range(rng.randint(1, 5))]
        seqs.append(
            {"scheme": scheme, "bindings": bindings, "samples": samples}
        )
    return seqs


def _error_keys(errors, bindings):
    """Sorted ``[input, message]`` pairs; the only normalization beyond
    ordering is the documented ``<non-string>`` payload carve-out for
    ``unknown action`` errors whose raw value is not a string."""
    keys = []
    for entry in errors:
        inp = entry.get("input", "")
        message = entry.get("message", "")
        raw = bindings.get(inp, _MISSING) if isinstance(bindings, dict) else _MISSING
        if (
            message.startswith("unknown action: ")
            and raw is not _MISSING
            and not isinstance(raw, str)
        ):
            keys.append([inp, "unknown action: <non-string>"])
        else:
            keys.append([inp, message])
    return sorted(keys)


def _dump(value):
    return json.dumps(value, sort_keys=True, default=str)


def _run_node(maps, seqs):
    payload = {
        "maps": [{"scheme": s, "bindings": b} for s, b in maps],
        "seqs": seqs,
    }
    with tempfile.TemporaryDirectory(prefix="b7-fuzz-") as tmp:
        tmpdir = Path(tmp)
        payload_path = tmpdir / "payload.json"
        out_path = tmpdir / "results.json"
        runner_path = tmpdir / "runner.cjs"
        payload_path.write_text(json.dumps(payload), encoding="utf-8")
        runner_path.write_text(RUNNER_CJS, encoding="utf-8")
        completed = subprocess.run(
            ["node", str(runner_path), str(BINDINGS_JS),
             str(payload_path), str(out_path)],
            cwd=tmpdir,
            capture_output=True,
            text=True,
            timeout=120,
        )
        if completed.returncode != 0:
            raise AssertionError(
                "node harness failed:\n" + completed.stdout + "\n" + completed.stderr
            )
        if "B7-FUZZ PASS" not in completed.stdout:
            raise AssertionError(
                "node harness missing success marker:\n"
                + completed.stdout + "\n" + completed.stderr
            )
        return json.loads(out_path.read_text(encoding="utf-8"))


def _require_node(testcase):
    if shutil.which("node") is None:
        testcase.skipTest("node is not available")
    if not BINDINGS_JS.exists():
        testcase.skipTest(f"browser bindings module missing: {BINDINGS_JS}")


class FuzzMapParityTests(unittest.TestCase):
    def test_seeded_maps_agree_across_all_three_implementations(self):
        _require_node(self)
        maps = _gen_maps(MAP_SEED, N_MAP_CASES)
        self.assertEqual(len(maps), N_MAP_CASES)
        results = _run_node(maps, [])
        js_results = results["mapResults"]
        self.assertEqual(len(js_results), len(maps))
        for index, ((scheme, bindings), js) in enumerate(zip(maps, js_results)):
            c_valid, c_errors = canonical.validate_control_bindings(bindings)
            m_valid, m_errors = mirror.validate_control_bindings(bindings)
            c_norm = canonical.normalize_control_bindings(bindings)
            m_norm = mirror.normalize_control_bindings(bindings)
            c_eff = canonical.effective_control_config(scheme, bindings)
            m_eff = mirror.effective_control_config(scheme, bindings)
            c_keys = _error_keys(c_errors, bindings)
            m_keys = _error_keys(m_errors, bindings)
            j_keys = _error_keys(js["errors"], bindings)
            j_eff_keys = _error_keys(js["resolveErrors"], bindings)
            c_eff_keys = _error_keys(c_eff[3], bindings)

            def report(note):
                return (
                    f"\nB7 fuzz divergence ({note}) "
                    f"seed={MAP_SEED} map_index={index}\n"
                    f" scheme={scheme!r}\n"
                    f" map={_dump(bindings)}\n"
                    f" canonical={{valid={c_valid}, errors={_dump(c_keys)}, "
                    f"normalize={_dump(c_norm)}, eff=({c_eff[0]!r}, "
                    f"{_dump(c_eff[1])}, fallback={c_eff[2]}, "
                    f"eff_errors={_dump(c_eff_keys)})}}\n"
                    f" mirror={{valid={m_valid}, errors={_dump(m_keys)}, "
                    f"normalize={_dump(m_norm)}, eff=({m_eff[0]!r}, "
                    f"{_dump(m_eff[1])}, fallback={m_eff[2]}, "
                    f"eff_errors={_dump(_error_keys(m_eff[3], bindings))})}}\n"
                    f" js={{valid={js['valid']}, errors={_dump(j_keys)}, "
                    f"scheme={js['scheme']!r}, fallback={js['fallback']}, "
                    f"bindings={_dump(js['bindings'])}, "
                    f"resolve_errors={_dump(j_eff_keys)}}}"
                )

            # Canonical <-> mirror must agree bit-for-bit (same language).
            self.assertEqual(m_valid, c_valid, report("mirror validity"))
            self.assertEqual(m_keys, c_keys, report("mirror errors"))
            self.assertEqual(m_norm, c_norm, report("mirror normalize"))
            self.assertEqual(
                m_eff[0], c_eff[0], report("mirror effective scheme")
            )
            self.assertEqual(
                m_eff[1], c_eff[1], report("mirror effective bindings")
            )
            self.assertEqual(
                m_eff[2], c_eff[2], report("mirror effective fallback")
            )
            self.assertEqual(
                _error_keys(m_eff[3], bindings),
                c_eff_keys,
                report("mirror effective errors"),
            )
            # Browser JS must agree with the canonical rules.
            self.assertEqual(js["valid"], c_valid, report("js validity"))
            self.assertEqual(j_keys, c_keys, report("js errors"))
            self.assertEqual(
                js["scheme"], c_eff[0], report("js effective scheme")
            )
            self.assertEqual(
                js["fallback"], c_eff[2], report("js effective fallback")
            )
            self.assertEqual(
                js["bindings"], c_eff[1], report("js effective bindings")
            )
            self.assertEqual(
                j_eff_keys, c_eff_keys, report("js effective errors")
            )
            self.assertEqual(
                _dump(js["bindings"]),
                _dump(c_eff[1]),
                report("js canonical serialization"),
            )


class FuzzResolverInvariantTests(unittest.TestCase):
    def test_seeded_resolver_sequences_hold_language_agnostic_invariants(self):
        _require_node(self)
        maps = _gen_maps(MAP_SEED, N_MAP_CASES)
        seqs = _gen_sequences(SEQ_SEED, N_RESOLVER_CASES, maps)
        self.assertEqual(len(seqs), N_RESOLVER_CASES)
        results = _run_node([], seqs)
        seq_results = results["seqResults"]
        self.assertEqual(len(seq_results), len(seqs))
        for index, (seq, res) in enumerate(zip(seqs, seq_results)):
            if res["count"]:
                self.fail(
                    f"\nB7 resolver invariant violation seed={SEQ_SEED} "
                    f"seq_index={index}\n"
                    f" scheme={seq['scheme']!r}\n"
                    f" map={_dump(seq['bindings'])}\n"
                    f" samples={_dump(seq['samples'])}\n"
                    f" violations={_dump(res['violations'])}"
                )


if __name__ == "__main__":
    unittest.main()
