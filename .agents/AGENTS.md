# TeLeRobot Agent Rules

This repository controls a real robot arm. Prefer small, reviewable changes and
fail closed whenever command authorization or process state is uncertain.

## Mandatory Safety Rules

- Never access robot hardware or send motor commands unless the user explicitly
  requests a supervised hardware test.
- Autonomous full-arm policy execution is permitted only when explicitly
  started by the user from the Training & AI UI. It must run through the
  backend-owned robot and camera connections, remain mutually exclusive with
  VR teleoperation, recording, reset, and other motor operations, and stop on
  Stop Policy, E-STOP, disconnect, camera failure, inference failure, or an
  invalid/non-finite action. Do not add an unattended auto-start path.
- Gripper-Only execution must remain exactly one explicitly confirmed, clamped
  command. It must contain exactly six `.pos` keys, hold all five arm joints at
  freshly read positions, and preserve finite-value, drift, acknowledgement,
  expiry, replay, and context checks.
- Preserve authenticated WebSocket motor dispatch and the VR/AI dispatch
  interlock. Backend messages must not bypass UI safety gates.
- The backend owns the robot connection. Inference helpers must not open a
  second robot connection.
- Do not change reset, calibration, E-STOP, VR control mapping, or robot motion
  behavior without first explaining the physical risk and receiving approval.
- Do not re-enable A/B base rotation.
- Do not remove calibration auto-accept in non-interactive launcher mode.
- Do not edit LeRobot site-packages.

## Camera Architecture

- Windows Camera Bridge runs on Windows, binds only to `127.0.0.1`, requires
  token authentication, and streams MJPEG.
- Each selected Bridge camera has its own process, localhost port, and token.
- Bridge URL cameras stay outside `duo_robot.cameras` in real-arm mode and are
  read through `LatestUrlCameraReader`.
- Direct WSL live inference must reuse backend-shared camera readers. Never
  reopen `/dev/video*` from an inference helper.
- Do not switch URL cameras back to snapshot polling or add WebRTC jitter-buffer
  hacks unless explicitly requested.
- Bridge processes and credentials must be cleaned up on failed startup,
  E-STOP, launcher close, and normal stop. Never expose tokens in logs, command
  lines, Git, or reports.

## Windows and WSL Boundary

- Launcher and Camera Bridge code run with Windows Python.
- Backend, training, validation, and inference commands run through WSL.
- Use `wsl.exe` explicitly for WSL operations. Do not assume Windows Python and
  WSL Python have the same dependencies.
- Keep process-tree cleanup bounded on both Windows and Linux sides.

## Destructive Operations and Local Data

- Do not delete, move, install, uninstall, reset, or overwrite local data unless
  the user explicitly requests that exact operation.
- Before deletion, distinguish project datasets under `datasets/` from training
  outputs under `/home/<wsl-user>/telerobot_outputs/train/`. Inventory and restate
  the exact resolved target before deleting it.
- For recursive Windows operations, verify the resolved target remains inside
  the intended directory and use native PowerShell with literal paths.
- Preserve machine-local `config.yaml`, `runtime_settings.yaml`, SSL material,
  calibration backups, datasets, checkpoints, and user scripts unless they are
  explicitly in scope.
- Never install packages or run setup/uninstall scripts without explicit
  approval.

## Git and Change Policy

- Work from a clean checkpoint and preserve unrelated user changes.
- Do not make broad rewrites or mix refactoring with behavior/safety changes.
- Use small commits for behavior changes and run syntax plus non-hardware tests
  after implementation.
- Keep datasets, checkpoints, runtime settings, tokens, logs, caches, and local
  debug artifacts out of Git.
- Do not introduce line-ending-only churn.

## Current Safety Checkpoint

- Treat the current branch HEAD as the authoritative checkpoint.
- Unauthorized WebSocket motor actions are blocked.
- Gripper authorization is signed, expiring, non-replayable, context-bound, and
  acknowledged with after-state drift checks.
- Arbitrary WebSocket `send_action` remains blocked. Supervised one-step
  execution retains its signed single-use protocol; autonomous rollout must
  use a separate backend-owned control path with explicit start/stop and the
  VR/AI motor-dispatch interlock.
- Desktop reset may only invoke the existing controller soft reset toward the
  pose captured at server startup. It must preview the exact target, block
  during recording or another motor operation, and require signed, expiring,
  non-replayable confirmation. Do not substitute a hard-coded pose.
- Saved checkpoint preprocessors/postprocessors are used for inference.
- E-STOP kills the backend before bounded helper cleanup.
- Training cancellation and helper launch/termination are synchronized.

## Known Issues and Near-Term Work

- Direct WSL multi-camera operation remains unreliable on some USB topologies.
- PC desktop video can be black because of local WebRTC ICE behavior; external
  devices are the meaningful display test.
- Hardware behavior still requires supervised regression testing after changes.
- Future launcher/inference modularization must be incremental and must not be
  combined with behavior changes.

When uncertain, stop and produce a focused plan or review instead of editing or
running hardware.
