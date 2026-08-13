# TeLeRobot cleanup boundary

This freezes the functional boundary before the remaining launcher
extractions. The machine-readable command catalog is
`launcher/supervisor_contract.py`.

## Already Tk-free

- Server Start/Stop and cancellation ownership.
- Windows USB, camera bridge, camera-role and backend-process lifecycles.
- Camera profile while stopped, launcher toggles and teleoperation settings.
- Recording configuration and new/resume target validation.
- Dashboard/API/log ownership, Exit intent and disconnected-dashboard shutdown.

## Part 2: dataset and validation

Implemented by `DatasetWorkspaceService` and `DatasetValidationController`.
The headless dashboard now owns the project dataset library, confined selection,
safe import, automatic quick metadata/motion validation, deep validation,
cancellation and generation-safe result publication without Tk.

| Commands | Current desktop dependencies | Target owner |
| --- | --- | --- |
| `dataset.select`, `dataset.import_path` | Dataset path/status widgets and local discovery | Dataset workspace service |
| `validation.deep.start`, `validation.deep.cancel` | Progress labels, worker/process fields and summary rendering | Dataset validation controller |

The service owns paths, validation state and results. Desktop and browser
render the same plain state; neither owns filesystem or worker transitions.

## Part 3: advanced workflows

Implemented as Tk-free services: `TrainingCheckpointController`,
`PolicyPoseController`, `CalibrationService`, and `SystemHealthService`.
Training/checkpoint and maintenance services are composed into the headless
Windows application. Policy/pose/reset now use the signed backend-action
transport; the controller owns movement interlocks and stale-context rejection.

| Commands | Current desktop dependencies | Target owner |
| --- | --- | --- |
| `training.*` | Training controls, subprocess and progress parsing | Training controller |
| `checkpoint.*` | Selection widgets, metadata inspection and dataset association | Checkpoint service |
| `policy.*`, `server.reset_pose` | Policy process, pose interlocks and status labels | Policy controller |
| `calibration.*` | Dialog/status state and WSL file operations | Calibration service |
| `health.*` | Health widgets, repair commands and certificates | Health service |

Each controller exposes plain observation data and command results. Tk may
render those values but must not own subprocesses, files or interlocks.

## Part 4: final application lifecycle

The normal `Run_UI.bat` and installer template now launch the Tk-free Windows
entrypoint. Signed policy/pose/reset transport, controlled camera-profile
restart, orderly Exit and process restart are composed there. The obsolete
hidden-Tk browser owner loop has been removed; `Run_Desktop_UI.bat` remains the
explicit presentation fallback.

- Live camera-profile restart is coordinated through the Tk-free lifecycle.
- Process restart and orderly Exit are owned by the headless entrypoint.
- `Run_Desktop_UI.bat` remains an explicit recovery interface until the final
  hardware protocol passes; it is not part of the normal runtime path.

## Part 5: closure

The default composition exposes every command in the machine-readable catalog.
The configured WSL environment passes the complete automated suite, and
`docs/FINAL_HARDWARE_VALIDATION.md` records the remaining physical acceptance
test. No further code deletion was made merely to reduce line count: the
remaining desktop and `browser_only` branches are still used by the fallback
adapter or the Windows camera path.

## Safety contracts

- One serialized owner for hardware lifecycle and each worker subprocess.
- Stop latches synchronously while Start is at a bounded setup stage.
- Stale process identities and scan/shutdown generations cannot mutate a replacement session.
- Robot teleoperation remains fixed at 30 Hz and outside the supervisor loop.
- Camera metrics report distinct content, not negotiated or delivery fiction.
- Dataset failures discard only the active episode, never earlier episodes.
- Credentials, action secrets and camera tokens never enter public state or logs.

## Completion gate

Cleanup is complete only when all catalog commands have a Tk-free owner,
`Run_UI.bat` uses it, the desktop file contains presentation adapters rather
than duplicated workflows, automated regressions pass, and the final hardware
test protocol is ready. Hardware validation follows the code cleanup.
