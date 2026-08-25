# Native Linux Portability Audit

Status: native Linux code-complete and no-hardware-verified; clean-host and hardware acceptance pending
Baseline: `e36ef2f` (`checkpoint: lifecycle and camera fixes pending hardware test`)  
Initial target: Ubuntu 24.04 LTS, x86-64, Python 3.12

Implementation progress:

- Portability audit: complete.
- Additive stable serial/V4L2 identity primitives and tests: complete.
- Pure read-only Linux preflight evaluator and tests: complete.
- Native config generation and supervised backend process owner: complete.
- Shared platform-neutral supervisor seam: complete with the Windows
  compatibility import retained and full regression coverage passing.
- Native dashboard composition: complete for dummy/no-camera mode.
- Native dummy/no-camera HTTPS/API smoke: two consecutive Start/Stop cycles
  passed through WebXR readiness and graceful process-group shutdown.
- Native robot and direct V4L2 camera launch: implemented with fail-closed
  identity resolution, but not yet hardware-validated or claimed. Recording
  follows the shared backend path. Native policy/reset transport is implemented
  behind the shared authorization and interlock controller. Offline
  dataset selection/validation and training/checkpoint command ownership are
  enabled; an actual native training run is not yet claimed.
- Stable Linux serial/camera role documents, exact inventory validation, and
  native config resolution: complete and fixture-tested without device access.
- Linux dashboard camera scan/assignment adapter: complete for read-only
  identity enumeration, stable role persistence, cancellation, expiry, and
  paused-start resumption. Assigned devices now feed the direct V4L2 backend;
  role-menu previews remain unavailable until hardware validation.
- CPU-only dependency derivation and bounded Linux setup entrypoint: complete
  and tested in check/dry-run mode. A reversible native uninstaller tracks only
  setup-created apt packages and device-group memberships. No installation or
  removal was executed; clean Ubuntu 24.04 validation remains required.
- Native dataset library, import, quick motion audit, and deep validation
  command composition: complete and no-hardware tested through the Linux
  dashboard owner. The direct commands also passed a real read-only motion
  audit and all 1,772 frames of a completed five-episode dataset.
- Native offline training/checkpoint composition: complete and no-hardware
  tested with direct argv, stable native paths, and bounded captured-process-
  group shutdown. A real training run on a clean native host remains required.
- Native calibration document import/export/deletion: complete and temporary-
  filesystem tested. Operations are confined to the SO-follower calibration
  directory, and the service never connects to or moves the robot.

## Scope and safety boundary

This audit identifies the smallest route from the current Windows + WSL
application to a native Linux edition. The work recorded here adds isolated
Linux-only primitives and tests. It does not install packages, access hardware,
change the Windows runtime, or claim Linux hardware support.

Until the Windows hardware checkpoint is accepted:

- existing Windows modules and shared runtime behavior remain frozen;
- Linux work must be new documentation, new Linux-only modules, and isolated
  unit tests;
- no Windows-to-generic rename or shared control-flow refactor is allowed;
- dataset, checkpoint, calibration, WebSocket authorization, reset, and motor
  behavior must remain unchanged.

## Executive finding

The native Linux port is feasible without replacing the web interface or the
teleoperation backend.

The backend in `src/telerobot/` already runs inside Linux under WSL, configures
V4L2 camera streams, accepts `/dev/video*` sources, opens the SO-100 serial
device, hosts WebXR, records LeRobot datasets, and owns robot motion. The main
porting work is therefore the outer control plane:

1. launch the backend as a native child instead of through `wsl.exe`;
2. discover the robot through stable Linux serial links instead of USBIP;
3. discover and persist cameras through stable V4L2 links instead of Windows
   indexes and MediaCapture identifiers;
4. replace Windows/WSL path conversion, health, restart, and process cleanup;
5. provide a Linux installer and preflight without duplicating the dashboard.

The existing browser dashboard and WebXR client should remain shared assets.
There is no reason to build a separate Linux UI.

## Measured launcher inventory

The `launcher/` Python package currently contains 53 files and approximately
11,828 lines. The following classification is architectural, not a claim that
every file in a category can be copied without tests.

| Classification | Files | Lines | Share | Meaning |
|---|---:|---:|---:|---|
| Reusable core | 19 | 3,348 | 28.3% | No required OS process or device ownership |
| Reusable after a narrow seam | 16 | 3,917 | 33.1% | Useful logic mixed with WSL/Windows command construction or names |
| Windows implementation | 16 | 4,420 | 37.4% | USBIP, WinRT/MSMF, Windows process, launcher, or preflight ownership |
| Existing Linux seeds | 2 | 143 | 1.2% | V4L2 discovery/validation code currently named for WSL |

This means a Linux port should not translate the Windows launcher file by
file. More than one quarter is already directly reusable, another third can be
reused behind a small process/device seam, and the Windows-specific third
should remain intact as the reference implementation.

## Module classification

### Reusable core

These modules are suitable for the Linux composition with little or no runtime
change:

- `browser_recording_target.py`
- `dataset_validation.py`
- `dataset_workspace.py`
- `headless_browser_app.py`
- `launcher_options.py`
- `launcher_settings.py`
- `log_filters.py`
- `maintenance_guard.py`
- `policy_pose_controller.py`
- `qr_code.py`
- `runtime_telemetry.py`
- `supervisor_api.py`
- `supervisor_contract.py`
- `supervisor_host.py`
- `supervisor_runtime.py`
- `supervisor_state.py`
- `training_configuration.py`
- `training_runs.py`
- `webxr_log_mirror.py`
- `launcher/web_dashboard/`
- `src/telerobot/web_ui/`

### Reusable logic with an OS seam

These modules contain valuable platform-neutral behavior but currently build
Windows/WSL commands, convert Windows paths, import Windows-named owners, or
assume Windows device metadata:

- `headless_browser_supervisor.py` hard-imports and constructs
  `WindowsSupervisorBackend`, and annotates `WindowsBackendProcess`.
- `browser_camera_coordinator.py` can reuse its workflow/state machine, but its
  candidate records currently carry Windows `busid` and `vidpid` concepts.
- `config_writer.py` writes WSL dataset roots and labels generated
  configuration as Windows-owned.
- `launcher_settings_repository.py` delegates to that Windows-oriented writer.
- `dataset_validation_controller.py`, `training_checkpoint_controller.py`,
  `training_runtime.py`, and `policy_runtime.py` construct WSL commands or WSL
  paths.
- `policy_pose_transport.py` launches helpers through `wsl.exe` and uses
  Windows process-tree cleanup.
- `calibration_service.py` operates on calibration files through WSL commands.
- `health_service.py` checks WSL, USBIP, and Windows-local dependencies.
- `restart_coordinator.py` launches a Windows successor and manages browser-tab
  refresh around that process.
- `instance_guard.py` has a Windows mutex and only a no-op non-Windows path.
- `process_runtime.py` provides `taskkill` and WSL `pkill` commands.
- `path_utils.py` only converts Windows drive paths to `/mnt/<drive>`.
- `windows_supervisor_backend.py` is functionally generic lifecycle logic but
  is named and documented as Windows-specific.

The first shared change after Windows validation should be small: inject the
backend command/process owner rather than teaching these modules to branch on
`sys.platform` throughout their implementations.

### Windows implementation to preserve

The following modules should remain Windows-specific and should not gradually
accumulate Linux branches:

- `headless_windows_main.py`
- `headless_windows_platform.py`
- `windows_backend_process.py`
- `windows_physical_runtime.py`
- `windows_launch_pipeline.py`
- `windows_camera_runtime.py`
- `windows_camera_bridge_pipeline.py`
- `windows_native_camera_setup.py`
- `windows_camera_indices.py`
- `windows_media_capture.py`
- `camera_bridge_windows.py`
- `camera_snapshot_windows.py`
- `benchmark_windows_cameras.py`
- `camera_candidates.py`
- `usb.py`
- `windows_preflight.py`
- `install/setup_windows.ps1`
- `install/uninstall_windows.ps1`
- `Run_UI.bat`

### Existing Linux seeds

- `src/telerobot/cli.py` already configures V4L2 with `v4l2-ctl`, accepts
  native video device paths, and contains a nonblocking direct-camera reader.
- `discover_wsl_cameras.py` already queries `/dev/video*` with `v4l2-ctl`.
- `validate_wsl_cameras.py` already validates live V4L2 delivery.
- `src/telerobot/config.py` accepts string camera paths and serial ports.
- The locked WSL environment already proves that the core Python application
  runs on Ubuntu with Python 3.12.

These are starting points, not yet a stable Linux device layer. In particular,
the discovery scripts use volatile `/dev/videoN` numbering and have almost no
dedicated Linux tests.

## Current and target runtime shapes

Current Windows reference path:

```text
Browser dashboard
    -> Windows supervisor
        -> usbipd robot attachment
        -> Windows camera bridge processes
        -> WSL backend process
            -> SO-100 serial device
            -> localhost MJPEG camera readers
            -> WebXR / recording / policy runtime
```

Target native Linux path:

```text
Browser dashboard (same assets and API)
    -> Linux supervisor
        -> native serial and V4L2 discovery
        -> native backend child process
            -> SO-100 serial device
            -> direct nonblocking V4L2 readers
            -> WebXR / recording / policy runtime
```

The backend must remain a supervised child rather than being folded into the
dashboard process. This preserves the current safety boundary, stop behavior,
crash isolation, and authoritative robot ownership.

## Minimal Linux device rules

### Robot serial device

Preferred identity order:

1. an existing `/dev/serial/by-id/*` symlink;
2. a configured exact path that resolves to a character device;
3. a single unambiguous `/dev/ttyACM*` or `/dev/ttyUSB*` fallback;
4. otherwise fail closed and ask the user to select a device.

The launcher must never silently choose the first device when multiple serial
adapters are present. The resolved stable link, not the transient `ttyACM0`
name, should be persisted.

### Cameras

Preferred identity order:

1. `/dev/v4l/by-id/*-video-index0` when available;
2. `/dev/v4l/by-path/*-video-index0` when hardware lacks a unique serial;
3. an explicitly selected `/dev/videoN` only as a session-local fallback.

Each candidate must be probed read-only and normalized to one capture node.
Metadata-only companion nodes must not appear as separate cameras. Role
persistence should store the stable symlink plus identifying metadata, then
resolve it again at startup.

The initial Linux target must preserve the existing eight-camera limit and
must not assume that multiple 640x480 streams fit on one USB controller.

### Permissions

Preflight should report, but not silently modify:

- membership/access for the `dialout` group or equivalent serial device rule;
- membership/access for the `video` group;
- missing `v4l2-ctl`, FFmpeg, OpenSSL, and required shared libraries;
- unavailable camera/serial paths;
- a port conflict on 8765, 8766-8767, 8770, or 8080 as applicable.

An installer may offer bounded group or udev changes only with explicit user
confirmation and clear logout/reboot guidance.

## Process and path rules

- Launch the backend with the selected virtual environment's Python directly;
  do not invoke a shell merely to activate a venv.
- Pass arguments as an argv list and use an explicit working directory.
- Keep the one-shot action secret in an owner-only temporary file and preserve
  its removal and redaction behavior.
- Request graceful shutdown with `SIGINT`, wait for dataset finalization, then
  use bounded `SIGTERM` and `SIGKILL` fallbacks for the captured process group.
- Never use broad `pkill -f telerobot` as the normal Linux shutdown path.
- Use native absolute paths for config, datasets, checkpoints, calibration,
  runtime settings, and outputs. Do not generate `/mnt/<drive>` paths.
- Preserve the exact local dataset directory naming and LeRobot repository ID
  rules so datasets remain compatible across Windows and Linux.

## Packaging findings

- `install/requirements-wsl-lock.txt` remains the exact proven application
  baseline, but must not be installed directly on CPU-only Linux because it
  includes 20 CUDA/framework packages. `install/linux_cpu_profile.py` now
  validates that baseline, removes the CUDA stack, and keeps the PyTorch CPU
  wheel pins separate so they can only come from the official CPU index.
- `pyproject.toml` does not describe the complete runtime environment; the
  installer currently depends on the explicit lock.
- The current WSL setup already installs the relevant Ubuntu system packages:
  Python, venv/pip, `v4l-utils`, OpenSSL, FFmpeg, `libgl1`, and
  `libglib2.0-0`.
- A Linux installer should initially support one tested distribution and one
  CPU-safe dependency profile. GPU training profiles should be a later,
  explicit choice.
- The README refers to `config.example.yaml`, but no tracked example config is
  currently present. A sanitized cross-platform example is required before a
  distributable Linux folder is produced.

## Smallest proposed Linux module set

Do not mirror all sixteen Windows modules. Begin with six focused Linux files:

1. `linux_devices.py` — pure serial/V4L2 enumeration, stable identity, and role
   resolution.
2. `linux_config_writer.py` — native paths and V4L2 camera configuration.
3. `linux_backend_process.py` — direct child launch and process-group shutdown.
4. `linux_platform.py` — short ordered start/stop composition using the three
   services above.
5. `linux_preflight.py` — read-only dependency, permission, certificate, port,
   and device checks.
6. `linux_main.py` — browser supervisor composition and application lifetime.

Installation is bounded in `install/setup_linux.sh`: read-only check is the
default, dry-run prints the exact scope, and mutation requires `--install`.
The script refuses a WSL-mounted checkout for installation and never changes
device groups, udev, the firewall, or hardware. Systemd service management is
not required for the first version; an explicit launcher keeps lifetime
behavior aligned with Windows.

## Staged implementation plan

### Stage A — safe before Windows hardware acceptance

All work is additive:

1. Add pure `linux_devices.py` discovery and identity functions.
2. Add fixture-driven tests for zero, one, duplicate, ambiguous, missing, and
   stale serial/camera devices.
3. Add a read-only `linux_preflight.py` data model with injected filesystem and
   command probes.
4. Add tests; do not run setup or touch `/dev` automatically.

This stage can proceed while Windows files remain frozen.

### Stage B — after Windows hardware acceptance

Allow one small shared seam checkpoint:

1. remove the Windows process-owner type/name dependency from
   `HeadlessBrowserSupervisor`;
2. inject platform-specific backend, health, restart, config, training, and
   calibration command builders;
3. prove the Windows composition produces the same commands and lifecycle
   events before and after the seam;
4. commit this mechanical change separately from Linux behavior.

Implementation note: the narrow adapter/settings seam is now complete and its
Windows compatibility was verified by the complete no-hardware suite. No
Windows hardware, camera, or motor behavior changed.

### Stage C — native Linux composition

1. Add native config writing and backend process ownership.
2. Start the dashboard in dummy/no-camera mode.
3. Exercise start, stop, restart, absence shutdown, and WebXR reachability.
4. Add native camera discovery and role selection.
5. Perform supervised robot and camera tests only after the simulated gate.

Implementation progress: items 1-4 are complete in code, including a real
dummy/no-camera HTTPS dashboard/API lifecycle smoke, stable device identity,
dashboard scan/assignment, role persistence, and direct native backend
configuration. Live stream and robot behavior remain unclaimed until item 5 is
performed with supervised hardware.

### Stage D — packaging and hardware matrix

1. Create a CPU-safe Linux dependency profile and installer. **Complete;**
   check/dry-run paths verified, reversible ownership cleanup implemented,
   installation deliberately not executed here.
2. Validate Ubuntu 24.04 installation on a clean machine.
3. Validate serial persistence and one camera, then two cameras.
4. Validate 30 Hz teleoperation, distinct camera cadence, recording
   finalization, datasets, training, and policy interlocks.
5. Create a separate Linux release checkpoint and archive.

## Acceptance gates

No stage may claim completion without its gate:

- **Additive foundation:** pure Linux discovery/preflight tests pass and the
  Windows working tree is otherwise unchanged.
- **Shared seam:** complete non-hardware suite passes and the Windows command,
  state, and shutdown contracts are byte-for-byte or structurally equivalent.
- **Linux dummy mode:** dashboard lifecycle and WebXR startup pass without
  hardware.
- **Linux cameras:** role persistence survives enumeration changes and all
  enabled streams deliver fresh frames.
- **Linux robot:** supervised teleoperation remains fixed at 30 Hz and all
  existing motor interlocks remain active.
- **Linux recording:** saved videos, Parquet metadata, episode numbering, and
  distinct-frame reporting remain compatible with the Windows datasets.

## Recommended next checkpoint

Run the bounded installer on a clean native Ubuntu 24.04 environment, then run
preflight and the dummy/no-camera lifecycle smoke there. Next validate one arm
and one camera, then two cameras, before teleoperation and recording. Those
clean-host and hardware results must not be inferred from WSL tests.
