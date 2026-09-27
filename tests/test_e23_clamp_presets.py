"""E2.3 clamp preset tuning: +25% preset values and Medium defaults.

Joint clamp stays absolute measured-relative (frequency-independent); only
the preset VALUES grow +25%: Low 6.25 / Medium 12.5 / High 25.0 deg
(gripper 100.0; Custom verbatim; Off unchanged). The EE clamp keeps fps
normalization with +25% references derived from the real previous table
(Low 5.0 / Medium 10.0 / High 20.0 mm @ 30 Hz): Low 6.25 / Medium 12.5 /
High 25.0 mm @ 30 Hz, i.e. 0.00625 / 0.0125 / 0.025 m per tick at 30 Hz and
half that at 60 Hz. Fresh/missing/fallback defaults are Medium for both
clamps; explicit persisted selections (Low/High/Off/Custom, schema-2
marked) are preserved; legacy marker-less Off migrates to Medium.

The ``telerobot.cli`` runtime-settings paths are covered where that module
is importable; in minimal environments without the ``datasets`` extra those
tests skip (the launcher-side repository paths below always run).
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from telerobot.config import (  # noqa: E402
    END_EFFECTOR_MOVEMENT_CLAMP_DEFAULT,
    _JOINT_MOVEMENT_CLAMP_DEFAULT,
    resolve_max_ee_step_m,
    resolve_max_relative_target,
)

try:
    from telerobot.cli import (  # noqa: E402
        apply_legacy_runtime_schema_migration,
        merge_runtime_settings_preserving_clamps,
        resolve_startup_runtime_settings,
    )

    _CLI_AVAILABLE = True
except ImportError:
    _CLI_AVAILABLE = False

needs_cli = pytest.mark.skipif(
    not _CLI_AVAILABLE,
    reason="telerobot.cli requires optional runtime extras (e.g. datasets)",
)

ARM_MOTORS = (
    "shoulder_pan",
    "shoulder_lift",
    "elbow_flex",
    "wrist_flex",
    "wrist_roll",
)
ALL_MOTORS = ARM_MOTORS + ("gripper",)

# Previous-table literals x 1.25 (exact decimal products, no float drift).
OLD_JOINT_REF_DEG = {"Low": 5.0, "Medium": 10.0, "High": 20.0}
NEW_JOINT_REF_DEG = {"Low": 6.25, "Medium": 12.5, "High": 25.0}
OLD_EE_REF_MM = {"Low": 5.0, "Medium": 10.0, "High": 20.0}
NEW_EE_REF_MM = {"Low": 6.25, "Medium": 12.5, "High": 25.0}


def test_joint_presets_are_plus_25_percent_at_30_and_60():
    for mode, new_ref in NEW_JOINT_REF_DEG.items():
        # Exactly old-ref x 1.25 (asserted against the literal old table).
        assert new_ref == pytest.approx(OLD_JOINT_REF_DEG[mode] * 1.25)
        caps_30 = resolve_max_relative_target(mode, 10.0, 30)
        caps_60 = resolve_max_relative_target(mode, 10.0, 60)
        assert caps_30 == caps_60
        for motor in ARM_MOTORS:
            assert caps_30[motor] == pytest.approx(new_ref)
            assert caps_60[motor] == pytest.approx(new_ref)
        assert caps_30["gripper"] == pytest.approx(100.0)
        assert caps_60["gripper"] == pytest.approx(100.0)


def test_joint_custom_verbatim_and_off_unchanged():
    for custom in (7.5, 10.0, 25.0):
        caps_30 = resolve_max_relative_target("Custom", custom, 30)
        caps_60 = resolve_max_relative_target("Custom", custom, 60)
        assert caps_30 == caps_60
        for motor in ARM_MOTORS:
            # No 1.25 factor on Custom: verbatim at every rate.
            assert caps_30[motor] == pytest.approx(custom)
    assert resolve_max_relative_target("Off", 10.0, 30) is None
    assert resolve_max_relative_target("Off", 10.0, 60) is None


def test_ee_presets_are_plus_25_percent_with_fps_normalization():
    for mode, new_ref_mm in NEW_EE_REF_MM.items():
        # Exactly old-ref x 1.25 (asserted against the literal old table).
        assert new_ref_mm == pytest.approx(OLD_EE_REF_MM[mode] * 1.25)
        step_30 = resolve_max_ee_step_m(mode, 10.0, 30)
        step_60 = resolve_max_ee_step_m(mode, 10.0, 60)
        assert step_30 == pytest.approx(new_ref_mm / 1000.0)
        # 60 Hz per-tick step is exactly half the 30 Hz step.
        assert step_60 == pytest.approx(step_30 / 2.0)
        # Per-second rate preserved across rates.
        assert step_30 * 30 == pytest.approx(step_60 * 60)


def test_ee_preset_magnitudes_in_metres():
    assert resolve_max_ee_step_m("Low", 10.0, 30) == pytest.approx(0.00625)
    assert resolve_max_ee_step_m("Medium", 10.0, 30) == pytest.approx(0.0125)
    assert resolve_max_ee_step_m("High", 10.0, 30) == pytest.approx(0.025)
    assert resolve_max_ee_step_m("Low", 10.0, 60) == pytest.approx(0.003125)
    assert resolve_max_ee_step_m("Medium", 10.0, 60) == pytest.approx(0.00625)
    assert resolve_max_ee_step_m("High", 10.0, 60) == pytest.approx(0.0125)


def test_ee_custom_unchanged_and_off_is_infinity():
    # Custom follows the same conversion as before E2.3 (no 1.25 factor).
    assert resolve_max_ee_step_m("Custom", 2.5, 30) == pytest.approx(0.025)
    assert resolve_max_ee_step_m("Custom", 2.5, 60) == pytest.approx(0.0125)
    assert resolve_max_ee_step_m("Custom", 10.0, 30) == pytest.approx(0.1)
    import math

    assert math.isinf(resolve_max_ee_step_m("Off", 10.0, 30))
    assert math.isinf(resolve_max_ee_step_m("Off", 10.0, 60))


def test_config_and_launcher_defaults_are_medium():
    from launcher.launcher_options import (
        END_EFFECTOR_MOVEMENT_CLAMP_DEFAULT as LAUNCHER_EE_DEFAULT,
    )
    from launcher.launcher_options import (
        JOINT_MOVEMENT_CLAMP_DEFAULT as LAUNCHER_JOINT_DEFAULT,
    )
    from launcher.launcher_settings import LauncherSettings

    assert _JOINT_MOVEMENT_CLAMP_DEFAULT == "Medium"
    assert END_EFFECTOR_MOVEMENT_CLAMP_DEFAULT == "Medium"
    assert LAUNCHER_JOINT_DEFAULT == "Medium"
    assert LAUNCHER_EE_DEFAULT == "Medium"
    assert LauncherSettings().joint_movement_clamp == "Medium"
    assert LauncherSettings().end_effector_movement_clamp == "Medium"


def test_missing_config_clamps_load_as_medium(tmp_path):
    yaml = pytest.importorskip("yaml")
    from telerobot.config import load_config

    path = tmp_path / "config.yaml"
    path.write_text(
        "robot:\n  id: single_arm\n  fps: 30\ncameras: {}\narms:\n"
        "  right:\n    type: so100\n    port: dummy\n    use_degrees: true\n",
        encoding="utf-8",
    )
    cfg = load_config(path)
    assert cfg.joint_movement_clamp == "Medium"
    assert cfg.end_effector_movement_clamp == "Medium"
    # Resolved Medium @ 30 Hz reference (12.5 mm per tick).
    assert cfg.arms["right"].max_ee_step_m == pytest.approx(0.0125)
    assert cfg.resolved_max_ee_step_m == pytest.approx(0.0125)
    assert yaml.safe_load(path.read_text(encoding="utf-8"))["robot"]["fps"] == 30


def test_legacy_markerless_off_migrates_to_medium_in_repository():
    from launcher.launcher_settings_repository import (
        launcher_settings_from_document,
    )

    legacy = launcher_settings_from_document(
        {
            "robot": {
                "joint_movement_clamp": "Off",
                "end_effector_movement_clamp": "Off",
            }
        }
    )
    assert legacy.joint_movement_clamp == "Medium"
    assert legacy.end_effector_movement_clamp == "Medium"


def test_marked_explicit_selections_survive_repository_load():
    from launcher.launcher_settings_repository import (
        launcher_settings_from_document,
    )

    for mode in ("Off", "Low", "Medium", "High"):
        settings = launcher_settings_from_document(
            {
                "settings_schema": 2,
                "robot": {
                    "joint_movement_clamp": mode,
                    "end_effector_movement_clamp": mode,
                },
            }
        )
        assert settings.joint_movement_clamp == mode
        assert settings.end_effector_movement_clamp == mode


@needs_cli
def test_fresh_runtime_settings_default_to_medium():
    from types import SimpleNamespace

    cfg = SimpleNamespace(
        teleop=SimpleNamespace(
            workspace_scale="1:1 (Normal)",
            gripper_trigger_mode="Press Trigger to Open",
            motion_smoothing="Balanced",
            gripper_speed_mode="Normal",
        ),
        joint_movement_clamp_custom_deg=10.0,
        end_effector_movement_clamp_custom_cm=10.0,
        arms={},
    )
    effective, _ = resolve_startup_runtime_settings({}, cfg)
    assert effective["joint_movement_clamp"] == "Medium"
    assert effective["end_effector_movement_clamp"] == "Medium"


@needs_cli
def test_legacy_runtime_off_migrates_to_medium_but_marked_off_survives():
    from types import SimpleNamespace

    cfg = SimpleNamespace(
        teleop=SimpleNamespace(
            workspace_scale="1:1 (Normal)",
            gripper_trigger_mode="Press Trigger to Open",
            motion_smoothing="Balanced",
            gripper_speed_mode="Normal",
        ),
        joint_movement_clamp_custom_deg=10.0,
        end_effector_movement_clamp_custom_cm=10.0,
        arms={},
    )
    legacy = {
        "joint_movement_clamp": "Off",
        "end_effector_movement_clamp": "Off",
    }
    assert apply_legacy_runtime_schema_migration(dict(legacy)) == {
        "joint_movement_clamp": "Medium",
        "end_effector_movement_clamp": "Medium",
    }
    effective, _ = resolve_startup_runtime_settings(dict(legacy), cfg)
    assert effective["joint_movement_clamp"] == "Medium"
    assert effective["end_effector_movement_clamp"] == "Medium"
    # Marked (>= 2) explicit Off/Low/High pass through exactly.
    for mode in ("Off", "Low", "High"):
        marked = {
            "runtime_settings_schema": 2,
            "joint_movement_clamp": mode,
            "end_effector_movement_clamp": mode,
        }
        survived, _ = resolve_startup_runtime_settings(dict(marked), cfg)
        assert survived["joint_movement_clamp"] == mode
        assert survived["end_effector_movement_clamp"] == mode
        merged = merge_runtime_settings_preserving_clamps(
            {"workspace_scale": "2:1 (Delicate)"}, dict(marked), cfg
        )
        re_effective, _ = resolve_startup_runtime_settings(merged, cfg)
        assert re_effective["joint_movement_clamp"] == mode
        assert re_effective["end_effector_movement_clamp"] == mode
