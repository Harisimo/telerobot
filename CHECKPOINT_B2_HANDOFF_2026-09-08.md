# Checkpoint B2 — Validated Unified Movement Clamps

This checkpoint builds on B1 (`aa8f183f905a813e6313fcdb1279ab68b6352526`) and records the physically accepted unified movement-clamp implementation. The checkpoint tag is `checkpoint-b2-unified-clamps-2026-09-08`.

## Safety model

Both launch-time clamp settings use the same tiers and the same 30 Hz reference model:

| Mode | Joint movement clamp | End-effector movement clamp |
| --- | --- | --- |
| Off | Disabled (`max_relative_target=None`) | Per-tick step clamp disabled while workspace bounds remain active |
| Low | 5 degrees/tick at 30 Hz | 5 cm/tick at 30 Hz |
| Medium | 10 degrees/tick at 30 Hz | 10 cm/tick at 30 Hz |
| High | 20 degrees/tick at 30 Hz | 20 cm/tick at 30 Hz |
| Custom | One user value in degrees/tick at 30 Hz | One user value in cm/tick at 30 Hz |

The resolved per-tick value is:

`reference_value * 30 / configured_robot_frequency`

Only the configured target frequency is used; measured cadence and latency cannot loosen either clamp. The joint default remains **Off** for backward compatibility. The EE default is **High**, preserving the historical 0.20 m/tick behavior at 30 Hz.

The settings are persistent and restart-required. They are editable while the server is stopped, are not written to `runtime_settings.yaml`, and are not exposed as live WebXR controls. The joint clamp continues to use LeRobot's native `max_relative_target`; the EE clamp continues to use the existing `EEBoundsAndSafety` processor. No parallel clamp path was added, and the gripper remains nonrestrictive compatibility plumbing.

## Observability and accepted physical evidence

New Quest captures identify the configured frequency, both clamp modes, their 30 Hz reference values, and their resolved per-tick limits. Result samples preserve requested/live and sent joint actions and record actual EE processor pre/post targets without rerunning IK, FK, the processor, or robot I/O.

Accepted physical evidence:

- Joint Off / EE High at 30 Hz preserved the known-good baseline feel and recorded zero clamp events.
- Joint Medium produced 109 actual joint-clamp ticks.
- The combined diagnostic produced 449 EE-clamp ticks, 214 joint-clamp ticks, and 161 co-firing ticks.
- `quest_motion_20260907_222221`, Joint Off / EE Custom 0.5 cm at 30 Hz, produced 429 EE-clamp ticks, zero joint-action differences, and exact 5 mm limiting.
- Timing and recording integrity were accepted.

The associated local evidence folders are listed in `CHECKPOINT_B2_CAPTURE_MANIFEST_2026-09-08.md`. Capture data is intentionally excluded from Git and the checkpoint ZIP.

## Included reliability and UI work

- Unified stopped-only clamp controls, Custom-field presentation, persistence, refresh/reopen behavior, and edit-guard integration.
- Supervisor snapshot fixes that keep optional-policy/dashboard state authoritative and prevent blank or stale controls.
- Capture metadata, clamp-event recording, replay compatibility, and Teleop Performance counters.
- USB/IP startup timeout and cancellation repair: bounded WSL/usbipd waits, owned process-tree cleanup, and cancellation checks during attach, retry, and serial discovery.
- Camera-role confirmation startup cancellation cleanup and regression coverage.

## Known limitations

- EE Medium and every individual preset threshold were not all deliberately forced during physical testing. This is non-blocking: preset resolution and frequency normalization are covered by software tests, while the Custom 5 mm run directly validated actual EE-clamp independence and limiting.
- The separate C1 UI integration-test worktree has not been merged into this checkpoint.
- No push is part of this checkpoint.
