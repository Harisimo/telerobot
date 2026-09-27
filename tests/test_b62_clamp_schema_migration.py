"""B6.2 clamp schema migration: legacy default-Off vs explicit user choice.

Provenance marker design
------------------------
* ``runtime_settings.yaml`` carries ``runtime_settings_schema: 2``.
* ``config.yaml`` carries ``settings_schema: 2``.
* Both constants equal 2 (``RUNTIME_SETTINGS_SCHEMA_VERSION`` in
  ``telerobot.cli`` mirrors ``SETTINGS_SCHEMA_VERSION`` in
  ``launcher.launcher_options``).

Migration rule (marker-gated, NOT value-only): when the saved schema is
missing or < 2, only the two clamp mode keys map ``"Off"`` (or YAML-1.1
``False``) to ``"Medium"`` (E2.3 current default; the marker-less "Off"
encodes the legacy implicit default). Everything else — other settings, custom
magnitudes, missing-key defaults — is unchanged. The abandoned
``wrist_pivot_compensation`` key from legacy files is dropped gracefully
(never active); it is kept in the fixtures below only as graceful-ignore
evidence. With schema >= 2 every explicit Off/Low/Medium/High/Custom value
is honored exactly, so a legacy default Off and an intentional Off are
distinguished solely by the marker.
"""

from types import SimpleNamespace
from unittest.mock import Mock

from launcher.launcher_options import SETTINGS_SCHEMA_VERSION
from launcher.launcher_settings import LauncherSettings
from launcher.launcher_settings_repository import (
    launcher_settings_from_document,
    launcher_settings_schema_version,
)
from telerobot.cli import (
    RUNTIME_SETTINGS_SCHEMA_VERSION,
    apply_legacy_runtime_schema_migration,
    apply_runtime_settings_to_controller,
    load_runtime_settings,
    merge_runtime_settings_preserving_clamps,
    resolve_startup_runtime_settings,
    runtime_settings_schema_version,
)


LEGACY_RUNTIME_OFF = {
    "workspace_scale": "1:1 (Normal)",
    "gripper_trigger_mode": "Press Trigger to Open",
    "motion_smoothing": "Balanced",
    "gripper_speed_mode": "Normal",
    "wrist_pivot_compensation": "Off",
    "joint_movement_clamp": "Off",
    "joint_movement_clamp_custom_deg": 10.0,
    "end_effector_movement_clamp": "Off",
    "end_effector_movement_clamp_custom_cm": 0.5,
}

LEGACY_CONFIG_OFF = {
    "robot": {
        "id": "single_arm",
        "fps": 30,
        "joint_movement_clamp": "Off",
        "joint_movement_clamp_custom_deg": 10.0,
        "end_effector_movement_clamp": "Off",
        "end_effector_movement_clamp_custom_cm": 0.5,
    },
    "teleop": {"wrist_pivot_compensation": "On"},
}


def _cfg():
    return SimpleNamespace(
        teleop=SimpleNamespace(
            workspace_scale="1:1 (Normal)",
            gripper_trigger_mode="Press Trigger to Open",
            motion_smoothing="Balanced",
            gripper_speed_mode="Normal",
        ),
        joint_movement_clamp="Medium",
        joint_movement_clamp_custom_deg=10.0,
        end_effector_movement_clamp="Medium",
        end_effector_movement_clamp_custom_cm=10.0,
        arms={},
    )


def _marked(saved):
    return {"runtime_settings_schema": 2, **saved}


# 1: fresh / no saved clamps -> Medium/Medium.
def test_fresh_no_saved_clamps_is_medium_medium():
    effective, _ = resolve_startup_runtime_settings({}, _cfg())
    assert effective["joint_movement_clamp"] == "Medium"
    assert effective["end_effector_movement_clamp"] == "Medium"


# 2: known legacy-default settings (no marker, Off/Off) migrate -> Medium/Medium.
def test_legacy_runtime_off_off_migrates_to_medium_medium():
    effective, _ = resolve_startup_runtime_settings(dict(LEGACY_RUNTIME_OFF), _cfg())
    assert effective["joint_movement_clamp"] == "Medium"
    assert effective["end_effector_movement_clamp"] == "Medium"
    # Customs and unrelated settings are untouched by the migration.
    assert effective["joint_movement_clamp_custom_deg"] == 10.0
    assert effective["end_effector_movement_clamp_custom_cm"] == 0.5
    # The abandoned pivot key from legacy files is ignored, never active.
    assert "wrist_pivot_compensation" not in effective
    assert effective["workspace_scale"] == "1:1 (Normal)"


def test_legacy_yaml_false_spelling_migrates_to_medium():
    saved = dict(LEGACY_RUNTIME_OFF)
    saved["joint_movement_clamp"] = False
    saved["end_effector_movement_clamp"] = False
    effective, _ = resolve_startup_runtime_settings(saved, _cfg())
    assert effective["joint_movement_clamp"] == "Medium"
    assert effective["end_effector_movement_clamp"] == "Medium"


def test_legacy_config_off_off_migrates_to_medium_medium():
    import copy

    settings = launcher_settings_from_document(copy.deepcopy(LEGACY_CONFIG_OFF))
    assert settings.joint_movement_clamp == "Medium"
    assert settings.end_effector_movement_clamp == "Medium"
    # Customs are preserved exactly; only the Off modes migrate.  The legacy
    # pivot entry in the fixture above is ignored at the launcher boundary:
    # no pivot attribute survives on the parsed settings and the key never
    # reaches any writer output.
    assert not hasattr(settings, "wrist_pivot_compensation")
    assert settings.joint_movement_clamp_custom_deg == 10.0
    assert settings.end_effector_movement_clamp_custom_cm == 0.5


def test_schema_version_helpers_treat_missing_and_garbage_as_legacy():
    assert runtime_settings_schema_version({}) == 0
    assert runtime_settings_schema_version(None) == 0
    assert launcher_settings_schema_version({}) == 0
    assert launcher_settings_schema_version(None) == 0
    for bad in (True, "two", [2], {"v": 2}):
        assert runtime_settings_schema_version({"runtime_settings_schema": bad}) == 0
        assert launcher_settings_schema_version({"settings_schema": bad}) == 0
    assert runtime_settings_schema_version({"runtime_settings_schema": 1}) == 1
    assert RUNTIME_SETTINGS_SCHEMA_VERSION == SETTINGS_SCHEMA_VERSION == 2


# 3: migration occurs once / schema-safe; readers never rewrite the file.
def test_migration_is_idempotent_and_readers_do_not_rewrite(tmp_path):
    path = tmp_path / "runtime_settings.yaml"
    path.write_text(
        "# legacy\n"
        'joint_movement_clamp: "Off"\n'
        'end_effector_movement_clamp: "Off"\n',
        encoding="utf-8",
    )
    before = path.read_bytes()
    first, _ = resolve_startup_runtime_settings(load_runtime_settings(path), _cfg())
    second, _ = resolve_startup_runtime_settings(load_runtime_settings(path), _cfg())
    assert (first["joint_movement_clamp"], first["end_effector_movement_clamp"]) == ("Medium", "Medium")
    assert second == first
    assert path.read_bytes() == before


def test_all_writers_emit_the_schema_marker(tmp_path):
    import yaml

    from launcher.config_writer import config_snapshot_from_settings, save_launcher_config
    from launcher.headless_browser_supervisor import HeadlessBrowserSupervisor
    from launcher.launcher_settings_repository import LauncherSettingsRepository
    from launcher.linux_config_writer import build_linux_config_document
    from launcher.windows_physical_runtime import WindowsPhysicalRuntime
    from types import SimpleNamespace as _NS

    # Headless supervisor runtime writer.
    class Repository:
        def __init__(self):
            self.value = LauncherSettings(recording_enabled=False)

        def load(self):
            return self.value

        def save(self, value):
            self.value = value

    supervisor = HeadlessBrowserSupervisor(
        config_path=tmp_path / "config.yaml",
        launch_server=lambda *_args: True,
        stop_server=lambda *_args: None,
        settings_repository=Repository(),
    )
    supervisor._write_runtime_settings_file()
    supervisor_runtime = (tmp_path / "runtime_settings.yaml").read_text(encoding="utf-8")
    assert "runtime_settings_schema: 2" in supervisor_runtime

    # Windows physical runtime writer.
    runtime = WindowsPhysicalRuntime(
        root_dir=tmp_path,
        runtime_dir=tmp_path / "runtime",
        config_path=tmp_path / "config.yaml",
        runtime_settings_path=tmp_path / "physical_runtime_settings.yaml",
        wsl_venv_path="/home/test/telerobot-venv-0.6",
        log=lambda *_args: None,
        process_factory=Mock(),
        command_runner=Mock(),
        sleep=Mock(),
        ensure_shared=Mock(),
        attach_device=Mock(return_value=(True, "attached")),
        find_serial_port=Mock(return_value="/dev/ttyACM7"),
        create_no_window=0,
        create_new_console=0,
        path_to_wsl=lambda _path: "/mnt/c/project",
    )
    runtime.write_runtime_settings(LauncherSettings(), backend_running=False)
    assert "runtime_settings_schema: 2" in runtime.runtime_settings_path.read_text(encoding="utf-8")

    # Launcher repository -> config.yaml writer.
    config_path = tmp_path / "saved_config.yaml"
    LauncherSettingsRepository(config_path).save(
        LauncherSettings(joint_movement_clamp="Off", recording_enabled=False),
        detected_port="dummy",
    )
    document = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert document.get("settings_schema") == 2
    # A marker-aware write ends migration: no further rewrite on reload.
    assert launcher_settings_from_document(document).joint_movement_clamp == "Off"

    # Windows config writer emits the marker directly.
    direct_path = tmp_path / "direct_config.yaml"
    save_launcher_config(
        config_snapshot_from_settings(LauncherSettings(recording_enabled=False), "dummy", ()),
        direct_path,
    )
    assert yaml.safe_load(direct_path.read_text(encoding="utf-8")).get("settings_schema") == 2

    # Linux config document carries the marker.
    linux_document = build_linux_config_document(
        LauncherSettings(recording_enabled=False, no_cameras_mode=True, dummy_mode=True),
        config_path="/tmp/telerobot/config.yaml",
        detected_port="dummy",
    )
    assert linux_document["settings_schema"] == 2

    # CLI VR rewrite path emits the marker (source pin; the live loop needs hardware).
    from pathlib import Path as _Path

    cli_source = (_Path(__file__).resolve().parents[1] / "src" / "telerobot" / "cli.py").read_text(
        encoding="utf-8"
    )
    vr_rewrite = cli_source.split("generated by VR/web UI", 1)[1].split(
        "RUNTIME_SETTINGS_PATH.write_text", 1
    )[0]
    assert "runtime_settings_schema" in vr_rewrite

    # Windows setup fresh-install template carries the marker.
    setup_text = (_Path(__file__).resolve().parents[1] / "install" / "setup_windows.ps1").read_text(
        encoding="utf-8"
    )
    setup_anchor = "# Runtime teleop settings generated by setup"
    assert setup_anchor in setup_text
    setup_template = setup_text.split(setup_anchor, 1)[1].split("'@", 1)[0]
    assert "runtime_settings_schema: 2" in setup_template


# 4: explicit user Off AFTER migration (marker present) remains Off on restart.
def test_marked_explicit_off_survives_restart():
    saved = _marked(
        {
            "joint_movement_clamp": "Off",
            "joint_movement_clamp_custom_deg": 12.0,
            "end_effector_movement_clamp": "Off",
            "end_effector_movement_clamp_custom_cm": 4.0,
        }
    )
    first, _ = resolve_startup_runtime_settings(saved, _cfg())
    second, _ = resolve_startup_runtime_settings(saved, _cfg())
    assert first["joint_movement_clamp"] == "Off"
    assert first["end_effector_movement_clamp"] == "Off"
    assert second == first


def test_marked_explicit_off_survives_config_restart():
    document = {
        "settings_schema": 2,
        "robot": {
            "joint_movement_clamp": "Off",
            "end_effector_movement_clamp": "Off",
        },
    }
    settings = launcher_settings_from_document(document)
    assert settings.joint_movement_clamp == "Off"
    assert settings.end_effector_movement_clamp == "Off"
    assert launcher_settings_from_document(document) == settings


# 5/6/7/8: Low, Medium, High stay; Custom values intact (marked and unmarked).
def test_non_off_modes_and_custom_values_are_untouched():
    for mode in ("Low", "Medium", "High"):
        for saved in (
            {"joint_movement_clamp": mode, "end_effector_movement_clamp": mode},
            _marked({"joint_movement_clamp": mode, "end_effector_movement_clamp": mode}),
        ):
            effective, _ = resolve_startup_runtime_settings(saved, _cfg())
            assert effective["joint_movement_clamp"] == mode
            assert effective["end_effector_movement_clamp"] == mode
    custom = _marked(
        {
            "joint_movement_clamp": "Custom",
            "joint_movement_clamp_custom_deg": 17.5,
            "end_effector_movement_clamp": "Custom",
            "end_effector_movement_clamp_custom_cm": 2.5,
        }
    )
    effective, _ = resolve_startup_runtime_settings(custom, _cfg())
    assert effective["joint_movement_clamp"] == "Custom"
    assert effective["joint_movement_clamp_custom_deg"] == 17.5
    assert effective["end_effector_movement_clamp"] == "Custom"
    assert effective["end_effector_movement_clamp_custom_cm"] == 2.5


# 9: restart preserves explicit selections.
def test_restart_preserves_explicit_selections(tmp_path):
    import yaml

    from launcher.launcher_settings_repository import LauncherSettingsRepository

    path = tmp_path / "config.yaml"
    repository = LauncherSettingsRepository(path)
    repository.save(
        LauncherSettings(
            joint_movement_clamp="Low",
            joint_movement_clamp_custom_deg=7.5,
            end_effector_movement_clamp="Custom",
            end_effector_movement_clamp_custom_cm=2.5,
            recording_enabled=False,
        ),
        detected_port="dummy",
    )
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert document.get("settings_schema") == 2
    first = repository.load()
    second = repository.load()
    assert first == second
    assert first.joint_movement_clamp == "Low"
    assert first.end_effector_movement_clamp == "Custom"
    assert first.end_effector_movement_clamp_custom_cm == 2.5


# 10/11: robot connect preserves; reconnect preserves.
def test_connect_and_reconnect_preserve_migrated_tuple():
    class FakeController:
        def __init__(self):
            self.clamps = []
            self.runtime = []

        def update_runtime_clamps(self, **kwargs):
            self.clamps.append(kwargs)
            return True

        def update_runtime_settings(self, **kwargs):
            self.runtime.append(kwargs)
            return True

    settings, _ = resolve_startup_runtime_settings(dict(LEGACY_RUNTIME_OFF), _cfg())
    controller = FakeController()
    assert apply_runtime_settings_to_controller(controller, settings, phase="pre-connect")
    assert apply_runtime_settings_to_controller(controller, settings, phase="post-connect")
    assert controller.clamps[0]["joint_movement_clamp"] == "Medium"
    assert controller.clamps[0]["end_effector_movement_clamp"] == "Medium"
    assert controller.clamps[1] == controller.clamps[0]
    assert controller.runtime[1] == controller.runtime[0]
    # Reconnect resolves the same tuple again.
    reconnected, _ = resolve_startup_runtime_settings(dict(LEGACY_RUNTIME_OFF), _cfg())
    assert reconnected == settings
    assert apply_runtime_settings_to_controller(controller, reconnected, phase="post-connect")
    assert controller.clamps[2] == controller.clamps[0]


# 12: partial unrelated runtime-setting updates preserve clamps.
def test_partial_updates_preserve_clamps_and_never_resurrect_legacy_off():
    cfg = _cfg()
    # Marked explicit Off survives a partial desktop/VR update.
    merged = merge_runtime_settings_preserving_clamps(
        {"workspace_scale": "2:1 (Delicate)"},
        _marked({"joint_movement_clamp": "Off", "end_effector_movement_clamp": "Off"}),
        cfg,
    )
    effective, _ = resolve_startup_runtime_settings(merged, cfg)
    assert effective["workspace_scale"] == "2:1 (Delicate)"
    assert effective["joint_movement_clamp"] == "Off"
    assert effective["end_effector_movement_clamp"] == "Off"
    # Marker-less legacy Off must not re-apply after migration.
    merged_legacy = merge_runtime_settings_preserving_clamps(
        {"workspace_scale": "2:1 (Delicate)"}, dict(LEGACY_RUNTIME_OFF), cfg
    )
    effective_legacy, _ = resolve_startup_runtime_settings(merged_legacy, cfg)
    assert effective_legacy["joint_movement_clamp"] == "Medium"
    assert effective_legacy["end_effector_movement_clamp"] == "Medium"
    # A fresh packet clamp is current-session intent and always wins.
    merged_fresh = merge_runtime_settings_preserving_clamps(
        {"joint_movement_clamp": "Off"}, dict(LEGACY_RUNTIME_OFF), cfg
    )
    assert merged_fresh["joint_movement_clamp"] == "Off"
    assert merged_fresh["end_effector_movement_clamp"] == "Medium"


def test_live_desktop_poll_helper_migrates_legacy_but_honors_marked_off():
    legacy_polled = apply_legacy_runtime_schema_migration(dict(LEGACY_RUNTIME_OFF))
    assert legacy_polled["joint_movement_clamp"] == "Medium"
    assert legacy_polled["end_effector_movement_clamp"] == "Medium"
    marked = _marked({"joint_movement_clamp": "Off", "end_effector_movement_clamp": "Medium"})
    polled = apply_legacy_runtime_schema_migration(marked)
    assert polled["joint_movement_clamp"] == "Off"
    assert polled["end_effector_movement_clamp"] == "Medium"


# 13: desktop UI desired/effective values agree (dashboard projection).
def test_dashboard_desired_and_effective_clamps_agree(tmp_path):
    import copy

    from launcher.headless_browser_supervisor import HeadlessBrowserSupervisor
    from launcher.supervisor_snapshot import project_supervisor_observation
    from launcher.runtime_telemetry import RuntimeTelemetry

    class Repository:
        def __init__(self):
            # Desired state after migrating the legacy config: Medium/Medium.
            migrated = launcher_settings_from_document(copy.deepcopy(LEGACY_CONFIG_OFF))
            self.value = migrated.updated(recording_enabled=False)

        def load(self):
            return self.value

        def save(self, value):
            self.value = value

    repository = Repository()
    supervisor = HeadlessBrowserSupervisor(
        config_path=tmp_path / "config.yaml",
        launch_server=lambda *_args: True,
        stop_server=lambda *_args: None,
        settings_repository=repository,
    )
    supervisor._write_runtime_settings_file()
    effective, _ = resolve_startup_runtime_settings(
        load_runtime_settings(tmp_path / "runtime_settings.yaml"), _cfg()
    )
    assert supervisor.settings.joint_movement_clamp == effective["joint_movement_clamp"] == "Medium"
    assert supervisor.settings.end_effector_movement_clamp == effective["end_effector_movement_clamp"] == "Medium"

    recording = Mock()
    recording.as_dict.return_value = {}
    observation = project_supervisor_observation(
        lifecycle={"status": "idle"},
        settings=supervisor.settings,
        recording=recording,
        runtime_telemetry=RuntimeTelemetry(),
        assignment=None,
        supported_commands=(),
        supported_reads=(),
        profile_requires_new_dataset=False,
        validation={"status": "idle"},
        selected_dataset=None,
        dataset_library=(),
        training_snapshot=None,
        trained_runs={},
        system_health=None,
        calibration=None,
        policy_snapshot=None,
        cameras=(),
        last_error=None,
        runtime_settings_state={"applied": dict(effective), "revisions": {}},
    )
    desired = observation["settings"]["desired"]
    applied = observation["settings"]["applied"]
    assert desired["joint_movement_clamp"] == applied["joint_movement_clamp"] == "Medium"
    assert desired["end_effector_movement_clamp"] == applied["end_effector_movement_clamp"] == "Medium"


# 14: Quest UI runtime-settings state agrees (server broadcast/merge).
def test_quest_server_state_agrees_with_migrated_clamps():
    from telerobot.server.websocket_server import WebSocketServer

    settings, _ = resolve_startup_runtime_settings(dict(LEGACY_RUNTIME_OFF), _cfg())
    server = WebSocketServer(use_ssl=False)
    server.set_runtime_settings_defaults(settings)
    assert server.runtime_settings_defaults["joint_movement_clamp"] == "Medium"
    assert server.runtime_settings_defaults["end_effector_movement_clamp"] == "Medium"

    owner = object()
    server._observation_owner = owner
    assert server._accept_runtime_settings(
        {
            "type": "runtime_settings",
            "workspace_scale": "1:1 (Normal)",
            "gripper_trigger_mode": "Press Trigger to Open",
            "motion_smoothing": "Balanced",
            "gripper_speed_mode": "Normal",
            "joint_movement_clamp": "Off",
            "joint_movement_clamp_custom_deg": 8.0,
            "end_effector_movement_clamp": "Low",
            "end_effector_movement_clamp_custom_cm": 3.0,
        },
        owner,
    )
    assert server.acknowledge_runtime_settings(
        owner, applied=True, expected_settings=server.last_runtime_settings
    )
    # The applied Quest packet becomes authoritative; broadcast merges it.
    assert server.runtime_settings_defaults["joint_movement_clamp"] == "Off"
    assert server.runtime_settings_defaults["end_effector_movement_clamp"] == "Low"

    # A later partial packet without clamps preserves the authoritative tuple.
    other = object()
    server._observation_owner = None
    assert server._accept_runtime_settings(
        {
            "type": "runtime_settings",
            "workspace_scale": "2:1 (Delicate)",
            "gripper_trigger_mode": "Press Trigger to Open",
            "motion_smoothing": "Balanced",
            "gripper_speed_mode": "Normal",
        },
        other,
    )
    assert "joint_movement_clamp" not in server._pending_runtime_settings[other]
