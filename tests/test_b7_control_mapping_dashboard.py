"""Phase C coverage for B7 configurable controller mapping (desktop dashboard).

Exercises ``launcher/web_dashboard/*`` plus the supervisor snapshot option
metadata it consumes: the Custom Controller Mapping sub-page inside the
Teleoperation Controls settings-stack, its snapshot-driven rendering, and
its local-draft/apply wiring. Static-source assertions pin the structure
and the draft/no-leak contracts; DOM-seeded node harnesses drive the real
``app.js`` draft path and the real ``dashboard_view.js`` ``renderTeleop``
without a browser. Skips the node harnesses when node is unavailable.

Model under test (Quest parity): six inputs (grip, trigger, face_primary,
face_secondary, thumbstick_y, thumbstick_x); Clutch (engage) is an ordinary
action on the eligible rows with no global selector; exactly-one-engage is
the ONLY hard rule (duplicate holders of any other action are legal and
only warn; the resolver arbitrates them deterministically).

Draft contract under test: entering the Custom-only sub-page copies the
applied mapping into a local draft VERBATIM (no auto-repair, no notice);
row edits POST nothing and mutate ONLY the edited row (no auto-transfer);
scheme selection lives on the main-page Control Scheme select (one change
stages one update and POSTs once, and never opens the editor); the draft
may transiently hold zero or two Clutches, which blocks Apply with an
inline human-readable reason; warnings (duplicates, mixed analog+button)
never block Apply; only an explicit Apply of a locally-valid complete
mapping POSTs exactly once through the existing teleop settings endpoint;
invalid Apply posts nothing and shows the blocking reason; Back discards
the draft. Status model: quiet ``No unsaved changes`` when pristine,
``Unsaved changes — Apply to save`` when dirty-valid, the blocking reason
while invalid, and a brief ``Mapping applied`` after a confirmed Apply.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest
from html.parser import HTMLParser
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
DASHBOARD = PROJECT_ROOT / "launcher" / "web_dashboard"
SCRIPT_FILES = ("dashboard_core.js", "dashboard_view.js", "app.js", "edit_guard.js")

# Editor display order mandated by the Phase C deliverable: the six
# canonical inputs, with the thumbstick as two analog axes (Up / Down,
# Left / Right). Clutch (engage) is an ordinary action on the eligible
# rows; there is no separate selector.
BINDING_ORDER = (
    "grip",
    "trigger",
    "face_primary",
    "face_secondary",
    "thumbstick_y",
    "thumbstick_x",
)

BINDING_IDS = [f"teleop-binding-{name}" for name in BINDING_ORDER]

# Needles are concatenated so this file itself never contains the banned
# literals: neither the selector label string nor the clutch-selector id
# may remain anywhere in the dashboard sources, including comments.
_CLUTCH_SELECTOR_NEEDLE = "Clutch " + "Input:"
_CLUTCH_ID_NEEDLE = "teleop-clutch" + "-input"

# Legacy wording from the removed auto-transfer/sanitize model. None may
# remain anywhere in the dashboard sources (user-facing or comments): row
# edits never transfer the clutch, drafts are never sanitized, and the
# analog-uniqueness error is gone (duplicates are legal).
_LEGACY_DRAFT_NEEDLES = (
    "Clutch moved",
    "Clutch set to",
    "at most one input",
    "Apply to send",
    "Custom draft sanitized",
    "preset loaded into the draft",
    "choose a single clutch input",
    "engage mappings",
)

# Legacy four-direction input ids from the pre-6-key editor. None may
# remain in the dashboard sources.
_LEGACY_DIRECTION_IDS = (
    "thumbstick_left",
    "thumbstick_right",
    "thumbstick_up",
    "thumbstick_down",
)


def _dashboard_script() -> str:
    return "\n".join(
        (DASHBOARD / name).read_text(encoding="utf-8") for name in SCRIPT_FILES
    )


def _dashboard_sources() -> dict[str, str]:
    sources = {
        name: (DASHBOARD / name).read_text(encoding="utf-8")
        for name in (*SCRIPT_FILES, "index.html")
    }
    return sources


def _element_ids(html: str) -> list[str]:
    identifiers: list[str] = []

    class Parser(HTMLParser):
        def handle_starttag(self, tag, attrs):
            identifiers.extend(value for name, value in attrs if name == "id")

    Parser().feed(html)
    return identifiers


class ControllerMappingStructureTests(unittest.TestCase):
    def test_mapping_section_lives_inside_the_teleop_settings_stack(self):
        html = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        stack_start = html.index('<div class="settings-stack">')
        stack_end = html.index('<p class="hint">Joint clamp caps each send')
        stack = html[stack_start:stack_end]
        self.assertIn('<h3 class="wrist-section-heading">Custom Controller Mapping</h3>', stack)
        # Single main-page scheme control: a Control Scheme select in a label
        # row (Standard->Alternative->Custom per the server list, one POST per
        # change). The old cycle button is gone.
        self.assertIn(
            '<label class="wrist-row">Control Scheme: '
            '<select id="teleop-control-scheme"',
            stack,
        )
        self.assertNotIn('teleop-control-scheme-cycle', stack)
        self.assertIn('<div id="teleop-control-bindings" class="wrist-row" hidden>', stack)
        self.assertIn(
            '<p id="teleop-control-mapping-status" class="status-line wrist-row"',
            stack,
        )
        for binding_id in BINDING_IDS:
            self.assertIn(f'id="{binding_id}"', stack)

    def test_no_new_details_panel_and_control_panel_selector_intact(self):
        html = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        # Teleoperation Controls, Camera Roles, Calibration, System Health.
        self.assertEqual(html.count('<details class="panel">'), 4)
        # Three top-level tabs (Control Center, Training & AI, Debug-only
        # Testing): the mapping page is still a sub-page of Controls.
        self.assertEqual(html.count('role="tab"'), 3)
        script = _dashboard_script()
        self.assertIn('document.querySelector("#control-panel > details.panel")', script)

    def test_mapping_subpage_nav_structure(self):
        html = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        stack_start = html.index('<div class="settings-stack">')
        stack = html[stack_start:]
        # Main page keeps one scheme select plus the Custom-only
        # editor entry ("Edit Custom Mapping", enabled only for Custom).
        self.assertIn('id="teleop-mapping-open"', stack)
        self.assertIn("Custom Controller Mapping", stack)
        self.assertIn("Edit Custom Mapping", stack)
        self.assertIn('id="teleop-control-scheme"', stack)
        self.assertNotIn("teleop-control-scheme-cycle", stack)
        self.assertNotIn("Custom Controller Mapping  &gt;", stack)
        # Dedicated sub-page with an explicit way back; hidden until opened.
        self.assertIn('id="teleop-mapping-subpage"', stack)
        self.assertIn('id="teleop-mapping-back"', stack)
        self.assertIn("Back to Controls", stack)
        self.assertRegex(
            html, r'<div id="teleop-mapping-subpage"[^>]*\bhidden\b'
        )
        # Draft controls: the six binding rows, apply, and a change notice
        # line. Scheme selection lives on the main-page Control Scheme
        # select, so no cycle button remains anywhere. There is no clutch
        # selector: clutch is an ordinary row action, so neither its id nor
        # its label text may appear.
        self.assertNotIn('teleop-control-scheme-cycle', stack)
        self.assertIn('id="teleop-mapping-apply"', stack)
        self.assertIn('id="teleop-mapping-notice"', stack)
        self.assertIn('id="teleop-controls-main"', stack)
        self.assertNotIn(_CLUTCH_ID_NEEDLE, stack)
        self.assertNotIn(_CLUTCH_SELECTOR_NEEDLE, stack)
        self.assertNotIn("Clutch / Engage Input", html)

    def test_no_clutch_selector_anywhere_in_dashboard_sources(self):
        for name, source in _dashboard_sources().items():
            self.assertNotIn(_CLUTCH_SELECTOR_NEEDLE, source, name)
            self.assertNotIn(_CLUTCH_ID_NEEDLE, source, name)

    def test_no_legacy_draft_wording_anywhere_in_dashboard_sources(self):
        for name, source in _dashboard_sources().items():
            for needle in _LEGACY_DRAFT_NEEDLES:
                self.assertNotIn(needle, source, f"{name} still contains {needle!r}")

    def test_no_legacy_direction_inputs_anywhere_in_dashboard_sources(self):
        for name, source in _dashboard_sources().items():
            for legacy in _LEGACY_DIRECTION_IDS:
                self.assertNotIn(legacy, source, f"{name} still references {legacy}")

    def test_all_mapping_element_ids_are_unique(self):
        self.assertEqual(
            len(_element_ids((DASHBOARD / "index.html").read_text(encoding="utf-8"))),
            len(set(_element_ids((DASHBOARD / "index.html").read_text(encoding="utf-8")))),
        )

    def test_binding_editor_row_order_matches_the_deliverable(self):
        html = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        found = [binding_id for binding_id in BINDING_IDS if f'id="{binding_id}"' in html]
        self.assertEqual(found, BINDING_IDS)
        positions = [html.index(f'id="{binding_id}"') for binding_id in BINDING_IDS]
        self.assertEqual(positions, sorted(positions))

    def test_gripper_rows_have_toggleable_ids(self):
        html = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="teleop-gripper-trigger-row"', html)
        self.assertIn('id="teleop-gripper-speed-row"', html)
        styles = (DASHBOARD / "styles.css").read_text(encoding="utf-8")
        self.assertIn(".control-binding-row", styles)

    def test_thumbstick_axes_have_editor_rows(self):
        html = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        # The thumbstick is two analog-axis rows with human-readable labels;
        # the four legacy direction rows (and their bare labels) are gone.
        self.assertIn('id="teleop-binding-thumbstick_y"', html)
        self.assertIn("teleop-binding-thumbstick_y-label", html)
        self.assertIn("Thumbstick Up / Down", html)
        self.assertIn('id="teleop-binding-thumbstick_x"', html)
        self.assertIn("teleop-binding-thumbstick_x-label", html)
        self.assertIn("Thumbstick Left / Right", html)
        for label in ("Grip", "Trigger", "A / X", "B / Y"):
            self.assertIn(label, html)
        for legacy_label in (
            ">Thumbstick Left<",
            ">Thumbstick Right<",
            ">Thumbstick Up<",
            ">Thumbstick Down<",
        ):
            self.assertNotIn(legacy_label, html)

    def test_clutch_wording_pins(self):
        html = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        script = _dashboard_script()
        # No selector label anywhere; the holder row reads "<base> — Clutch".
        self.assertNotIn(_CLUTCH_SELECTOR_NEEDLE, html)
        self.assertNotIn(_CLUTCH_SELECTOR_NEEDLE, script)
        self.assertNotIn("Clutch / Engage Input", html)
        self.assertNotIn("Clutch / Engage Input", script)
        self.assertIn("— Clutch", script)

    def test_abandoned_pivot_control_is_absent_from_the_dashboard(self):
        html = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        self.assertNotIn("teleop-wrist-pivot", html)
        self.assertNotIn("Wrist Pivot Compensation", html)
        self.assertNotIn("wrist_pivot_compensation", html)
        # The Wrist heading and the Natural Arc row remain.
        self.assertIn("Wrist", html)
        self.assertIn('id="teleop-natural-wrist-arc"', html)


class ControllerMappingRenderTests(unittest.TestCase):
    def test_scheme_and_bindings_render_from_snapshot_options(self):
        script = _dashboard_script()
        for key in (
            "options.control_scheme",
            "options.control_scheme_labels",
            "options.control_binding_compatibility",
            "options.control_binding_actions",
            "options.control_action_labels",
            "options.control_binding_input_labels",
            "settings.control_scheme",
            "settings.control_bindings",
        ):
            self.assertIn(key, script)
        self.assertIn("function renderControlMapping(settings, options, revision", script)

    def test_snapshot_metadata_carries_analog_and_preset_tables(self):
        script = _dashboard_script()
        # The dashboard consumes presets for whole-scheme draft fills; the
        # analog list is backend/resolver metadata (duplicates are legal, so
        # the dashboard enforces no analog rule and reads no analog table).
        self.assertIn("control_scheme_presets", script)
        self.assertNotIn("control_analog_actions", script)
        snapshot = (PROJECT_ROOT / "launcher" / "supervisor_snapshot.py").read_text(
            encoding="utf-8"
        )
        self.assertIn('"control_analog_actions"', snapshot)
        self.assertIn('"control_scheme_presets"', snapshot)
        # The removed selector's label table must not come back.
        self.assertNotIn("control_clutch_choice_labels", snapshot)
        self.assertNotIn("control_clutch_choice_labels", script)

    def test_dashboard_does_not_hard_code_compatibility_or_validation(self):
        script = _dashboard_script()
        self.assertNotIn("CONTROL_BINDING_COMPATIBILITY", script)
        self.assertNotIn("CONTROL_ANALOG_ACTIONS", script)
        self.assertNotIn("exactly one input must map to engage", script)
        self.assertNotIn("must be none when thumbstick_left", script)
        self.assertIn("settings.control_bindings_valid", script)
        self.assertIn("settings.effective_control_bindings", script)
        # The editor warning follows the desired-draft validity, exposed
        # separately from the applied validity above.
        self.assertIn("settings.draft_control_bindings_valid", script)
        # Closed-page fallback is id-free (Quest parity): backend error
        # entries carry raw input/action ids, so the closed status renders no
        # per-error detail suffix — and reads no per-error list. Reasons
        # surface in the open editor through the snapshot-metadata draft
        # validator (app.js) instead.
        self.assertNotIn("settings.control_bindings_errors", script)
        self.assertNotIn("settings.draft_control_bindings_errors", script)
        self.assertNotIn("${entry.input}: ${entry.message}", script)

    def test_editor_and_contextual_visibility_rules_are_snapshot_driven(self):
        view = (DASHBOARD / "dashboard_view.js").read_text(encoding="utf-8")
        render = view.split("function renderControlMapping")[1].split(
            "function renderTeleop", 1
        )[0]
        # Single main-page scheme control: the select value follows the
        # applied scheme; the canonical order is the server-provided option
        # list (an empty list disables, never invents tokens). The Custom-only
        # editor opens only for the applied Custom scheme; the grid shows
        # only while the draft is open.
        self.assertIn('const schemeSelect = byId("teleop-control-scheme")', render)
        self.assertIn("applyServerControl(schemeSelect, appliedScheme, revision)", render)
        self.assertIn("schemeSelect.disabled = mappingDisabled || draftActive || schemeOrder.length === 0", render)
        self.assertIn('openButton.disabled = mappingDisabled || appliedScheme !== "Custom"', render)
        self.assertIn("editor.hidden = !draftActive", render)
        self.assertIn('"Custom"', render)
        self.assertIn("state.mappingDraftActive", render)
        # Every row offers its full snapshot compatibility list: no engage
        # split in the option lists, no locked holder row. The only engage
        # comparison left is the holder-row detection for the label suffix.
        self.assertIn("compatible.map((action)", render)
        self.assertIn('|| "") === "engage"', render)
        self.assertNotIn('!== "engage"', render)
        self.assertNotIn("select.disabled = true", render)
        # Contextual gripper rows follow the backend-computed effective mapping.
        self.assertIn('effectiveActions.includes("gripper_analog")', render)
        self.assertIn('"gripper_open"', render)
        self.assertIn('"gripper_close"', render)
        # Preference reversal: the trigger row never hides (visible +
        # disabled without analog); the speed row keeps hiding.
        self.assertIn("triggerRow.hidden = false", render)
        self.assertNotIn("triggerRow.hidden = !hasAnalogGripper", render)
        self.assertIn("speedRow.hidden = !hasAnyGripperMotion", render)
        # Gripper derivation reads the backend EFFECTIVE mapping, never the
        # draft DOM: the effective source precedes the row visibility writes.
        self.assertIn("settings.effective_control_bindings", render)
        self.assertLess(
            render.index("settings.effective_control_bindings"),
            render.index("triggerRow.hidden"),
        )

    def test_render_teleop_has_no_pivot_row_or_exclusion_logic(self):
        view = (DASHBOARD / "dashboard_view.js").read_text(encoding="utf-8")
        teleop = view.split("function renderTeleop")[1].split(
            "function syncClampCustomVisibility", 1
        )[0]
        # The abandoned pivot control is gone: no pivot row, hint, or
        # exclusion branch remains in the teleop render...
        self.assertNotIn("pivot", teleop.lower())
        self.assertNotIn("wrist_pivot", teleop)
        # ...while the Natural Arc select renders as an ordinary
        # option-driven row.
        self.assertIn("teleop-natural-wrist-arc", teleop)
        self.assertIn("natural_wrist_arc", teleop)
        app = (DASHBOARD / "app.js").read_text(encoding="utf-8")
        self.assertNotIn("teleop-wrist-pivot", app)
        self.assertNotIn("wrist_pivot_compensation", app)
        self.assertNotIn('if (target.id === "teleop-natural-wrist-arc")', app)

    def test_non_analog_gripper_disables_but_never_hides_the_trigger_row(self):
        view = (DASHBOARD / "dashboard_view.js").read_text(encoding="utf-8")
        render = view.split("function renderControlMapping")[1].split(
            "function renderTeleop", 1
        )[0]
        # Preference reversal: the trigger-direction row stays VISIBLE with
        # its select disabled when no analog gripper is effective; the speed
        # row keeps its historical hide behavior.
        self.assertIn("triggerRow.hidden = false", render)
        self.assertNotIn("triggerRow.hidden = !hasAnalogGripper", render)
        self.assertIn("speedRow.hidden = !hasAnyGripperMotion", render)

    def test_invalid_draft_fallback_message_rendering(self):
        view = (DASHBOARD / "dashboard_view.js").read_text(encoding="utf-8")
        self.assertIn(
            "Mapping invalid — Standard fallback is currently effective", view
        )
        self.assertIn("Custom mapping valid.", view)

    def test_applied_flash_status_after_confirm(self):
        view = (DASHBOARD / "dashboard_view.js").read_text(encoding="utf-8")
        # Brief post-Apply confirmation (Quest parity): the closed mapping
        # status reads "Mapping applied" while the flash flag is set.
        self.assertIn("state.mappingAppliedFlash", view)
        self.assertIn('"Mapping applied"', view)
        app = (DASHBOARD / "app.js").read_text(encoding="utf-8")
        self.assertIn("state.mappingAppliedFlash = true", app)
        self.assertIn("state.mappingAppliedFlash = false", app)
        core = (DASHBOARD / "dashboard_core.js").read_text(encoding="utf-8")
        self.assertIn("mappingAppliedFlash", core)

    def test_draft_apply_control_is_owned_by_the_draft_validator(self):
        view = (DASHBOARD / "dashboard_view.js").read_text(encoding="utf-8")
        render = view.split("function renderControlMapping")[1].split(
            "function renderTeleop", 1
        )[0]
        # A snapshot render must never re-enable Apply under an invalid
        # draft: while the draft is active only an in-flight save may force
        # the control disabled.
        self.assertIn("refreshMappingDraftUI", view)
        self.assertNotIn("applyButton.disabled = state.teleopPending || !draftActive", render)

    def test_mapping_controls_share_the_teleop_guard_transaction(self):
        view = (DASHBOARD / "dashboard_view.js").read_text(encoding="utf-8")
        # The scheme select carries the applied scheme token in .value (clamp
        # parity) so a fresh pick bridges the admission gap in the guard; the
        # payload scheme itself rides the same teleop transaction.
        self.assertIn('"teleop-control-scheme"', view)
        self.assertNotIn('"teleop-control-scheme-cycle"', view)
        self.assertIn('values["teleop-control-scheme"] = desired.control_scheme', view)
        for binding_id in BINDING_IDS:
            self.assertIn(f'"{binding_id}"', view)


class ControllerMappingPayloadTests(unittest.TestCase):
    def test_mapping_ids_are_draft_scoped_while_autosave_covers_the_rest(self):
        app = (DASHBOARD / "app.js").read_text(encoding="utf-8")
        self.assertIn("const TELEOP_MAPPING_IDS", app)
        self.assertIn("const TELEOP_AUTO_IDS", app)
        mapping_literal = app.split("const TELEOP_MAPPING_IDS", 1)[1].split("];", 1)[0]
        # Custom-only editor: the draft is exactly the six binding rows. The
        # scheme itself is never drafted in-DOM (the main-page select stages
        # it through the mapping-draft machinery).
        self.assertNotIn('"teleop-control-scheme"', mapping_literal)
        for binding_id in BINDING_IDS:
            self.assertIn(f'"{binding_id}"', mapping_literal)
        # The scheme select auto-saves (one change stages one update through
        # the shared teleop path); the old cycle button is gone.
        auto_literal = app.split("const TELEOP_AUTO_IDS", 1)[1].split("];", 1)[0]
        self.assertIn('"teleop-control-scheme"', auto_literal)
        self.assertNotIn('teleop-control-scheme-cycle', auto_literal)
        self.assertNotIn('teleop-control-scheme-cycle', app)
        self.assertNotIn("function onDraftSchemeChange(", app)
        # Exactly the six binding selects, in editor order.
        self.assertEqual(mapping_literal.count("teleop-binding-"), len(BINDING_IDS))
        positions = [mapping_literal.index(f'"{binding_id}"') for binding_id in BINDING_IDS]
        self.assertEqual(positions, sorted(positions))
        self.assertIn('"teleop-binding-thumbstick_y"', mapping_literal)
        self.assertIn('"teleop-binding-thumbstick_x"', mapping_literal)
        # No selector id and no selector branch in the change router.
        self.assertNotIn(_CLUTCH_ID_NEEDLE, app)
        self.assertNotIn("onClutchChange", app)
        # Draft controls never enter the auto-save transaction.
        self.assertIn("TELEOP_MAPPING_IDS.includes(target.id)", app)
        self.assertIn("TELEOP_AUTO_IDS.includes(target.id)", app)

    def test_binding_input_order_is_the_six_key_model(self):
        app = (DASHBOARD / "app.js").read_text(encoding="utf-8")
        view = (DASHBOARD / "dashboard_view.js").read_text(encoding="utf-8")
        order_literal = view.split("const CONTROL_BINDING_INPUT_ORDER", 1)[1].split("];", 1)[0]
        for input_id in BINDING_ORDER:
            self.assertIn(f'"{input_id}"', order_literal)
        positions = [order_literal.index(f'"{input_id}"') for input_id in BINDING_ORDER]
        self.assertEqual(positions, sorted(positions))
        self.assertNotIn('"thumbstick_left"', order_literal)
        # CONTROL_BINDING_INPUTS derives from the mapping ids: scheme plus
        # six rows, nothing else.
        self.assertIn("CONTROL_BINDING_IDS.map((id)", app)
        self.assertNotIn("function fullBindingsForPayload(", app)
        self.assertNotIn("function draftClutchChoices(", app)
        # No hard-coded legacy clutch fallback remains.
        self.assertNotIn("stick reserved for clutch", app)
        self.assertNotIn("stickClutch", app)
        self.assertNotIn("stickDirections", app)

    def test_non_mapping_autosave_reads_mapping_from_applied_state(self):
        app = (DASHBOARD / "app.js").read_text(encoding="utf-8")
        read_values = app.split("function readTeleopValues()", 1)[1].split(
            "function readTeleopValuesForApply", 1
        )[0]
        self.assertIn("state.appliedMapping", read_values)
        self.assertNotIn('"teleop-control-scheme": readControlValue', read_values)
        # A missing applied key must never fall back to the hidden draft DOM:
        # the loop defaults to the Standard preset value, else "none".
        self.assertNotIn("readControlValue(byId(id))", read_values)
        self.assertIn("control_scheme_presets", read_values)
        self.assertIn('"none"', read_values)
        # Only the explicit Apply path builds mapping fields from the draft.
        self.assertIn("function readTeleopValuesForApply(draftMapping)", app)
        self.assertIn("function applyMappingDraft()", app)

    def test_payload_carries_exactly_the_six_keys_with_no_special_casing(self):
        app = (DASHBOARD / "app.js").read_text(encoding="utf-8")
        self.assertIn("function fullTeleopPayloadBindings(values, mappingOverride)", app)
        payload_fn = app.split("function fullTeleopPayloadBindings(values, mappingOverride)")[1].split(
            "function ", 1
        )[0]
        # Straight six-key map, presets included: no per-scheme branches.
        self.assertNotIn("thumbstick_x", payload_fn)
        self.assertNotIn('scheme === "Custom"', payload_fn)
        self.assertNotIn("standardPreset", payload_fn)

    def test_binding_edits_are_non_destructive(self):
        app = (DASHBOARD / "app.js").read_text(encoding="utf-8")
        handler = app.split("function onDraftBindingChange(event)")[1].split(
            "async function ", 1
        )[0]
        # The edit sets ONLY the edited row (already in the DOM select) and
        # refreshes the draft UI: no other row is ever reassigned, no notice
        # is written, nothing is sent.
        self.assertIn("guard.noteUserEdit(target)", handler)
        self.assertIn("refreshMappingDraftUI()", handler)
        self.assertNotIn('= "none"', handler)
        self.assertNotIn("setBindingRowOptions", handler)
        self.assertNotIn("Clutch moved", handler)
        self.assertNotIn("Clutch set to", handler)
        self.assertNotIn("setMappingNotice", handler)
        self.assertNotIn("saveTeleop", handler)
        self.assertNotIn("postCommand", handler)

    def test_validation_enforces_only_exactly_one_engage(self):
        app = (DASHBOARD / "app.js").read_text(encoding="utf-8")
        validate = app.split("function validateMappingDraftLocal(scheme, bindings)")[1].split(
            "function ", 1
        )[0]
        # Generic over the snapshot metadata: all six keys, per-input
        # compat/known-action checks, and exactly-one engage. Duplicate
        # holders of any other action are LEGAL (they only warn), so the
        # analog-uniqueness rule is gone.
        self.assertIn("options.control_binding_compatibility", validate)
        self.assertIn("Choose one Clutch before applying", validate)
        self.assertIn("Clutch is assigned to multiple controls", validate)
        self.assertIn("mappingCannotUseReason(input, action)", validate)
        cannot_use = app.split("function mappingCannotUseReason(input, action)")[1].split(
            "function ", 1
        )[0]
        self.assertIn("cannot use", cannot_use)
        self.assertNotIn("at most one input may map to", validate)
        self.assertNotIn("engage mappings", validate)
        self.assertNotIn("choose a single clutch input", validate)
        self.assertNotIn("unknown action", validate)
        self.assertNotIn("control_analog_actions", validate)

    def test_user_facing_status_model_matches_quest(self):
        app = (DASHBOARD / "app.js").read_text(encoding="utf-8")
        # Quiet pristine, dirty-valid, and brief applied lines (Quest parity).
        self.assertIn('"No unsaved changes"', app)
        self.assertIn('"Unsaved changes — Apply to save"', app)
        self.assertIn('"Mapping applied"', app)
        # Amber non-blocking warnings: duplicates, mixed analog+button, with
        # the concise join/collapse form.
        self.assertIn("function mappingDraftWarnings(bindings)", app)
        self.assertIn("is mapped to multiple controls", app)
        self.assertIn("Warning: Gripper has both analog and button controls", app)
        self.assertIn("Warning: Wrist Roll has both analog and button controls", app)
        self.assertIn("(+${", app)
        # The removed narration never appears.
        self.assertNotIn("Custom mapping valid — Apply to send it.", app)
        self.assertNotIn("Mapping invalid — fix and Apply", app)
        self.assertNotIn("preset loaded into the draft", app)

    def test_no_auto_repair_on_open_or_scheme_select(self):
        app = (DASHBOARD / "app.js").read_text(encoding="utf-8")
        # Drafts seed verbatim; nothing sanitizes them on open, on scheme
        # select, or on row edits. The editor is Custom-only: scheme selection
        # lives on the main-page select and never enters the draft.
        self.assertNotIn("sanitizeCustomDraftBindings", app)
        self.assertNotIn("engageCapableInputs", app)
        self.assertNotIn("sanitizeNoticeText", app)
        self.assertNotIn("Custom draft sanitized", app)
        self.assertNotIn("function onDraftSchemeChange(", app)
        self.assertNotIn("function cycleControlScheme(", app)
        self.assertNotIn("function stageAndSaveScheme(", app)
        self.assertIn("function onControlSchemeChange()", app)
        self.assertIn("function openMappingSubpage()", app)
        opener = app.split("function openMappingSubpage()")[1].split("function ", 1)[0]
        self.assertIn("(applied.bindings || {})[input]", opener)
        # The Custom-only open refuses a non-Custom applied scheme outright,
        # so the draft can never seed from a preset scheme.
        self.assertIn('if ((applied.scheme || "Standard") !== "Custom") return;', opener)
        select_body = app.split("function onControlSchemeChange()")[1].split("function ", 1)[0]
        self.assertNotIn("sanitizeCustomDraftBindings", select_body)
        self.assertNotIn("setMappingNotice", select_body)

    def test_scheme_select_never_opens_the_mapping_subpage(self):
        app = (DASHBOARD / "app.js").read_text(encoding="utf-8")
        self.assertIn(
            'byId("teleop-mapping-open").addEventListener("click", openMappingSubpage);',
            app,
        )
        # The scheme select has no direct click listener: it routes through
        # the delegated teleop change gate to onControlSchemeChange.
        self.assertIn('if (target.id === "teleop-control-scheme") {', app)
        self.assertIn("void onControlSchemeChange();", app)
        self.assertNotIn("function cycleControlScheme(", app)
        self.assertNotIn("function stageAndSaveScheme(", app)
        self.assertNotIn("teleop-control-scheme-cycle", app)
        select_body = app.split("function onControlSchemeChange()")[1].split("function ", 1)[0]
        self.assertNotIn("openMappingSubpage", select_body)
        self.assertNotIn("mappingDraftActive = true", select_body)
        # While the editor is open (or a save is in flight) the select path
        # bails out instead of queuing a divergent send behind the draft.
        self.assertIn("if (state.mappingDraftActive) return;", select_body)
        self.assertIn("if (state.teleopPending) return;", select_body)

    def test_save_payload_appends_mapping_keys_through_one_endpoint(self):
        app = (DASHBOARD / "app.js").read_text(encoding="utf-8")
        save_teleop = app.split("async function saveTeleop(")[1].split(
            "async function ", 1
        )[0]
        self.assertIn('control_scheme: values["teleop-control-scheme"]', save_teleop)
        self.assertIn("control_bindings: fullTeleopPayloadBindings(values, mappingOverride)", save_teleop)
        self.assertIn('postCommand("/api/v1/teleop/settings"', save_teleop)
        self.assertEqual(save_teleop.count('"/api/v1/teleop/settings"'), 1)
        # Zero-arg signature preserved; the Apply path stages its draft in
        # shared state for exactly-once consumption (leak prevention).
        self.assertIn("const mappingOverride = state.pendingMappingDraft || null", save_teleop)
        workspace = save_teleop.index('workspace_scale: values["teleop-workspace-scale"]')
        frequency = save_teleop.index('teleop_frequency: values["teleop-frequency"]')
        scheme = save_teleop.index('control_scheme: values["teleop-control-scheme"]')
        bindings = save_teleop.index("control_bindings: fullTeleopPayloadBindings")
        self.assertLess(workspace, frequency)
        self.assertLess(frequency, scheme)
        self.assertLess(scheme, bindings)

    def test_draft_handlers_validate_before_posting(self):
        app = (DASHBOARD / "app.js").read_text(encoding="utf-8")
        self.assertIn("function validateMappingDraftLocal(scheme, bindings)", app)
        self.assertIn("options.control_binding_compatibility", app)
        apply = app.split("async function applyMappingDraft()")[1].split(
            "async function ", 1
        )[0]
        self.assertIn("validateMappingDraftLocal", apply)
        # The validated draft is staged for the zero-arg saveTeleop, which
        # consumes it exactly once; saveTeleop keeps its historical signature
        # so neighboring suites' wiring pins stay meaningful.
        self.assertIn("state.pendingMappingDraft = { scheme, bindings:", apply)
        self.assertIn("await saveTeleop()", apply)
        self.assertNotIn("await saveTeleop(draft)", apply)
        # The staged draft is exactly the six editor rows: no payload
        # special-casing on the Apply path.
        self.assertIn("const bindings = draftBindingsFromDom();", apply)
        # Invalid drafts return before any save: the only post call in the
        # apply path sits after the validity early-return.
        self.assertLess(apply.index("if (!valid)"), apply.index("await saveTeleop()"))

    def test_validation_fails_closed_without_rules_metadata(self):
        app = (DASHBOARD / "app.js").read_text(encoding="utf-8")
        validate = app.split("function validateMappingDraftLocal(scheme, bindings)")[1].split(
            "function ", 1
        )[0]
        # Custom with missing compat/action metadata is invalid with an
        # inline reason; presets stay valid without metadata.
        self.assertIn("mapping rules unavailable", validate)
        self.assertIn("return { valid: false, reasons }", validate)

    def test_apply_rejects_while_a_save_is_in_flight(self):
        app = (DASHBOARD / "app.js").read_text(encoding="utf-8")
        apply = app.split("async function applyMappingDraft()")[1].split(
            "async function ", 1
        )[0]
        # No silent early-return: a pending save rejects Apply with a retry
        # notice and stages nothing, so no draft can strand for a later save.
        self.assertIn("state.teleopPending", apply)
        self.assertIn("retry", apply)
        self.assertLess(apply.index("retry"), apply.index("validateMappingDraftLocal"))

    def test_row_changes_stay_in_the_draft_while_the_select_posts_once(self):
        app = (DASHBOARD / "app.js").read_text(encoding="utf-8")
        self.assertNotIn("function onDraftSchemeChange(", app)
        self.assertIn("function onDraftBindingChange(", app)
        self.assertIn("function openMappingSubpage()", app)
        self.assertIn("function discardMappingDraft()", app)
        self.assertNotIn("function onClutchChange(", app)
        # Row edits mutate only the local draft: no save, no POST.
        row_body = app.split("function onDraftBindingChange(event)")[1].split("async function ", 1)[0]
        self.assertNotIn("saveTeleop", row_body)
        self.assertNotIn("postCommand", row_body)
        # The scheme select is the only in-place scheme writer: it stages
        # exactly one update and posts once through the shared teleop save
        # with the unchanged payload keys (never opens the editor).
        self.assertIn("function onControlSchemeChange()", app)
        self.assertNotIn("function cycleControlScheme(", app)
        self.assertNotIn("function stageAndSaveScheme(", app)
        select_body = app.split("function onControlSchemeChange()")[1].split("function ", 1)[0]
        self.assertIn("state.pendingMappingDraft = { scheme: next, bindings };", select_body)
        self.assertIn("await saveTeleop();", select_body)


class ControllerMappingSnapshotMetadataTests(unittest.TestCase):
    def _teleop_options(self):
        from launcher.browser_recording_target import RecordingTargetDescription
        from launcher.launcher_settings import LauncherSettings
        from launcher.runtime_telemetry import RuntimeTelemetry
        from launcher.supervisor_snapshot import project_supervisor_observation

        observation = project_supervisor_observation(
            lifecycle={"status": "idle"},
            settings=LauncherSettings(),
            recording=RecordingTargetDescription(
                enabled=False, decision="new", dataset_name="probe"
            ),
            runtime_telemetry=RuntimeTelemetry(),
            assignment=None,
            supported_commands=set(),
            supported_reads=set(),
            profile_requires_new_dataset=False,
            validation={"status": "idle"},
            selected_dataset=None,
            dataset_library=[],
            training_snapshot=None,
            trained_runs={},
            system_health=None,
            calibration=None,
            policy_snapshot=None,
            cameras=[],
            last_error=None,
        )
        return observation["settings"]["desired"]["teleop_options"]

    def test_teleop_options_carry_draft_validation_metadata(self):
        options = self._teleop_options()
        self.assertEqual(
            list(options["control_engage_inputs"]),
            ["grip", "trigger", "face_primary", "face_secondary"],
        )
        self.assertNotIn("thumbstick_x", options["control_engage_inputs"])
        self.assertNotIn("thumbstick_y", options["control_engage_inputs"])
        for stick in _LEGACY_DIRECTION_IDS:
            self.assertNotIn(stick, options["control_engage_inputs"])
        # The dashboard stays metadata-driven for the analog-arbitration
        # list: the canonical analog action list is exposed.
        from launcher.control_bindings import CONTROL_ANALOG_ACTIONS

        self.assertEqual(
            list(options["control_analog_actions"]), list(CONTROL_ANALOG_ACTIONS)
        )
        self.assertEqual(
            list(options["control_analog_actions"]),
            ["gripper_analog", "wrist_roll_analog"],
        )
        self.assertEqual(
            options["control_binding_input_labels"]["thumbstick_x"],
            "Thumbstick Left / Right",
        )
        self.assertEqual(
            options["control_binding_input_labels"]["thumbstick_y"],
            "Thumbstick Up / Down",
        )
        for input_id, label in (
            ("grip", "Grip button"),
            ("trigger", "Trigger"),
            ("face_primary", "Face button A (primary)"),
            ("face_secondary", "Face button B (secondary)"),
        ):
            self.assertEqual(options["control_binding_input_labels"][input_id], label)
        self.assertEqual(options["control_action_labels"]["engage"], "Clutch")
        from launcher.control_bindings import (
            alternative_control_bindings,
            standard_control_bindings,
        )

        self.assertEqual(
            options["control_scheme_presets"]["Standard"], standard_control_bindings()
        )
        self.assertEqual(
            options["control_scheme_presets"]["Alternative"],
            alternative_control_bindings(),
        )

    def test_teleop_options_cover_the_six_key_model(self):
        from launcher.control_bindings import CONTROL_BINDING_COMPATIBILITY

        options = self._teleop_options()
        self.assertEqual(
            list(options["control_binding_inputs"]),
            ["grip", "trigger", "face_primary", "face_secondary", "thumbstick_y", "thumbstick_x"],
        )
        self.assertEqual(
            {key: list(value) for key, value in options["control_binding_compatibility"].items()},
            {key: list(value) for key, value in CONTROL_BINDING_COMPATIBILITY.items()},
        )
        # The removed selector's label table must not come back.
        self.assertNotIn("control_clutch_choice_labels", options)
        for scheme, bindings in options["control_scheme_presets"].items():
            self.assertEqual(
                sorted(bindings.keys()),
                ["face_primary", "face_secondary", "grip", "thumbstick_x", "thumbstick_y", "trigger"],
                scheme,
            )

    def test_grip_offers_analog_not_open_close(self):
        from launcher.control_bindings import CONTROL_BINDING_COMPATIBILITY

        options = self._teleop_options()
        # Snapshot behavior pin: grip offers None/Clutch/Gripper Analog plus
        # E1 Precision Mode — the removed Grip Open/Close actions must never
        # appear on grip.
        self.assertEqual(
            list(options["control_binding_compatibility"]["grip"]),
            ["none", "engage", "gripper_analog", "precision_toggle"],
        )
        self.assertEqual(
            list(CONTROL_BINDING_COMPATIBILITY["grip"]),
            ["none", "engage", "gripper_analog", "precision_toggle"],
        )
        for removed in ("gripper_open", "gripper_close"):
            self.assertNotIn(
                removed, options["control_binding_compatibility"]["grip"]
            )
            self.assertNotIn(removed, CONTROL_BINDING_COMPATIBILITY["grip"])
        # Source pin: the dashboard stays metadata-driven — no hard-coded
        # grip option list may reintroduce the removed digital actions.
        script = _dashboard_script()
        self.assertNotIn("CONTROL_BINDING_COMPATIBILITY", script)
        for name, source in _dashboard_sources().items():
            if name not in SCRIPT_FILES:
                continue
            for line in source.splitlines():
                stripped = line.strip()
                if stripped.startswith("grip:") or '"grip"' in line or "'grip'" in line:
                    self.assertNotIn("gripper_open", line, f"{name}: {line}")
                    self.assertNotIn("gripper_close", line, f"{name}: {line}")

DRAFT_LIFECYCLE_HARNESS = r'''
const BINDING_ORDER = __BINDING_ORDER__;
const posts = [];
const registry = new Map();
const documentListeners = new Map();
const teleopPanel = { contains: (target) => typeof target?.id === "string" && target.id.startsWith("teleop-") };
class FakeElement {
  constructor(id, tag = "DIV", type = "") {
    this.id = id; this.tagName = tag; this.type = type;
    this._value = "";
    this.checked = false; this.disabled = false; this.hidden = false;
    this.textContent = ""; this.dataset = {}; this.options = [];
    this.listeners = {}; this.classList = { toggle() {}, add() {}, remove() {} };
    // Real <select> option semantics (the physical clutch-switch defect hid
    // behind a stub that accepted any assignment): assigning a value with no
    // matching <option> drops the selection to "", and reading an empty
    // single-select falls back to its first option (the "none" reset that
    // wiped mappings in a real browser). With no options yet (harness
    // seeding before app.js builds any list) any value is accepted.
    Object.defineProperty(this, "value", {
      get: () => {
        if (this.tagName === "SELECT" && this._value === "" && this.options.length) {
          return String(this.options[0].value);
        }
        return this._value;
      },
      set: (next) => {
        const text = next === undefined || next === null ? "" : String(next);
        if (text !== "" && this.tagName === "SELECT" && this.options.length
            && !this.options.some((option) => String(option.value) === text)) {
          this._value = "";
          return;
        }
        this._value = text;
      },
      configurable: true,
    });
    this._value = "";
  }
  addEventListener(type, fn) { (this.listeners[type] ??= []).push(fn); }
  dispatchEvent(event) {
    for (const fn of documentListeners.get(event.type) ?? []) fn.call(document, event);
    for (const fn of this.listeners[event.type] ?? []) fn.call(this, event);
    return true;
  }
  matches(selector) { return selector.split(",").map((item) => item.trim()).includes(this.tagName.toLowerCase()) || selector.includes(this.tagName.toLowerCase()); }
  setAttribute() {} removeAttribute() {} closest() { return null; }
  replaceChildren(...items) { this.options = []; for (const item of items) this.append(item); }
  append(...items) { for (const item of items) { if (item?.tagName === "OPTION") this.options.push(item); } }
  remove() {} click() {}
}
function byId(id) { if (!registry.has(id)) registry.set(id, new FakeElement(id)); return registry.get(id); }
globalThis.document = {
  getElementById: byId,
  addEventListener(type, fn) { (documentListeners.get(type) ?? documentListeners.set(type, []).get(type)).push(fn); },
  createElement: (tag) => new FakeElement("", String(tag).toUpperCase()),
  createTextNode: (value) => ({ textContent: value }),
  querySelector: (selector) => selector === "#control-panel > details.panel" ? teleopPanel : null,
  querySelectorAll: () => [],
  body: new FakeElement("body"), title: "",
};
globalThis.window = {
  addEventListener() {}, confirm: () => true, open: () => null,
  clearTimeout() {}, setTimeout() { return 0; },
};
// Stub-fidelity probe: the upgraded FakeElement must emulate a real browser
// <select> (stale-list assignments drop to "", empty reads fall back to the
// first option). The old lenient stub accepted anything and masked the
// physical clutch-switch wipe.
{
  const probe = byId("teleop-probe-select"); probe.tagName = "SELECT";
  probe.replaceChildren();
  for (const action of ["engage"]) {
    const option = document.createElement("option");
    option.value = action; option.textContent = action; probe.append(option);
  }
  probe.value = "none"; // no such option in the fresh list: must drop
  if (probe._value !== "") { console.log("MAPPING-DRAFT FAIL stub accepts a stale-list assignment"); process.exit(1); }
  if (probe.value !== "engage") { console.log("MAPPING-DRAFT FAIL stub misses the first-option fallback"); process.exit(1); }
  registry.delete("teleop-probe-select");
}
// Canonical editor universe: six rows (grip, trigger, A/X, B/Y, two
// thumbstick axes) under the production compatibility table (axes never
// engage; exactly the four eligible rows do). Row lists start as the union
// of every action so legacy seeds stick, exactly like a DOM built under an
// older table; the product rebuilds them strictly on open/refresh.
// Production labels throughout: input labels name the rows, action labels
// name the reasons and warnings (never raw ids).
const STANDARD = { grip: "engage", trigger: "gripper_analog", face_primary: "none", face_secondary: "none", thumbstick_y: "none", thumbstick_x: "wrist_roll_analog" };
const ALL_ACTIONS = ["none", "engage", "gripper_analog", "gripper_open", "gripper_close", "wrist_roll_analog", "wrist_roll_left", "wrist_roll_right"];
const COMPAT = {
  grip: ["none", "engage", "gripper_analog"],
  trigger: ["none", "engage", "gripper_analog"],
  face_primary: ["none", "engage", "gripper_open", "gripper_close", "wrist_roll_left", "wrist_roll_right"],
  face_secondary: ["none", "engage", "gripper_open", "gripper_close", "wrist_roll_left", "wrist_roll_right"],
  thumbstick_y: ["none", "gripper_analog", "wrist_roll_analog"],
  thumbstick_x: ["none", "gripper_analog", "wrist_roll_analog"],
};
const ANALOG_ACTIONS = ["gripper_analog", "wrist_roll_analog"];
const ACTION_LABELS = { none: "None (no action)", engage: "Clutch", gripper_analog: "Gripper (analog)", gripper_open: "Gripper open (digital)", gripper_close: "Gripper close (digital)", wrist_roll_analog: "Wrist roll (analog)", wrist_roll_left: "Wrist roll left (digital)", wrist_roll_right: "Wrist roll right (digital)" };
const INPUT_LABELS = { grip: "Grip button", trigger: "Trigger", face_primary: "Face button A (primary)", face_secondary: "Face button B (secondary)", thumbstick_y: "Thumbstick Up / Down", thumbstick_x: "Thumbstick Left / Right" };
function seedSelect(id, value) { const el = byId(id); el.tagName = "SELECT"; el.type = "select-one"; el.value = value; }
function buildRowOptions(id, values) {
  const el = byId(id);
  el.replaceChildren();
  for (const action of values) {
    const option = document.createElement("option");
    option.value = action; option.textContent = action; el.append(option);
  }
}
seedSelect("teleop-workspace-scale", "1:1 (Normal)");
seedSelect("teleop-gripper-trigger", "Press Trigger to Open");
seedSelect("teleop-motion-smoothing", "Balanced");
seedSelect("teleop-gripper-speed", "Normal");
seedSelect("teleop-natural-wrist-arc", "Off");
// Shared Movement Clamps select: a fixed High mode offering the canonical
// order, so unrelated saves post it verbatim for BOTH backend fields.
seedSelect("teleop-movement-clamps", "High");
buildRowOptions("teleop-movement-clamps", ["Off", "Low", "Medium", "High", "Custom"]);
byId("teleop-joint-custom-deg").value = "10";
byId("teleop-end-effector-custom-cm").value = "100";
byId("teleop-frequency").value = "30";
// Single main-page scheme control: the Control Scheme select (scheme
// selection never enters the draft DOM).
seedSelect("teleop-control-scheme", "Custom");
buildRowOptions("teleop-control-scheme", ["Standard", "Alternative", "Custom"]);
for (const input of BINDING_ORDER) seedSelect(`teleop-binding-${input}`, STANDARD[input]);
// Union option lists (see above); there is no clutch selector: clutch is an
// ordinary action on the eligible rows.
for (const input of BINDING_ORDER) buildRowOptions(`teleop-binding-${input}`, ALL_ACTIONS);
byId("teleop-controls-main").hidden = false;
byId("teleop-mapping-subpage").hidden = true;
byId("teleop-control-bindings").hidden = true;
byId("teleop-status").textContent = "";
byId("teleop-control-mapping-status").textContent = "";
byId("teleop-mapping-notice").textContent = "";
globalThis.fetch = async (url, options = {}) => {
  if ((options.method || "GET").toUpperCase() === "POST") {
    posts.push({ url: String(url), body: JSON.parse(String(options.body || "{}")) });
    return { ok: true, status: 202, json: async () => ({ status: "accepted" }) };
  }
  throw new Error("poll intentionally offline in this DOM harness");
};
const core = await import("./dashboard_core.js");
const { guard } = await import("./edit_guard.js");
await import("./app.js");
const fail = (message) => { console.log(`MAPPING-DRAFT FAIL ${message}`); process.exit(1); };
const drain = async (turns = 25) => { for (let turn = 0; turn < turns; turn += 1) await Promise.resolve(); };
// The import-time refresh() fails its poll and disables controls; the draft
// starts from an enabled, snapshot-seeded baseline instead.
await drain();
core.state.serverStatus = "idle";
core.state.revision = 1;
core.state.teleopOptions = {
  control_scheme: ["Standard", "Alternative", "Custom"],
  control_scheme_labels: { Standard: "Standard", Alternative: "Alternative", Custom: "Custom" },
  control_binding_actions: ["none", "engage", "gripper_analog", "gripper_open", "gripper_close", "wrist_roll_analog", "wrist_roll_left", "wrist_roll_right"],
  control_action_labels: { ...ACTION_LABELS },
  control_binding_input_labels: { ...INPUT_LABELS },
  control_binding_compatibility: COMPAT,
  control_analog_actions: ANALOG_ACTIONS,
  control_scheme_presets: {
    Standard: { ...STANDARD },
    Alternative: { grip: "engage", trigger: "none", face_primary: "gripper_close", face_secondary: "gripper_open", thumbstick_y: "none", thumbstick_x: "wrist_roll_analog" },
  },
};
core.state.appliedMapping = { scheme: "Custom", bindings: { ...STANDARD } };
core.state.mappingDraftActive = false;
for (const el of registry.values()) el.disabled = false;
byId("teleop-controls-main").hidden = false;
byId("teleop-mapping-subpage").hidden = true;
const click = async (id) => {
  const before = posts.length;
  byId(id).dispatchEvent({ type: "click", target: byId(id), isTrusted: true });
  await drain();
  return posts.length - before;
};
const change = async (id, value) => {
  const before = posts.length;
  const el = byId(id);
  el.value = value;
  el.dispatchEvent({ type: "change", target: el, isTrusted: true });
  await drain();
  return posts.length - before;
};
const draftBindings = () => Object.fromEntries(BINDING_ORDER.map((input) => [input, byId(`teleop-binding-${input}`).value]));
const expectDraft = (expected, where) => {
  const after = draftBindings();
  for (const input of BINDING_ORDER) {
    if (after[input] !== expected[input]) fail(`${where}: ${input}=${after[input]}, expected ${expected[input]}`);
  }
};
const labelHasClutchSuffix = (input) => byId(`teleop-binding-${input}-label`).textContent.includes("Clutch");
const mappingStatus = () => byId("teleop-control-mapping-status").textContent;
const mappingNotice = () => byId("teleop-mapping-notice").textContent;
// 0: a binding change outside the draft posts nothing and enters nothing
// (scheme selection lives on the main-page Control Scheme select and never
// enters the draft DOM).
{
  const delta = await change("teleop-binding-face_primary", "gripper_close");
  if (delta !== 0) fail(`binding change outside the draft posted ${delta}`);
  if (byId("teleop-mapping-subpage").hidden !== true) fail("binding change opened the mapping sub-page");
  if (byId("teleop-controls-main").hidden !== false) fail("binding change hid the main page");
  if (core.state.mappingDraftActive !== false) fail("binding change entered draft mode");
  byId("teleop-binding-face_primary").value = STANDARD.face_primary;
}
// 0b: opening while the applied scheme is not Custom refuses outright
// (Custom-only editor): no POST, no draft, pages untouched.
{
  core.state.appliedMapping = { scheme: "Standard", bindings: { ...STANDARD } };
  const delta = await click("teleop-mapping-open");
  if (delta !== 0) fail(`non-Custom open posted ${delta}`);
  if (byId("teleop-mapping-subpage").hidden !== true) fail("non-Custom open showed the sub-page");
  if (byId("teleop-controls-main").hidden !== false) fail("non-Custom open hid the main page");
  if (core.state.mappingDraftActive !== false) fail("non-Custom open entered draft mode");
  core.state.appliedMapping = { scheme: "Custom", bindings: { ...STANDARD } };
}
// 1: opening the sub-page copies applied state into the draft VERBATIM; no
// POST, no sanitize, no notice. Every row offers its full compat list
// (eligible rows offer engage, axes do not); only the holder row carries
// the Clutch suffix; no row is locked. A pristine draft is quiet.
{
  const delta = await click("teleop-mapping-open");
  if (delta !== 0) fail(`open posted ${delta}`);
  if (byId("teleop-mapping-subpage").hidden !== false) fail("sub-page did not open");
  if (byId("teleop-controls-main").hidden !== true) fail("main page did not hide");
  if (core.state.mappingDraftActive !== true) fail("draft flag not set");
  expectDraft(STANDARD, "open seed");
  for (const [input, actions] of Object.entries(COMPAT)) {
    const seen = byId(`teleop-binding-${input}`).options.map((option) => String(option.value));
    for (const action of actions) {
      if (!seen.includes(action)) fail(`open row ${input} misses ${action}: [${seen}]`);
    }
    if (seen.length !== actions.length) fail(`open row ${input} has [${seen}], expected [${actions}]`);
  }
  if (byId("teleop-binding-trigger").options.every((option) => String(option.value) !== "engage")) {
    fail("eligible trigger row does not offer engage");
  }
  if (byId("teleop-binding-thumbstick_x").options.some((option) => String(option.value) === "engage")) {
    fail("axis row offers engage");
  }
  if (byId("teleop-binding-grip-label").textContent !== "Grip button — Clutch") {
    fail(`holder suffix wrong: ${byId("teleop-binding-grip-label").textContent}`);
  }
  for (const input of BINDING_ORDER) {
    if (input === "grip") continue;
    if (labelHasClutchSuffix(input)) fail(`non-holder ${input} carries the Clutch suffix`);
    if (byId(`teleop-binding-${input}`).disabled !== false) fail(`row ${input} locked`);
  }
  if (byId("teleop-binding-grip").disabled !== false) fail("holder row locked");
  if (byId("teleop-mapping-apply").disabled !== false) fail("Apply disabled for a pristine draft");
  if (mappingStatus() !== "No unsaved changes") fail(`pristine status wrong: ${mappingStatus()}`);
  if (mappingNotice() !== "") fail(`pristine notice wrong: ${mappingNotice()}`);
}
// 1b: while the editor is open the staged select path stays out: a scheme
// select change posts nothing, enters nothing new, and leaves the draft
// verbatim.
{
  if (await change("teleop-control-scheme", "Standard") !== 0) fail("scheme change inside the draft posted");
  byId("teleop-control-scheme").value = "Custom";
  expectDraft(STANDARD, "scheme-change-inside-draft seed");
  if (core.state.mappingDraftActive !== true) fail("scheme change left the draft");
  if (byId("teleop-mapping-subpage").hidden !== false) fail("scheme change closed the sub-page");
  if (byId("teleop-controls-main").hidden !== true) fail("scheme change showed the main page");
  if (byId("teleop-control-bindings").hidden !== false) fail("Custom editor hidden for the Custom draft");
  if (mappingNotice() !== "") fail(`scheme-change notice wrong: ${mappingNotice()}`);
  if (mappingStatus() !== "No unsaved changes") fail(`scheme-change status wrong: ${mappingStatus()}`);
  if (byId("teleop-mapping-apply").disabled !== false) fail("Apply disabled for the pristine Custom draft");
}
// 2: draft row edits mutate ONLY the edited row and post nothing; the
// clutch is preserved and the draft turns dirty (amber prompt, no warning).
{
  if (await change("teleop-binding-face_primary", "gripper_close") !== 0) fail("row edit posted");
  expectDraft({ ...STANDARD, face_primary: "gripper_close" }, "single-row edit");
  if (await change("teleop-binding-trigger", "none") !== 0) fail("row edit posted");
  expectDraft({ grip: "engage", trigger: "none", face_primary: "gripper_close", face_secondary: "none", thumbstick_y: "none", thumbstick_x: "wrist_roll_analog" }, "second row edit");
  if (byId("teleop-binding-grip").value !== "engage") fail("clutch disappeared while editing other rows");
  if (byId("teleop-binding-grip-label").textContent !== "Grip button — Clutch") fail("holder suffix lost while editing other rows");
  if (mappingStatus() !== "Unsaved changes — Apply to save") fail(`dirty status wrong: ${mappingStatus()}`);
  if (mappingNotice() !== "") fail(`unexpected warning: ${mappingNotice()}`);
  if (byId("teleop-mapping-apply").disabled !== false) fail("Apply disabled for a dirty-valid draft");
}
// 3: NON-DESTRUCTIVE walk. Setting a second row to engage keeps the
// previous holder: every other key stays byte-identical, zero POSTs, and
// the draft reports the two-Clutch block (Apply disabled) instead of
// transferring anything.
{
  if (await change("teleop-binding-face_secondary", "gripper_open") !== 0) fail("seed edit posted");
  const SEED = { grip: "engage", trigger: "none", face_primary: "gripper_close", face_secondary: "gripper_open", thumbstick_y: "none", thumbstick_x: "wrist_roll_analog" };
  expectDraft(SEED, "walk seed");
  if (mappingStatus() !== "Unsaved changes — Apply to save") fail(`seed status wrong: ${mappingStatus()}`);
  if (mappingNotice() !== "") fail(`seed notice wrong: ${mappingNotice()}`);
  if (await change("teleop-binding-trigger", "engage") !== 0) fail("second engage posted");
  expectDraft({ ...SEED, trigger: "engage" }, "two-clutch draft");
  if (byId("teleop-binding-grip").value !== "engage") fail("previous holder was cleared (auto-transfer)");
  if (mappingStatus() !== "Clutch is assigned to multiple controls") {
    fail(`two-clutch status wrong: ${mappingStatus()}`);
  }
  if (byId("teleop-mapping-apply").disabled !== true) fail("Apply stayed enabled for a two-clutch draft");
  if (mappingNotice() !== "") fail(`unexpected warning alongside the block: ${mappingNotice()}`);
  if (byId("teleop-binding-grip-label").textContent !== "Grip button — Clutch") {
    fail(`first holder suffix: ${byId("teleop-binding-grip-label").textContent}`);
  }
  if (labelHasClutchSuffix("trigger")) fail("second holder carries the Clutch suffix");
  const before = posts.length;
  if (await click("teleop-mapping-apply") !== 0 || posts.length - before !== 0) fail("two-clutch Apply posted");
  if (core.state.mappingDraftActive !== true) fail("invalid Apply left the editor");
}
// 4: repairing through the rows alone (previous holder to none) restores a
// valid dirty draft; the suffix follows the single holder.
{
  if (await change("teleop-binding-grip", "none") !== 0) fail("repair edit posted");
  expectDraft({ grip: "none", trigger: "engage", face_primary: "gripper_close", face_secondary: "gripper_open", thumbstick_y: "none", thumbstick_x: "wrist_roll_analog" }, "repaired draft");
  if (byId("teleop-binding-trigger-label").textContent !== "Trigger — Clutch") {
    fail(`new holder suffix: ${byId("teleop-binding-trigger-label").textContent}`);
  }
  if (labelHasClutchSuffix("grip")) fail("stale holder kept the Clutch suffix");
  if (mappingStatus() !== "Unsaved changes — Apply to save") fail(`repaired status wrong: ${mappingStatus()}`);
  if (byId("teleop-mapping-apply").disabled !== false) fail("Apply stayed disabled for the repaired draft");
}
// 5: cycling the holder row away from engage leaves a zero-clutch draft:
// invalid with the human-readable reason, Apply disabled, Apply posts
// nothing. No row is ever locked, so the draft recovers through the rows.
{
  const before = posts.length;
  if (await change("teleop-binding-trigger", "none") !== 0) fail("cycle-away edit posted");
  expectDraft({ grip: "none", trigger: "none", face_primary: "gripper_close", face_secondary: "gripper_open", thumbstick_y: "none", thumbstick_x: "wrist_roll_analog" }, "cycle away");
  if (mappingStatus() !== "Choose one Clutch before applying") fail(`zero-clutch status wrong: ${mappingStatus()}`);
  if (byId("teleop-mapping-apply").disabled !== true) fail("Apply stayed enabled for a zero-clutch draft");
  if (await click("teleop-mapping-apply") !== 0 || posts.length - before !== 0) fail("zero-clutch Apply posted");
  for (const input of BINDING_ORDER) {
    if (byId(`teleop-binding-${input}`).disabled !== false) fail(`row ${input} locked in an invalid draft`);
    if (labelHasClutchSuffix(input)) fail(`zero-clutch draft still shows a Clutch suffix on ${input}`);
  }
}
// 6: a duplicate non-Clutch action warns without blocking: Apply stays
// enabled and sends exactly once with exactly the six keys.
{
  if (await change("teleop-binding-face_secondary", "gripper_close") !== 0) fail("duplicate edit posted");
  expectDraft({ grip: "none", trigger: "none", face_primary: "gripper_close", face_secondary: "gripper_close", thumbstick_y: "none", thumbstick_x: "wrist_roll_analog" }, "duplicate draft");
  if (mappingNotice() !== "Warning: Gripper close (digital) is mapped to multiple controls") {
    fail(`duplicate warning wrong: ${mappingNotice()}`);
  }
  if (mappingStatus() !== "Choose one Clutch before applying") fail(`blocked status wrong: ${mappingStatus()}`);
  if (await change("teleop-binding-grip", "engage") !== 0) fail("clutch repair posted");
  if (mappingNotice() !== "Warning: Gripper close (digital) is mapped to multiple controls") {
    fail(`duplicate warning wrong after repair: ${mappingNotice()}`);
  }
  if (mappingStatus() !== "Unsaved changes — Apply to save") fail(`dirty status wrong: ${mappingStatus()}`);
  if (byId("teleop-mapping-apply").disabled !== false) fail("Apply disabled alongside a mere warning");
  expectDraft({ grip: "engage", trigger: "none", face_primary: "gripper_close", face_secondary: "gripper_close", thumbstick_y: "none", thumbstick_x: "wrist_roll_analog" }, "warned valid draft");
  if (mappingNotice() !== "Warning: Gripper close (digital) is mapped to multiple controls") {
    fail(`warning wrong for the warned draft: ${mappingNotice()}`);
  }
  if (mappingStatus() !== "Unsaved changes — Apply to save") fail(`status wrong for the warned draft: ${mappingStatus()}`);
  const before = posts.length;
  const applyDelta = await click("teleop-mapping-apply");
  if (posts.length - before !== 1 || applyDelta !== 1) fail(`warned Apply posted ${posts.length - before}, expected exactly one`);
  const payload = posts.at(-1).body.payload;
  if (posts.at(-1).url !== "/api/v1/teleop/settings") fail(`Apply posted to ${posts.at(-1).url}`);
  if (payload?.control_scheme !== "Custom") fail(`Apply scheme wrong: ${JSON.stringify(payload)}`);
  const postedKeys = Object.keys(payload?.control_bindings || {}).sort();
  if (JSON.stringify(postedKeys) !== JSON.stringify([...BINDING_ORDER].sort())) {
    fail(`Apply keys wrong: ${JSON.stringify(postedKeys)}`);
  }
  const VALID = { grip: "engage", trigger: "none", face_primary: "gripper_close", face_secondary: "gripper_close", thumbstick_y: "none", thumbstick_x: "wrist_roll_analog" };
  for (const input of BINDING_ORDER) {
    if (payload?.control_bindings?.[input] !== VALID[input]) fail(`Apply binding ${input} wrong: ${JSON.stringify(payload?.control_bindings)}`);
  }
}
// 7: mixed analog+button warnings; complementary digital pairs stay silent.
// Two warnings collapse to first + count; Apply stays enabled throughout.
{
  if (await change("teleop-binding-trigger", "gripper_analog") !== 0) fail("mix edit posted");
  if (mappingNotice() !== "Warning: Gripper close (digital) is mapped to multiple controls (+1 more)") {
    fail(`collapsed warnings wrong: ${mappingNotice()}`);
  }
  if (mappingStatus() !== "Unsaved changes — Apply to save") fail(`mixed status wrong: ${mappingStatus()}`);
  if (byId("teleop-mapping-apply").disabled !== false) fail("Apply disabled alongside mixed warnings");
  if (await change("teleop-binding-trigger", "none") !== 0) fail("mix clear posted");
  if (mappingNotice() !== "Warning: Gripper close (digital) is mapped to multiple controls") {
    fail(`single warning wrong: ${mappingNotice()}`);
  }
  if (await change("teleop-binding-face_primary", "gripper_open") !== 0) fail("complement edit posted");
  if (mappingNotice() !== "") fail(`complementary Open+Close pair warns: ${mappingNotice()}`);
  if (mappingStatus() !== "Unsaved changes — Apply to save") fail(`complement status wrong: ${mappingStatus()}`);
  if (await change("teleop-binding-face_primary", "wrist_roll_left") !== 0) fail("roll mix edit posted");
  if (mappingNotice() !== "Warning: Wrist Roll has both analog and button controls") {
    fail(`roll mix warning wrong: ${mappingNotice()}`);
  }
  if (byId("teleop-mapping-apply").disabled !== false) fail("Apply disabled alongside the roll warning");
  if (await change("teleop-binding-thumbstick_x", "none") !== 0) fail("roll clear posted");
  if (mappingNotice() !== "") fail(`warning did not clear: ${mappingNotice()}`);
  if (await change("teleop-binding-face_secondary", "wrist_roll_right") !== 0) fail("roll pair edit posted");
  if (mappingNotice() !== "") fail(`complementary Roll Left+Right pair warns: ${mappingNotice()}`);
  if (mappingStatus() !== "Unsaved changes — Apply to save") fail(`pair status wrong: ${mappingStatus()}`);
  if (byId("teleop-mapping-apply").disabled !== false) fail("Apply disabled for the complementary pair");
}
// 8: Back discards the draft and re-renders from applied state; no POST.
{
  const delta = await click("teleop-mapping-back");
  if (delta !== 0) fail(`back posted ${delta}`);
  if (byId("teleop-mapping-subpage").hidden !== true) fail("sub-page did not close on Back");
  if (byId("teleop-controls-main").hidden !== false) fail("main page did not return on Back");
  expectDraft(STANDARD, "back discard");
  if (core.state.mappingDraftActive !== false) fail("back left draft mode active");
}
// 9: reopening a pristine draft is quiet again.
{
  if (await click("teleop-mapping-open") !== 0) fail("reopen posted");
  expectDraft(STANDARD, "reopen seed");
  if (mappingStatus() !== "No unsaved changes") fail(`reopen status wrong: ${mappingStatus()}`);
  if (mappingNotice() !== "") fail(`reopen notice wrong: ${mappingNotice()}`);
}
// 10: non-mapping auto-save never picks up hidden draft values: the applied
// Standard truth (six keys) rides along untouched.
{
  if (await change("teleop-binding-face_primary", "gripper_close") !== 0) fail("leak draft edit posted");
  const draft = draftBindings();
  if (draft.face_primary === STANDARD.face_primary) fail("draft was unexpectedly clean for the leak probe");
  const before = posts.length;
  const el = byId("teleop-workspace-scale");
  el.value = "2:1 (Far)";
  el.dispatchEvent({ type: "change", target: el, isTrusted: true });
  await drain();
  if (posts.length - before !== 1) fail(`non-mapping save posted ${posts.length - before}, expected one`);
  const payload = posts.at(-1).body.payload;
  const postedKeys = Object.keys(payload?.control_bindings || {}).sort();
  if (JSON.stringify(postedKeys) !== JSON.stringify([...BINDING_ORDER].sort())) {
    fail(`leak payload keys wrong: ${JSON.stringify(postedKeys)}`);
  }
  for (const input of BINDING_ORDER) {
    if (payload?.control_bindings?.[input] !== STANDARD[input]) fail(`leak: draft ${input}=${draft[input]} reached the backend (got ${payload?.control_bindings?.[input]})`);
  }
  if (payload?.control_scheme !== "Custom") fail(`leak: non-applied scheme reached the backend: ${payload?.control_scheme}`);
  if (await click("teleop-mapping-back") !== 0) fail("leak back posted");
}
// 11: a confirmed Apply briefly reports "Mapping applied" and closes the
// editor; reopening re-seeds verbatim from the adopted map and is quiet.
// (Custom-only editor: no scheme switch exists; the draft is Custom by
// construction.)
{
  if (await click("teleop-mapping-open") !== 0) fail("apply-sequence open posted");
  if (await change("teleop-binding-face_primary", "gripper_close") !== 0) fail("apply-sequence edit posted");
  if (await change("teleop-binding-face_secondary", "gripper_open") !== 0) fail("apply-sequence edit posted");
  const VALID_CUSTOM = { grip: "engage", trigger: "gripper_analog", face_primary: "gripper_close", face_secondary: "gripper_open", thumbstick_y: "none", thumbstick_x: "wrist_roll_analog" };
  expectDraft(VALID_CUSTOM, "apply-sequence draft");
  if (mappingStatus() !== "Unsaved changes — Apply to save") fail(`pre-Apply status wrong: ${mappingStatus()}`);
  if (mappingNotice() !== "Warning: Gripper has both analog and button controls") {
    fail(`pre-Apply notice wrong: ${mappingNotice()}`);
  }
  if (byId("teleop-mapping-apply").disabled !== false) fail("Apply disabled for the pre-Apply draft");
  const before = posts.length;
  if (await click("teleop-mapping-apply") !== 1 || posts.length - before !== 1) {
    fail(`Apply posted ${posts.length - before}, expected exactly one`);
  }
  if (mappingStatus() !== "Saving mapping…") fail(`post-Apply status wrong: ${mappingStatus()}`);
  // Drive the authoritative confirm exactly like renderSnapshot does: the
  // pending group confirms against its submitted values on a newer
  // revision, then the confirmed callbacks run (atomic accept + flash).
  const pending = guard.groupFor(byId("teleop-workspace-scale"));
  if (!pending) fail("Apply left no pending teleop save");
  const confirmed = guard.confirmPendingGroup({ ...pending.submittedValues }, pending.submitRevision + 1);
  if (confirmed.confirmedGroups.length !== 1) fail(`confirm settled ${confirmed.confirmedGroups.length} groups, expected one`);
  for (const group of confirmed.confirmedGroups) {
    if (typeof group.onConfirmed === "function") group.onConfirmed();
  }
  if (core.state.mappingDraftActive !== false) fail("confirm did not close the editor");
  if (byId("teleop-mapping-subpage").hidden !== true) fail("confirm did not hide the sub-page");
  if (byId("teleop-controls-main").hidden !== false) fail("confirm did not return the main page");
  if (mappingStatus() !== "Mapping applied") fail(`applied flash wrong: ${mappingStatus()}`);
  if (mappingNotice() !== "") fail(`applied notice wrong: ${mappingNotice()}`);
  // The next snapshot adopts the confirmed map (renderControlMapping copies
  // settings into state.appliedMapping); reopening then re-seeds verbatim
  // from the adopted map, clears the flash, and is quiet.
  core.state.appliedMapping = { scheme: "Custom", bindings: { ...VALID_CUSTOM } };
  if (await click("teleop-mapping-open") !== 0) fail("post-apply reopen posted");
  expectDraft(VALID_CUSTOM, "post-apply reopen seed");
  if (mappingStatus() !== "No unsaved changes") fail(`post-apply reopen status wrong: ${mappingStatus()}`);
  if (mappingNotice() !== "Warning: Gripper has both analog and button controls") {
    fail(`post-apply reopen notice wrong: ${mappingNotice()}`);
  }
  if (await click("teleop-mapping-back") !== 0) fail("post-apply back posted");
}
console.log(`MAPPING-DRAFT PASS posts=${posts.length} draft=local nondestructive walk=two-clutch-blocked zero-clutch=blocked dupe=warned-once mixed=warned pairs=silent back=discard applied=flash leak=none custom-gated select-guarded`);
'''
MAPPING_EDGE_HARNESS = r'''
const BINDING_ORDER = __BINDING_ORDER__;
const posts = [];
const registry = new Map();
const documentListeners = new Map();
const teleopPanel = { contains: (target) => typeof target?.id === "string" && target.id.startsWith("teleop-") };
class FakeElement {
  constructor(id, tag = "DIV", type = "") {
    this.id = id; this.tagName = tag; this.type = type;
    this._value = "";
    this.checked = false; this.disabled = false; this.hidden = false;
    this.textContent = ""; this.dataset = {}; this.options = [];
    this.listeners = {}; this.classList = { toggle() {}, add() {}, remove() {} };
    // Real <select> option semantics (see the lifecycle harness): stale-list
    // assignments drop to "", empty reads fall back to the first option.
    Object.defineProperty(this, "value", {
      get: () => {
        if (this.tagName === "SELECT" && this._value === "" && this.options.length) {
          return String(this.options[0].value);
        }
        return this._value;
      },
      set: (next) => {
        const text = next === undefined || next === null ? "" : String(next);
        if (text !== "" && this.tagName === "SELECT" && this.options.length
            && !this.options.some((option) => String(option.value) === text)) {
          this._value = "";
          return;
        }
        this._value = text;
      },
      configurable: true,
    });
    this._value = "";
  }
  addEventListener(type, fn) { (this.listeners[type] ??= []).push(fn); }
  dispatchEvent(event) {
    for (const fn of documentListeners.get(event.type) ?? []) fn.call(document, event);
    for (const fn of this.listeners[event.type] ?? []) fn.call(this, event);
    return true;
  }
  matches(selector) { return selector.split(",").map((item) => item.trim()).includes(this.tagName.toLowerCase()) || selector.includes(this.tagName.toLowerCase()); }
  setAttribute() {} removeAttribute() {} closest() { return null; }
  replaceChildren(...items) { this.options = []; for (const item of items) this.append(item); }
  append(...items) { for (const item of items) { if (item?.tagName === "OPTION") this.options.push(item); } }
  remove() {} click() {}
}
function byId(id) { if (!registry.has(id)) registry.set(id, new FakeElement(id)); return registry.get(id); }
globalThis.document = {
  getElementById: byId,
  addEventListener(type, fn) { (documentListeners.get(type) ?? documentListeners.set(type, []).get(type)).push(fn); },
  createElement: (tag) => new FakeElement("", String(tag).toUpperCase()),
  createTextNode: (value) => ({ textContent: value }),
  querySelector: (selector) => selector === "#control-panel > details.panel" ? teleopPanel : null,
  querySelectorAll: () => [],
  body: new FakeElement("body"), title: "",
};
globalThis.window = {
  addEventListener() {}, confirm: () => true, open: () => null,
  clearTimeout() {}, setTimeout() { return 0; },
};
// Six editor rows under the production compatibility table (axes never
// engage; exactly the four eligible rows do); applied/preset maps stay six
// keys so the analog axes are exercised end to end. Production labels
// throughout (reasons and warnings never carry raw ids).
const STANDARD = { grip: "engage", trigger: "gripper_analog", face_primary: "none", face_secondary: "none", thumbstick_y: "none", thumbstick_x: "wrist_roll_analog" };
const ALL_ACTIONS = ["none", "engage", "gripper_analog", "gripper_open", "gripper_close", "wrist_roll_analog", "wrist_roll_left", "wrist_roll_right"];
const COMPAT = {
  grip: ["none", "engage", "gripper_analog"],
  trigger: ["none", "engage", "gripper_analog"],
  face_primary: ["none", "engage", "gripper_open", "gripper_close", "wrist_roll_left", "wrist_roll_right"],
  face_secondary: ["none", "engage", "gripper_open", "gripper_close", "wrist_roll_left", "wrist_roll_right"],
  thumbstick_y: ["none", "gripper_analog", "wrist_roll_analog"],
  thumbstick_x: ["none", "gripper_analog", "wrist_roll_analog"],
};
const FULL_OPTIONS = {
  control_scheme: ["Standard", "Alternative", "Custom"],
  control_scheme_labels: { Standard: "Standard", Alternative: "Alternative", Custom: "Custom" },
  control_binding_actions: ["none", "engage", "gripper_analog", "gripper_open", "gripper_close", "wrist_roll_analog", "wrist_roll_left", "wrist_roll_right"],
  control_action_labels: { none: "None (no action)", engage: "Clutch", gripper_analog: "Gripper (analog)", gripper_open: "Gripper open (digital)", gripper_close: "Gripper close (digital)", wrist_roll_analog: "Wrist roll (analog)", wrist_roll_left: "Wrist roll left (digital)", wrist_roll_right: "Wrist roll right (digital)" },
  control_binding_input_labels: { grip: "Grip button", trigger: "Trigger", face_primary: "Face button A (primary)", face_secondary: "Face button B (secondary)", thumbstick_y: "Thumbstick Up / Down", thumbstick_x: "Thumbstick Left / Right" },
  control_binding_compatibility: COMPAT,
  control_analog_actions: ["gripper_analog", "wrist_roll_analog"],
  control_scheme_presets: {
    Standard: { ...STANDARD },
    Alternative: { grip: "engage", trigger: "none", face_primary: "gripper_close", face_secondary: "gripper_open", thumbstick_y: "none", thumbstick_x: "wrist_roll_analog" },
  },
};
function seedSelect(id, value) { const el = byId(id); el.tagName = "SELECT"; el.type = "select-one"; el.value = value; }
function buildRowOptions(id, values) {
  const el = byId(id);
  el.replaceChildren();
  for (const action of values) {
    const option = document.createElement("option");
    option.value = action; option.textContent = action; el.append(option);
  }
}
seedSelect("teleop-workspace-scale", "1:1 (Normal)");
seedSelect("teleop-gripper-trigger", "Press Trigger to Open");
seedSelect("teleop-motion-smoothing", "Balanced");
seedSelect("teleop-gripper-speed", "Normal");
seedSelect("teleop-natural-wrist-arc", "Off");
// Shared Movement Clamps select: a fixed High mode offering the canonical
// order, so unrelated saves post it verbatim for BOTH backend fields.
seedSelect("teleop-movement-clamps", "High");
buildRowOptions("teleop-movement-clamps", ["Off", "Low", "Medium", "High", "Custom"]);
byId("teleop-joint-custom-deg").value = "10";
byId("teleop-end-effector-custom-cm").value = "100";
byId("teleop-frequency").value = "30";
// Single main-page scheme control: the Control Scheme select (scheme
// selection never enters the draft DOM).
seedSelect("teleop-control-scheme", "Custom");
buildRowOptions("teleop-control-scheme", ["Standard", "Alternative", "Custom"]);
for (const input of BINDING_ORDER) seedSelect(`teleop-binding-${input}`, STANDARD[input]);
// Union row lists (legacy seeds stick); there is no clutch selector.
for (const input of BINDING_ORDER) buildRowOptions(`teleop-binding-${input}`, ALL_ACTIONS);
byId("teleop-controls-main").hidden = false;
byId("teleop-mapping-subpage").hidden = true;
byId("teleop-control-bindings").hidden = true;
byId("teleop-status").textContent = "";
byId("teleop-control-mapping-status").textContent = "";
byId("teleop-mapping-notice").textContent = "";
globalThis.fetch = async (url, options = {}) => {
  if ((options.method || "GET").toUpperCase() === "POST") {
    posts.push({ url: String(url), body: JSON.parse(String(options.body || "{}")) });
    return { ok: true, status: 202, json: async () => ({ status: "accepted" }) };
  }
  throw new Error("poll intentionally offline in this DOM harness");
};
const core = await import("./dashboard_core.js");
const { guard } = await import("./edit_guard.js");
await import("./app.js");
const fail = (message) => { console.log(`MAPPING-EDGE FAIL ${message}`); process.exit(1); };
const drain = async (turns = 25) => { for (let turn = 0; turn < turns; turn += 1) await Promise.resolve(); };
await drain();
core.state.serverStatus = "idle";
core.state.revision = 1;
core.state.teleopOptions = JSON.parse(JSON.stringify(FULL_OPTIONS));
core.state.appliedMapping = { scheme: "Standard", bindings: { ...STANDARD } };
core.state.mappingDraftActive = false;
core.state.teleopPending = false;
core.state.pendingMappingDraft = null;
for (const el of registry.values()) el.disabled = false;
byId("teleop-controls-main").hidden = false;
byId("teleop-mapping-subpage").hidden = true;
const click = async (id) => {
  const before = posts.length;
  byId(id).dispatchEvent({ type: "click", target: byId(id), isTrusted: true });
  await drain();
  return posts.length - before;
};
const change = async (id, value) => {
  const before = posts.length;
  const el = byId(id);
  el.value = value;
  el.dispatchEvent({ type: "change", target: el, isTrusted: true });
  await drain();
  return posts.length - before;
};
const draftOf = () => Object.fromEntries(BINDING_ORDER.map((input) => [input, byId(`teleop-binding-${input}`).value]));
const mappingStatus = () => byId("teleop-control-mapping-status").textContent;
const mappingNotice = () => byId("teleop-mapping-notice").textContent;
// EDGE 1: auto-save with a missing applied key posts the Standard preset
// value — never the hidden draft DOM, never undefined — across six keys.
{
  const partial = { ...STANDARD };
  delete partial.trigger;
  core.state.appliedMapping = { scheme: "Standard", bindings: partial };
  byId("teleop-binding-trigger").value = "none"; // divergent hidden draft value
  const before = posts.length;
  const el = byId("teleop-workspace-scale");
  el.value = "2:1 (Far)";
  el.dispatchEvent({ type: "change", target: el, isTrusted: true });
  await drain();
  if (posts.length - before !== 1) fail(`missing-key save posted ${posts.length - before}, expected one`);
  const payload = posts.at(-1).body.payload;
  if (payload?.control_bindings?.trigger !== STANDARD.trigger) {
    fail(`missing-key leak: trigger posted as ${payload?.control_bindings?.trigger}, expected Standard preset ${STANDARD.trigger}`);
  }
  const postedKeys = Object.keys(payload?.control_bindings || {}).sort();
  if (JSON.stringify(postedKeys) !== JSON.stringify([...BINDING_ORDER].sort())) {
    fail(`missing-key save keys wrong: ${JSON.stringify(postedKeys)}`);
  }
  if (payload?.control_scheme !== "Standard") fail(`missing-key save scheme wrong: ${payload?.control_scheme}`);
}
// EDGE 1b: with no preset metadata either, the fallback is "none" (still
// never the draft DOM, never undefined).
{
  core.state.teleopOptions = {};
  core.state.appliedMapping = { scheme: "Standard", bindings: {} };
  byId("teleop-binding-trigger").value = "engage"; // divergent hidden draft value
  const before = posts.length;
  const el = byId("teleop-workspace-scale");
  el.value = "1:1 (Normal)";
  el.dispatchEvent({ type: "change", target: el, isTrusted: true });
  await drain();
  if (posts.length - before !== 1) fail(`no-preset save posted ${posts.length - before}, expected one`);
  const payload = posts.at(-1).body.payload;
  for (const input of BINDING_ORDER) {
    if (payload?.control_bindings?.[input] !== "none") {
      fail(`no-preset fallback leak: ${input} posted as ${payload?.control_bindings?.[input]}, expected "none"`);
    }
  }
  core.state.teleopOptions = JSON.parse(JSON.stringify(FULL_OPTIONS));
  core.state.appliedMapping = { scheme: "Standard", bindings: { ...STANDARD } };
  byId("teleop-binding-trigger").value = STANDARD.trigger;
}
// EDGE 2: missing rules metadata fails Custom closed (invalid + no POST);
// presets need no metadata. (Custom-only editor: the draft is Custom by
// construction; no scheme switch exists.)
{
  core.state.appliedMapping = { scheme: "Custom", bindings: { ...STANDARD } };
  core.state.teleopOptions = {};
  if (await click("teleop-mapping-open") !== 0) fail("open posted");
  const reason = mappingStatus();
  if (reason !== "mapping rules unavailable — reconnect/refresh") fail(`no fail-closed reason: ${reason}`);
  if (byId("teleop-mapping-apply").disabled !== true) fail("Apply stayed enabled without rules metadata");
  if (await click("teleop-mapping-apply") !== 0) fail("Apply without rules metadata posted");
  if (core.state.pendingMappingDraft !== null && core.state.pendingMappingDraft !== undefined) {
    fail("Apply without rules metadata staged a draft");
  }
  core.state.teleopOptions = JSON.parse(JSON.stringify(FULL_OPTIONS));
  if (await click("teleop-mapping-back") !== 0) fail("back posted");
}
// EDGE 2b: a stored two-Clutch Custom seed opens VERBATIM (no auto-repair,
// no sanitize notice): the draft holds both engages and validation blocks
// Apply with the human-readable reason and zero POSTs.
{
  for (const input of BINDING_ORDER) buildRowOptions(`teleop-binding-${input}`, ALL_ACTIONS);
  const SEED = { grip: "engage", trigger: "engage", face_primary: "none", face_secondary: "none", thumbstick_y: "none", thumbstick_x: "wrist_roll_analog" };
  core.state.appliedMapping = { scheme: "Custom", bindings: { ...SEED } };
  if (await click("teleop-mapping-open") !== 0) fail("verbatim open posted");
  const seed = draftOf();
  for (const input of BINDING_ORDER) {
    if (seed[input] !== SEED[input]) fail(`seed not verbatim: ${input}=${seed[input]}, expected ${SEED[input]}`);
  }
  if (mappingNotice() !== "") fail(`verbatim seed should carry no repair notice: ${mappingNotice()}`);
  if (mappingStatus() !== "Clutch is assigned to multiple controls") {
    fail(`verbatim two-clutch status wrong: ${mappingStatus()}`);
  }
  if (byId("teleop-mapping-apply").disabled !== true) fail("Apply stayed enabled for the verbatim two-clutch seed");
  if (await click("teleop-mapping-apply") !== 0) fail("verbatim two-clutch Apply posted");
  if (await click("teleop-mapping-back") !== 0) fail("back posted");
}
// EDGE 2c: a duplicate-analog Custom seed is LEGAL (exactly-one-engage is
// the only hard rule): it opens verbatim, stays quiet-but-warned, keeps
// Apply enabled, and Applies exactly once.
{
  for (const input of BINDING_ORDER) buildRowOptions(`teleop-binding-${input}`, ALL_ACTIONS);
  const DUPE = { grip: "engage", trigger: "gripper_analog", face_primary: "none", face_secondary: "none", thumbstick_y: "gripper_analog", thumbstick_x: "wrist_roll_analog" };
  core.state.appliedMapping = { scheme: "Custom", bindings: { ...DUPE } };
  if (await click("teleop-mapping-open") !== 0) fail("dupe open posted");
  const seed = draftOf();
  for (const input of BINDING_ORDER) {
    if (seed[input] !== DUPE[input]) fail(`dupe seed not verbatim: ${input}=${seed[input]}, expected ${DUPE[input]}`);
  }
  if (mappingNotice() !== "Warning: Gripper (analog) is mapped to multiple controls") {
    fail(`dupe warning wrong: ${mappingNotice()}`);
  }
  if (mappingStatus() !== "No unsaved changes") fail(`pristine dupe status wrong: ${mappingStatus()}`);
  if (byId("teleop-mapping-apply").disabled !== false) fail("Apply disabled for a legal duplicate draft");
  const before = posts.length;
  if (await click("teleop-mapping-apply") !== 1 || posts.length - before !== 1) {
    fail(`dupe Apply posted ${posts.length - before}, expected exactly one`);
  }
  const payload = posts.at(-1).body.payload;
  if (payload?.control_scheme !== "Custom") fail(`dupe Apply scheme wrong: ${JSON.stringify(payload)}`);
  for (const input of BINDING_ORDER) {
    if (payload?.control_bindings?.[input] !== DUPE[input]) fail(`dupe Apply binding ${input} wrong`);
  }
  if (await click("teleop-mapping-back") !== 0) fail("back posted");
  core.state.appliedMapping = { scheme: "Standard", bindings: { ...STANDARD } };
}
// EDGE 3: Apply while a teleop save is in flight rejects loudly with
// nothing staged; retry after the flight posts exactly once (six keys).
// (Custom-only editor: the pristine Custom draft is quiet; no scheme
// switch exists.)
{
  core.state.appliedMapping = { scheme: "Custom", bindings: { ...STANDARD } };
  await click("teleop-mapping-open");
  if (mappingNotice() !== "") fail(`pristine draft should warn nothing: ${mappingNotice()}`);
  if (mappingStatus() !== "No unsaved changes") fail(`pristine status wrong: ${mappingStatus()}`);
  const VALID = { grip: "engage", trigger: "none", face_primary: "gripper_close", face_secondary: "gripper_open", thumbstick_y: "none", thumbstick_x: "wrist_roll_analog" };
  for (const input of BINDING_ORDER) {
    if (input === "grip") continue;
    if (await change(`teleop-binding-${input}`, VALID[input]) !== 0) fail(`valid draft edit ${input} posted`);
  }
  core.state.teleopPending = true; // a save is in flight
  const before = posts.length;
  if (await click("teleop-mapping-apply") !== 0) fail("in-flight Apply posted");
  if (posts.length - before !== 0) fail("in-flight Apply posted");
  const notice = mappingStatus();
  if (!notice || !notice.includes("retry")) fail(`in-flight Apply gave no retry notice: ${notice}`);
  if (core.state.pendingMappingDraft !== null && core.state.pendingMappingDraft !== undefined) {
    fail("in-flight Apply stranded a staged draft");
  }
  core.state.teleopPending = false; // the flight lands; retry posts exactly once
  const retryBefore = posts.length;
  if (await click("teleop-mapping-apply") !== 1) fail(`retry Apply posted ${posts.length - retryBefore}, expected one`);
  const payload = posts.at(-1).body.payload;
  if (payload?.control_scheme !== "Custom") fail(`retry Apply scheme wrong: ${JSON.stringify(payload)}`);
  const postedKeys = Object.keys(payload?.control_bindings || {}).sort();
  if (JSON.stringify(postedKeys) !== JSON.stringify([...BINDING_ORDER].sort())) {
    fail(`retry Apply keys wrong: ${JSON.stringify(postedKeys)}`);
  }
  for (const input of BINDING_ORDER) {
    if (payload?.control_bindings?.[input] !== VALID[input]) fail(`retry Apply binding ${input} wrong`);
  }
  if (core.state.pendingMappingDraft !== null && core.state.pendingMappingDraft !== undefined) {
    fail("retry Apply left a staged draft behind");
  }
}
console.log(`MAPPING-EDGE PASS posts=${posts.length} missing-key=preset no-preset=none fail-closed=invalid verbatim=seed+dupe race=rejected-then-once`);
'''
VIEW_RENDER_HARNESS = r'''
const registry = new Map();
class El {
  constructor(id, tag = "DIV", type = "") { this.id = id; this.tagName = tag; this.type = type; this.value = ""; this.checked = false; this.disabled = false; this.hidden = false; this.textContent = ""; this.dataset = {}; this.options = []; this.classList = { toggle() {} }; }
  replaceChildren(...children) { this.options = []; this.children = []; for (const child of children) this.append(child); }
  append(...children) { for (const child of children) { (this.children ??= []).push(child); if (child.tagName === "OPTION") this.options.push(child); } }
}
const byId = (id) => { if (!registry.has(id)) registry.set(id, new El(id)); return registry.get(id); };
globalThis.document = { getElementById: byId, createElement: (tag) => new El("", tag.toUpperCase()), querySelectorAll: () => [], querySelector: () => null };
globalThis.window = {};
const core = await import("./dashboard_core.js");
const { renderTeleop } = await import("./dashboard_view.js");
const fail = (message) => { console.log(`MAPPING-VIEW FAIL ${message}`); process.exit(1); };
for (const id of ["teleop-workspace-scale", "teleop-gripper-trigger", "teleop-motion-smoothing", "teleop-gripper-speed", "teleop-wrist-roll-speed", "teleop-natural-wrist-arc", "teleop-binding-grip", "teleop-binding-trigger", "teleop-binding-face_primary", "teleop-binding-face_secondary", "teleop-binding-thumbstick_y", "teleop-binding-thumbstick_x"]) { const el = byId(id); el.tagName = "SELECT"; el.type = "select-one"; }
// Shared clamp + scheme controls are selects (no per-field clamp selects,
// no cycle button, no editor scheme select remain).
for (const id of ["teleop-movement-clamps", "teleop-control-scheme"]) { const el = byId(id); el.tagName = "SELECT"; el.type = "select-one"; }
for (const id of ["teleop-binding-grip-label", "teleop-binding-trigger-label", "teleop-binding-face_primary-label", "teleop-binding-face_secondary-label", "teleop-binding-thumbstick_y-label", "teleop-binding-thumbstick_x-label"]) byId(id);
for (const id of ["teleop-joint-custom-deg", "teleop-end-effector-custom-cm", "teleop-frequency"]) { const el = byId(id); el.tagName = "INPUT"; el.type = "number"; }
for (const id of ["teleop-joint-custom-row", "teleop-ee-custom-row", "teleop-controls-main", "teleop-mapping-open", "teleop-mapping-subpage", "teleop-mapping-back", "teleop-mapping-apply", "teleop-mapping-notice", "teleop-control-bindings", "teleop-mapping-summary", "teleop-gripper-trigger-row", "teleop-gripper-speed-row", "teleop-control-mapping-status", "teleop-status"]) byId(id);
const OPTIONS = {
  workspace_scale: ["1:1 (Normal)"], gripper_trigger_mode: ["Press Trigger to Open"], motion_smoothing: ["Balanced"], gripper_speed_mode: ["Normal"],
  natural_wrist_arc: ["Off", "On"], joint_movement_clamp: ["High"], end_effector_movement_clamp: ["High"],
  control_scheme: ["Standard", "Alternative", "Custom"],
  control_scheme_labels: { Standard: "Standard", Alternative: "Alternative", Custom: "Custom" },
  control_binding_inputs: ["grip", "trigger", "face_primary", "face_secondary", "thumbstick_y", "thumbstick_x"],
  control_binding_input_labels: { grip: "Grip button", trigger: "Trigger", face_primary: "Face button A (primary)", face_secondary: "Face button B (secondary)", thumbstick_y: "Thumbstick Up / Down", thumbstick_x: "Thumbstick Left / Right" },
  control_binding_actions: ["none", "engage", "gripper_analog", "gripper_open", "gripper_close", "wrist_roll_analog", "wrist_roll_left", "wrist_roll_right"],
  control_action_labels: { none: "None (no action)", engage: "Clutch", gripper_analog: "Gripper (analog)", gripper_open: "Gripper open (digital)", gripper_close: "Gripper close (digital)", wrist_roll_analog: "Wrist roll (analog)", wrist_roll_left: "Wrist roll left (digital)", wrist_roll_right: "Wrist roll right (digital)" },
  control_binding_compatibility: {
    grip: ["none", "engage", "gripper_analog"],
    trigger: ["none", "engage", "gripper_analog"],
    face_primary: ["none", "engage", "gripper_open", "gripper_close", "wrist_roll_left", "wrist_roll_right"],
    face_secondary: ["none", "engage", "gripper_open", "gripper_close", "wrist_roll_left", "wrist_roll_right"],
    thumbstick_y: ["none", "gripper_analog", "wrist_roll_analog"],
    thumbstick_x: ["none", "gripper_analog", "wrist_roll_analog"],
  },
  control_analog_actions: ["gripper_analog", "wrist_roll_analog"],
  control_engage_inputs: ["grip", "trigger", "face_primary", "face_secondary"],
  control_scheme_presets: {
    Standard: { grip: "engage", trigger: "gripper_analog", face_primary: "none", face_secondary: "none", thumbstick_y: "none", thumbstick_x: "wrist_roll_analog" },
    Alternative: { grip: "engage", trigger: "none", face_primary: "gripper_close", face_secondary: "gripper_open", thumbstick_y: "none", thumbstick_x: "wrist_roll_analog" },
  },
};
const BASE = { workspace_scale: "1:1 (Normal)", gripper_trigger_mode: "Press Trigger to Open", motion_smoothing: "Balanced", gripper_speed_mode: "Normal", natural_wrist_arc: "Off", joint_movement_clamp: "High", joint_movement_clamp_custom_deg: 10, end_effector_movement_clamp: "High", end_effector_movement_clamp_custom_cm: 10, teleop_frequency: 30 };
const STANDARD_BINDINGS = { grip: "engage", trigger: "gripper_analog", face_primary: "none", face_secondary: "none", thumbstick_y: "none", thumbstick_x: "wrist_roll_analog" };
const ALTERNATIVE_BINDINGS = { grip: "engage", trigger: "none", face_primary: "gripper_close", face_secondary: "gripper_open", thumbstick_y: "none", thumbstick_x: "wrist_roll_analog" };
core.state.serverStatus = "idle";
core.state.mappingDraftActive = false;
// 1: Standard — every row offers its full compat list (eligible rows offer
// engage, axes do not); the engage action reads "Clutch"; only the holder
// row carries the suffix; no row is locked; the summary names no clutch;
// the trigger row stays visible and interactive with analog gripper.
renderTeleop({ ...BASE, control_scheme: "Standard", control_bindings: { ...STANDARD_BINDINGS }, effective_control_scheme: "Standard", effective_control_bindings: { ...STANDARD_BINDINGS }, control_bindings_valid: true, control_bindings_errors: [] }, OPTIONS, 1);
{
  const gripOptions = Object.fromEntries(byId("teleop-binding-grip").options.map((option) => [option.value, option.textContent]));
  for (const action of ["none", "engage", "gripper_analog"]) {
    if (!(action in gripOptions)) fail(`grip row misses ${action}`);
  }
  if (Object.keys(gripOptions).length !== 3) fail(`grip row options wrong: ${JSON.stringify(Object.keys(gripOptions))}`);
  for (const removed of ["gripper_open", "gripper_close"]) {
    if (removed in gripOptions) fail(`grip row exposes removed ${removed}`);
  }
  if (gripOptions.engage !== "Clutch") fail(`engage action label: ${gripOptions.engage}`);
  const triggerOptions = byId("teleop-binding-trigger").options.map((option) => option.value);
  if (!triggerOptions.includes("engage")) fail("eligible trigger row does not offer engage");
  for (const axis of ["thumbstick_y", "thumbstick_x"]) {
    const axisOptions = byId(`teleop-binding-${axis}`).options.map((option) => option.value);
    if (axisOptions.includes("engage")) fail(`${axis} row offers engage`);
    if (axisOptions.length !== 3) fail(`${axis} row options wrong: ${JSON.stringify(axisOptions)}`);
  }
  if (byId("teleop-binding-grip-label").textContent !== "Grip button — Clutch") fail(`holder suffix: ${byId("teleop-binding-grip-label").textContent}`);
  for (const [input, label] of [["trigger", "Trigger"], ["face_primary", "Face button A (primary)"], ["face_secondary", "Face button B (secondary)"], ["thumbstick_y", "Thumbstick Up / Down"], ["thumbstick_x", "Thumbstick Left / Right"]]) {
    if (byId(`teleop-binding-${input}-label`).textContent !== label) fail(`${input} label: ${byId(`teleop-binding-${input}-label`).textContent}`);
  }
  for (const input of ["grip", "trigger", "face_primary", "face_secondary", "thumbstick_y", "thumbstick_x"]) {
    if (byId(`teleop-binding-${input}`).disabled !== true) fail(`row ${input} interactive outside the draft`);
  }
  if (byId("teleop-mapping-summary").textContent !== "Applied: Standard. Control Scheme options: Standard → Alternative → Custom. Select Custom to edit bindings.") {
    fail(`summary wrong: ${byId("teleop-mapping-summary").textContent}`);
  }
  const schemeOptions = byId("teleop-control-scheme").options.map((option) => option.value);
  if (JSON.stringify(schemeOptions) !== JSON.stringify(["Standard", "Alternative", "Custom"])) fail(`scheme options wrong: ${JSON.stringify(schemeOptions)}`);
  if (byId("teleop-control-scheme").value !== "Standard") fail(`scheme value wrong: ${byId("teleop-control-scheme").value}`);
  if (byId("teleop-control-scheme").disabled !== false) fail("scheme select disabled for Standard");
  if (byId("teleop-movement-clamps").value !== "High") fail(`clamp value wrong: ${byId("teleop-movement-clamps").value}`);
  if (byId("teleop-mapping-open").disabled !== true) fail("open enabled for Standard");
  if (registry.has("teleop-clutch-input") || registry.has("teleop-clutch-input-label")) fail("view touched the removed clutch selector");
  if (byId("teleop-gripper-trigger-row").hidden !== false) fail("trigger row hidden for Standard");
  if (byId("teleop-gripper-trigger").disabled !== false) fail("trigger select disabled for Standard");
  if (byId("teleop-gripper-speed-row").hidden !== false) fail("speed row hidden for Standard");
  if (byId("teleop-mapping-subpage").hidden !== true) fail("sub-page shown outside the draft");
  if (byId("teleop-controls-main").hidden !== false) fail("main page hidden outside the draft");
}
// 2: Arc On renders as an ordinary option-driven row: the select keeps its
// posted value and stays interactive; the removed pivot control is never
// touched by the view.
renderTeleop({ ...BASE, natural_wrist_arc: "On", control_scheme: "Standard", control_bindings: { ...STANDARD_BINDINGS }, effective_control_scheme: "Standard", effective_control_bindings: { ...STANDARD_BINDINGS }, control_bindings_valid: true, control_bindings_errors: [] }, OPTIONS, 2);
if (byId("teleop-natural-wrist-arc").value !== "On") fail("arc value not rendered with Arc On");
if (byId("teleop-natural-wrist-arc").disabled !== false) fail("arc select disabled with Arc On");
if (registry.has("teleop-wrist-pivot-compensation") || registry.has("teleop-wrist-pivot-row") || registry.has("teleop-wrist-pivot-hint")) fail("view touched the removed pivot control");
// 3: Alternative — no analog gripper: trigger row stays VISIBLE with its
// select disabled (never hidden); speed row stays visible as before.
renderTeleop({ ...BASE, control_scheme: "Alternative", control_bindings: { ...STANDARD_BINDINGS }, effective_control_scheme: "Alternative", effective_control_bindings: { ...ALTERNATIVE_BINDINGS }, control_bindings_valid: true, control_bindings_errors: [] }, OPTIONS, 3);
if (byId("teleop-control-scheme").value !== "Alternative") fail(`scheme value wrong: ${byId("teleop-control-scheme").value}`);
if (byId("teleop-control-scheme").disabled !== false) fail("scheme select disabled for Alternative");
if (byId("teleop-mapping-open").disabled !== true) fail("open enabled for Alternative");
if (byId("teleop-mapping-summary").textContent !== "Applied: Alternative. Control Scheme options: Standard → Alternative → Custom. Select Custom to edit bindings.") {
  fail(`summary wrong: ${byId("teleop-mapping-summary").textContent}`);
}
if (byId("teleop-gripper-trigger").disabled !== true) fail("trigger select interactive without an analog gripper");
if (byId("teleop-gripper-speed-row").hidden !== false) fail("speed row hidden for Alternative");
// 4: Custom invalid draft — Standard fallback effective, fallback notice;
// the trigger row follows the fallback (visible AND interactive again).
renderTeleop({ ...BASE, control_scheme: "Custom", control_bindings: { ...STANDARD_BINDINGS, grip: "none" }, effective_control_scheme: "Standard", effective_control_bindings: { ...STANDARD_BINDINGS }, control_bindings_valid: false, control_bindings_errors: [{ input: "grip", message: "exactly one input must map to engage, found 0" }] }, OPTIONS, 4);
if (byId("teleop-control-scheme").value !== "Custom") fail(`scheme value wrong: ${byId("teleop-control-scheme").value}`);
if (byId("teleop-mapping-open").disabled !== false) fail("open disabled for Custom");
if (byId("teleop-mapping-summary").textContent !== "Applied: Custom. Select Edit Custom Mapping to change bindings.") {
  fail(`summary wrong: ${byId("teleop-mapping-summary").textContent}`);
}
if (byId("teleop-gripper-trigger-row").hidden !== false) fail("trigger row hidden under Standard fallback");
if (byId("teleop-gripper-trigger").disabled !== false) fail("trigger select disabled under the analog Standard fallback");
{
  const invalidText = byId("teleop-control-mapping-status").textContent;
  if (!invalidText.startsWith("Mapping invalid — Standard fallback is currently effective")) fail(`fallback notice wrong: ${invalidText}`);
  // Closed-page fallback stays id-free (Quest parity): backend error entries
  // carry raw input/action ids, so no detail suffix — and no raw
  // underscore id — may appear in the closed text.
  if (invalidText !== "Mapping invalid — Standard fallback is currently effective.") fail(`fallback notice carries detail: ${invalidText}`);
  for (const raw of ["face_primary", "face_secondary", "thumbstick_x", "thumbstick_y", "gripper_analog", "wrist_roll_analog", "engage", "grip"]) {
    if (invalidText.includes(raw)) fail(`closed fallback leaks raw id ${raw}: ${invalidText}`);
  }
  if (/_/.test(invalidText)) fail(`closed fallback leaks an underscore id: ${invalidText}`);
}
// 4b: brief post-Apply confirmation — the closed status reads
// "Mapping applied" while the flash flag is set, then falls through again.
core.state.mappingAppliedFlash = true;
renderTeleop({ ...BASE, control_scheme: "Custom", control_bindings: { ...STANDARD_BINDINGS }, effective_control_scheme: "Standard", effective_control_bindings: { ...STANDARD_BINDINGS }, control_bindings_valid: true, control_bindings_errors: [] }, OPTIONS, 41);
if (byId("teleop-control-mapping-status").textContent !== "Mapping applied") {
  fail(`applied flash wrong: ${byId("teleop-control-mapping-status").textContent}`);
}
core.state.mappingAppliedFlash = false;
renderTeleop({ ...BASE, control_scheme: "Custom", control_bindings: { ...STANDARD_BINDINGS }, effective_control_scheme: "Standard", effective_control_bindings: { ...STANDARD_BINDINGS }, control_bindings_valid: true, control_bindings_errors: [] }, OPTIONS, 42);
if (byId("teleop-control-mapping-status").textContent !== "Custom mapping valid.") {
  fail(`flash clear wrong: ${byId("teleop-control-mapping-status").textContent}`);
}
// 4c: Custom valid — the Custom summary case: the select value follows the
// applied Custom scheme and the Custom-only editor entry is enabled.
if (byId("teleop-control-scheme").value !== "Custom") fail(`valid scheme value wrong: ${byId("teleop-control-scheme").value}`);
if (byId("teleop-mapping-open").disabled !== false) fail("open disabled for valid Custom");
if (byId("teleop-mapping-summary").textContent !== "Applied: Custom. Select Edit Custom Mapping to change bindings.") {
  fail(`valid summary wrong: ${byId("teleop-mapping-summary").textContent}`);
}
// 5: draft mode — holder row carries the suffix but is NOT locked, every
// eligible row still offers engage, gripper rows stay effective-derived,
// inline status owned by the draft.
core.state.mappingDraftActive = true;
byId("teleop-control-mapping-status").textContent = "DRAFT-OWNED";
byId("teleop-binding-grip").value = "engage";
byId("teleop-binding-trigger").value = "gripper_analog";
byId("teleop-binding-face_primary").value = "none";
byId("teleop-binding-face_secondary").value = "none";
byId("teleop-binding-thumbstick_y").value = "none";
byId("teleop-binding-thumbstick_x").value = "wrist_roll_analog";
renderTeleop({ ...BASE, control_scheme: "Custom", control_bindings: { ...STANDARD_BINDINGS }, effective_control_scheme: "Standard", effective_control_bindings: { ...STANDARD_BINDINGS }, control_bindings_valid: false, control_bindings_errors: [{ input: "grip", message: "exactly one input must map to engage, found 0" }] }, OPTIONS, 5);
if (byId("teleop-mapping-subpage").hidden !== false) fail("sub-page hidden in draft mode");
if (byId("teleop-controls-main").hidden !== true) fail("main page shown in draft mode");
if (byId("teleop-binding-grip-label").textContent !== "Grip button — Clutch") fail(`holder suffix missing: ${byId("teleop-binding-grip-label").textContent}`);
if (byId("teleop-binding-grip").disabled !== false) fail("holder row locked in draft mode");
if (byId("teleop-binding-grip").value !== "engage") fail("holder row lost engage");
if (!byId("teleop-binding-trigger").options.some((option) => option.value === "engage")) fail("eligible row stopped offering engage in draft mode");
if (byId("teleop-binding-thumbstick_x").options.some((option) => option.value === "engage")) fail("axis row offers engage in draft mode");
if (byId("teleop-gripper-trigger-row").hidden !== false) fail("trigger row stopped following the effective mapping in draft mode");
if (byId("teleop-gripper-trigger").disabled !== false) fail("trigger select stopped following the effective mapping in draft mode");
if (byId("teleop-control-mapping-status").textContent !== "DRAFT-OWNED") fail("snapshot render overwrote the draft-owned inline status");
if (registry.has("teleop-clutch-input") || registry.has("teleop-clutch-input-label")) fail("view touched the removed clutch selector in draft mode");
// 6: draft mode with zero engage — no row carries the suffix.
byId("teleop-binding-grip").value = "gripper_analog";
renderTeleop({ ...BASE, control_scheme: "Custom", control_bindings: { ...STANDARD_BINDINGS }, effective_control_scheme: "Standard", effective_control_bindings: { ...STANDARD_BINDINGS }, control_bindings_valid: false, control_bindings_errors: [{ input: "grip", message: "exactly one input must map to engage, found 0" }] }, OPTIONS, 6);
for (const input of ["grip", "trigger", "face_primary", "face_secondary", "thumbstick_y", "thumbstick_x"]) {
  if (byId(`teleop-binding-${input}-label`).textContent.includes("Clutch")) fail(`zero-engage draft shows a Clutch suffix on ${input}`);
}
core.state.mappingDraftActive = false;
console.log("MAPPING-VIEW PASS standard/arc-row/alternative/invalid/applied-flash/draft/zero-engage ok");
'''


def _copy_dashboard(destination: Path) -> None:
    for name in SCRIPT_FILES:
        (destination / name).write_text(
            (DASHBOARD / name).read_text(encoding="utf-8"), encoding="utf-8"
        )
    (destination / "package.json").write_text('{"type":"module"}', encoding="utf-8")


def _run_harness(harness: str) -> subprocess.CompletedProcess[str]:
    with tempfile.TemporaryDirectory(prefix="b7-mapping-") as raw:
        directory = Path(raw)
        _copy_dashboard(directory)
        (directory / "harness.mjs").write_text(harness, encoding="utf-8")
        return subprocess.run(
            [shutil.which("node") or "node", "harness.mjs"],
            cwd=directory,
            capture_output=True,
            text=True,
            timeout=60,
        )


class ControllerMappingNodeTests(unittest.TestCase):
    def test_draft_lifecycle_through_the_real_app_wiring(self):
        if shutil.which("node") is None:
            self.skipTest("node is not available")
        import json

        harness = DRAFT_LIFECYCLE_HARNESS.replace(
            "__BINDING_ORDER__", json.dumps(list(BINDING_ORDER))
        )
        completed = _run_harness(harness)
        self.assertEqual(
            completed.returncode, 0, completed.stdout + completed.stderr
        )
        self.assertIn("MAPPING-DRAFT PASS", completed.stdout)

    def test_mapping_render_rules_with_the_real_view(self):
        if shutil.which("node") is None:
            self.skipTest("node is not available")
        completed = _run_harness(VIEW_RENDER_HARNESS)
        self.assertEqual(
            completed.returncode, 0, completed.stdout + completed.stderr
        )
        self.assertIn("MAPPING-VIEW PASS", completed.stdout)

    def test_mapping_edge_cases_through_the_real_app_wiring(self):
        if shutil.which("node") is None:
            self.skipTest("node is not available")
        import json

        harness = MAPPING_EDGE_HARNESS.replace(
            "__BINDING_ORDER__", json.dumps(list(BINDING_ORDER))
        )
        completed = _run_harness(harness)
        self.assertEqual(
            completed.returncode, 0, completed.stdout + completed.stderr
        )
        self.assertIn("MAPPING-EDGE PASS", completed.stdout)


if __name__ == "__main__":
    unittest.main()
