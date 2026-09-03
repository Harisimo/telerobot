# TeLeRobot

VR teleoperation for SO-ARM101 arms using a Meta Quest headset.

## Current platform status

The supported hardware reference is Windows + WSL: Windows owns the cameras and
USB discovery, while the robot serial device and LeRobot backend run in WSL.
Native Linux has a working dashboard, lifecycle, device-identity, dataset, and
training path; dummy/no-camera operation is verified, but the first supervised
Ubuntu 24.04 robot-and-camera acceptance test is still required. Do not treat
native Linux hardware or policy timing as validated until that test is run.

The tested headset is Meta Quest 3 (Quest 2 is expected to work). All editions
currently require Python 3.12. Use exactly one platform edition; the Windows
installer is not a native-Linux installer, and the Linux installer refuses WSL.

## Installation and launch

### Windows + WSL (recommended hardware path)

Run the one-time installer from the project folder:

```text
Setup_TeLeRobot.bat
```

It creates the dedicated Windows launcher environment under `_runtime`, selects
or installs Ubuntu 24.04 for WSL, installs Python 3.12 and `usbipd-win` when
needed, installs the pinned LeRobot 0.6 environment in WSL, configures the
firewall, and generates the local HTTPS certificate. WSL itself is not enabled
silently; if it is missing, setup prints the official `wsl --install` and
restart instructions. Rerun setup after completing them. Setup is safe to rerun
after moving the checkout to another Windows computer.

Start the supervisor with `Run_UI.vbs` for a windowless launch. Use
`Run_UI.bat` when you need the full diagnostic console output; it is the
supported fallback, not a separate runtime. Both run the Tk-free browser
supervisor and perform a preflight before starting it. Direct
`python -m launcher.headless_windows_main` is an advanced diagnostic entrypoint
after the installer has created the environment.

Windows setup trusts its generated certificate for the current Windows user.
The Quest has its own certificate store and may still ask you to accept the
certificate once after it is regenerated. Use **Check System**, **Rebuild Local
Certificates**, or **Repair Project Link** from the dashboard for the matching
repair; project-link repair does not install missing packages or firewall rules.

To remove the Windows + WSL installation, run `Uninstall_TeLeRobot.bat`. It
stops this checkout's processes, removes the dedicated environments and
generated project settings, and reverses only setup-owned firewall, USB,
Python, usbipd, WSL, certificate-trust, and `.wslconfig` changes. Datasets,
checkpoints, calibration, and source files are preserved by default; the
uninstaller asks separately before deleting data. Unregistering a distro that
setup created requires an additional exact-name confirmation.

### Native Linux

On a native Ubuntu 24.04 filesystem (not `/mnt/...` and not WSL), run:

```bash
./Setup_TeLeRobot_Linux.sh
./Run_UI_Linux.sh --preflight
./Run_UI_Linux.sh
```

The installer creates `.venv`, installs the pinned CPU profile unless a working
NVIDIA driver is detected, generates HTTPS certificates, and adds the current
user to `dialout`/`video` only when needed. Use `--profile cpu` or
`--profile nvidia` to override automatic selection. The setup script does not
change camera, serial, firewall, or udev configuration. Log out and back in if
it added device-group membership. `./install/setup_linux.sh --dry-run` prints
the bounded plan without changing the host.

To remove the native installation while preserving project files:

```bash
./Uninstall_TeLeRobot_Linux.sh
```

### Configuration and calibration

The launcher writes the machine-local, ignored `config.yaml` from selected
robot, camera, teleoperation, and dataset settings. The runtime settings file
`runtime_settings.yaml` is also generated and can be changed live by the
launcher or WebXR UI. For an advanced direct backend run, provide a valid
`config.yaml` with the arm serial port, camera roles/indices, and optional
dataset section; normal users should configure these through the dashboard.

The first hardware run may request arm calibration. Follow the terminal
prompts, or use the browser's calibration JSON import/export/delete maintenance
actions. Import and delete require the robot server to be stopped; export is
read-only. Calibration maintenance does not start robot motion. See the
[LeRobot SO-101 calibration guide](https://huggingface.co/docs/lerobot/so101#calibration-video).

## Network and browser flow

The host and Quest must be on the same non-guest local network. The supervisor
opens the local dashboard at `https://127.0.0.1:8770`; its **Connect a headset
or another device** card shows the LAN dashboard address, QR code, and a WebXR
address. Use **Copy Dashboard**/the dashboard QR to open the Control Center on
another device, then start the robot server. Only after the server is ready,
use **Copy WebXR**/the WebXR QR to open the headset page (normally on port
8765). The WebXR page sends controller frames to the backend WebSocket on port
8080. Accept the self-signed certificate once on each device that does not
already trust it. No passkey or pairing token is required.

The dashboard exposes Control Center and Training & AI workflows: camera-role
scan and profiles, server start/stop, teleoperation settings, recording,
dataset selection/import/validation, training and checkpoint inspection,
policy controls, reset/pose workflows, calibration maintenance, health/repair,
logs, and restart/exit. A browser tab closing disconnects only that device. Use
**Exit TeLeRobot** to stop the complete program and all connected devices.

## Launcher and runtime architecture

The top-level entrypoints are platform-specific: Windows uses the `.bat`
launchers and native Linux uses the `_Linux.sh` launchers. Each setup and
uninstaller only manages resources recorded as created for its own edition.
Keep the internal `install/` directory because the visible scripts call it.

### Native Linux runtime notes

The native Linux dashboard and lifecycle are implemented. Dummy/no-camera
operation is verified; native serial and V4L2 hardware launch still requires
the first supervised Ubuntu 24.04 acceptance test. See the installation and
status notes above. The Linux uninstaller reverses only setup-created apt
packages and `dialout`/`video` memberships, and asks separately before deleting
datasets, checkpoints, or calibration.

The Linux setup script defaults to a read-only `--check`; the top-level setup
launcher invokes explicit `--install`. See the installation notes above for
the bounded `--dry-run` and CPU/NVIDIA profile options. Linux robot, camera,
recording, and 30 Hz hardware operation still require supervised acceptance.

The Linux dashboard can already enumerate V4L2 identities read-only and save
camera roles backed by stable `/dev/v4l/by-id` or `/dev/v4l/by-path` links.
At launch it re-resolves those identities and fails closed if a saved device is
missing or the serial selection is ambiguous.

Native policy rollout, dataset-derived pose movement, reset, health repair,
camera-profile restart, and application restart are wired through the same
dashboard safety contracts. Their no-hardware behavior is tested; robot motion
and native training results remain pending physical acceptance.

The shared dataset library is also enabled on Linux. Selecting or importing a
local dataset runs the existing quick motion audit natively, and the deeper
validation command no longer depends on `wsl.exe`. Offline training and
checkpoint inspection now use direct native processes with bounded process-
group shutdown. Their command/state paths are tested, but an actual clean-host
training run and policy rollout are still required.

Calibration JSON import, export, and deletion are available through the Linux
dashboard and are confined to LeRobot's native SO-follower calibration folder.
This is file maintenance only; no calibration motion is started by the
dashboard service.

The launcher now handles:

- scanning Windows USB devices with `usbipd`,
- assigning and persisting camera roles,
- attaching the robot arm to WSL while keeping cameras on Windows,
- running the Windows-native camera service with synchronized dataset sampling,
- generating/updating `config.yaml`,
- writing live runtime settings to `runtime_settings.yaml`,
- starting the WebXR/backend server,
- dataset recording, validation, training, and policy execution,
- unified Stop Server and bounded Windows/WSL process cleanup.

### Launcher folder layout

Launcher code is organized under:

```text
launcher/
```

Important launcher files:

```text
launcher/headless_windows_main.py Tk-free Windows supervisor entrypoint
launcher/headless_browser_supervisor.py Browser command and state owner
launcher/headless_windows_platform.py Physical Windows launch composition
launcher/camera_candidates.py     Windows usbipd camera candidate parsing
launcher/config_writer.py         config.yaml generation
launcher/log_filters.py           Launcher terminal log filtering
launcher/usb.py                   Robot usbipd / WSL USB helpers
```

Generated runtime files are stored in:

```text
_runtime/
```

### Camera capture and role assignment

On Windows, cameras stay under Windows ownership and are captured by the
Windows-native camera service. The robot serial adapter still uses `usbipd` to
reach the WSL backend.

Camera roles are selected once and then reused on later launches. The launcher
supports configurable resolution and frame rate, and dataset recording samples
the camera streams at the configured dataset rate.

Supported camera roles:

```text
right_wrist
left_wrist
workspace
side
overhead
disabled
```

Disabled cameras are not started by the Windows camera service and are not
written to `config.yaml`.

If many cameras are listed, resize or expand the assignment window to see all rows and the **Done** button.

The native V4L2 discovery path is retained for the planned Linux-native
version. See [ROADMAP.md](ROADMAP.md) for the migration sequence.

### Runtime teleop settings

The launcher and VR web UI can change runtime settings live:

- Workspace Scale: `1:1 (Normal)` or `2:1 (Delicate)`
- Gripper Trigger Mode: `Press Trigger to Close` or `Press Trigger to Open`
- Motion Smoothing
- Gripper Speed

These settings are written to:

```text
runtime_settings.yaml
```

This machine-local generated file is ignored by Git. The launcher creates or
updates it before starting the backend.

The running backend polls this file and applies changes without reconnecting the robot or cameras.

### Browser dashboard

The Windows supervisor hosts the browser interface at
`https://127.0.0.1:8770`. It provides the Control Center and Training & AI
workflows while the supervisor retains process lifecycle, hardware ownership,
and interlocks. Control and AI activity logs are kept separate.

Use **Copy Dashboard** or the local QR code to open the plain LAN dashboard on
a headset or another laptop on the same local network. The dashboard does not
require a passkey or pairing token. Because TeLeRobot uses a self-signed local
certificate, each new device may require accepting its browser's certificate
warning once.

Closing a browser tab disconnects only that device; it does not stop TeLeRobot
or another connected PC, Quest, or phone. Use **Exit TeLeRobot** in the browser
header to deliberately stop the complete program for every connected device.

Calibration JSON import, export, and deletion are available under **Show
Calibration Settings** in the browser. Stop the robot server before importing
or deleting calibration; export is read-only and remains available while it is
running. Normal teleoperation, recording, datasets, validation, training,
checkpoints, camera roles/settings, health checks, repair, dataset-derived pose
movement, and autonomous policy start/stop are also available in the browser.
The browser also accepts a host-local folder path for importing an external
dataset and for manually selecting a checkpoint, and it exposes the
same confirmed return-to-server-start-pose reset used by the robot backend.
Robot-motion actions show an explicit workspace-clearance confirmation and
then reuse the same supervisor-owned backend, interlocks, and stop paths.

To turn the installed environment off, run `Uninstall_TeLeRobot.bat`. After one
confirmation it stops this folder's processes, removes both dedicated virtual
environments and generated project settings, and reverses only firewall, USB,
Windows Python, usbipd, WSL package/distro, default-distro, and `.wslconfig`
changes recorded as setup-owned. Pre-existing shared resources are untouched.
The source tree, datasets, WSL training outputs, and robot calibration are
preserved by default because they are user work rather than installation
residue. The uninstaller asks separately whether to delete each data category.
If setup created the Ubuntu distro, unregistering that distro requires a
separate exact-name confirmation and is unavailable while either WSL data
category is being preserved.

## Developer Guide

TeLeRobot's runtime is layered. The Windows or native-Linux entry point builds
the platform composition and starts the supervisor; the supervisor owns process
lifecycle, dashboard commands, persisted settings, readiness checks, and
interlocks; the backend owns the connected robot, WebSocket protocol, reset
authorization, teleoperation, and policy motor sessions. Cameras are captured
by the platform camera service/readers, while the VR/WebXR client only sends
controller input and receives state. Recording converts backend observations
into LeRobot frames, closes episodes, and finalizes datasets. Validation audits
dataset metadata and motion/camera health. Training launches LeRobot 0.6.1 in a
bounded worker, and policy helpers inspect checkpoints and send only signed,
supervisor-authorized actions.

The 0.6.1 runtime refreshes LeRobot's validated dependency set, including
more resilient Feetech/leader reads, stricter quaternion checks, and the
multi-dimensional dataset-frame fixes used by newer optional policy tooling.
These are upstream improvements; this migration does not claim hardware
validation or enable any additional VLA rollout path.

### Platform boundaries and entry points

- Windows + WSL starts with `Setup_TeLeRobot.bat` and normally `Run_UI.vbs`
  (`Run_UI.bat` is the visible diagnostic fallback).
  `launcher/headless_windows_main.py` composes the Windows camera/USB layer,
  WSL backend and training processes, then
  `launcher/headless_browser_supervisor.py` serves the dashboard contract.
  Cameras remain native to Windows; the robot serial device and LeRobot
  backend are reached through WSL. A USB/usbipd failure is a device handoff
  failure, distinct from a headset or dashboard network disconnect.
- Native Linux starts with `Setup_TeLeRobot_Linux.sh` and
  `Run_UI_Linux.sh`. `launcher/linux_main.py` composes native serial, V4L2,
  backend, dataset, training, and dashboard services directly. It rejects a
  WSL-mounted checkout and does not use Windows camera or usbipd paths.
- `src/telerobot/cli.py` is the backend runtime entry point. Configuration is
  loaded by `src/telerobot/config.py`; camera and robot adapters are owned by
  the backend, not by the browser. `launcher/web_dashboard/` is the laptop
  control surface; `src/telerobot/web_ui/` is the headset/WebXR surface.

The normal control loop retains the configured 30 Hz robot command cadence.
Camera capture and WebRTC/WebXR delivery may run at a different rate: recording
uses the newest distinct camera samples and does not turn a repeated image into
a fresh frame. Do not infer control timing from camera FPS.

### Controller connection safety

Teleoperation input is owned by the WebSocket connection that supplies the
active Quest controller frames. Dashboard commands, runtime settings, reset
requests, dataset-pose requests, policy traffic, and observation probes do not
claim that ownership, and another connection cannot replace a fresh owner.

Controller freshness uses the server's monotonic clock rather than a client
timestamp. If no fresh frame arrives for 300 ms, or if the owning WebSocket
closes unexpectedly, the backend clears the retained observation and pauses new
teleoperation commands without resetting the arm, disconnecting the robot, or
changing the 30 Hz control-loop setting. It also clears the mapper's pose and
rotation references, wrist-roll accumulator, button latch, timing state, and
motion smoothing so stale relative motion cannot resume later.

The WebXR page emits controller packets at approximately 60 Hz while the
backend retains the configured 30 Hz robot-command cadence. Each packet also
carries a connection-local monotonic `sequence`; duplicate or out-of-order
packets are rejected. The packet is an incremental clutch contract: the
browser's grab-relative pose/yaw conversion and the backend's
`EEReferenceAndDelta` latch are both intentional stages, so a fresh grip after
input loss must first re-latch before motion resumes.

The wire shape is `{sequence, action, left, right}` where each hand contains
`pos[3]`, `rot[4]`, `joystickX`, `enabled`, `trigger`, `buttonA`, and
`buttonB`. Trigger `0.5` is the project’s hold-neutral value (the same value
used by disconnect/UI neutralization).

The configured `so100` arm type intentionally resolves to the shared SO-ARM101
kinematics implementation; `so101` is accepted as an explicit alias.

The WebXR **Disconnect** button sends an explicit intentional-disconnect marker
before closing the socket, so a normal user-requested disconnect is not reported
as controller loss. All reusable WebXR buttons also arbitrate the shared trigger:
while the controller ray is pressing a UI button, the gripper receives its
zero-motion value and remains at its current position. Releasing or cancelling
an ordinary button immediately restores normal trigger control; pressing the
trigger over empty space continues to control the gripper normally. Disconnect
ends the connection at the current gripper position and does not automatically
open or close it.

After a timeout or disconnect, an active controller frame is rejected until
the new owner first sends a neutral frame: sculpting/grip must be disabled and
the wrist-roll thumbstick must be inside its deadzone, and the trigger must be
at its 0.5 hold-neutral value. This neutral rearm avoids a pose/gripper jump
when control returns. A loss detected after a frame was fetched
also discards that frame before reset, recording, or robot-action handling. The
mechanism is source-independent groundwork for future controllers; smartphone
teleoperation itself is researched but is not currently implemented. Powered-
arm disconnect/reconnect behavior still requires supervised hardware
validation with the arm unloaded and the emergency stop reachable.

### Common modification points

Change platform composition in `launcher/*_main.py`, supervisor commands and
state in `launcher/headless_browser_supervisor.py` and
`launcher/supervisor_snapshot.py`, backend behavior in `src/telerobot/cli.py`
and `src/telerobot/server/websocket_server.py`, camera discovery/roles in
`launcher/camera_*`, `launcher/usb.py`, and the Linux device modules, and
browser presentation in the corresponding dashboard/WebXR files. Change
recording schema and episode lifecycle in `src/telerobot/dataset/` and
`src/telerobot/cli.py`. Add or change training policies only through the
central catalog and argument builder in `launcher/training_configuration.py`;
checkpoint compatibility and policy safety belong in `launcher/policy_runtime.py`,
`launcher/policy_pose_controller.py`, and `launcher/policy_pose_transport.py`.
The signed WebSocket policy protocol and its session interlocks are an
extension point; a new policy must not bypass them or call the robot directly.

### Dataset Fusion

In **Training & AI**, use **Dataset Fusion** to combine two or more local
datasets. Select two or more sources directly in the searchable Dataset
Explorer, check compatibility, then name the new dataset. Existing names are
rejected, not overwritten.

- **Keep all episodes** is the default: every source episode is included once.
- **Equalize source contribution** samples the same number of episodes from
  each source, limited by the smallest source. Sampling is reproducible; exact
  episode choices are recorded. Custom contribution counts are not exposed.
- LeRobot's own merge/split tools create an independent local dataset. Originals
  stay unchanged. Private staging is published only after a fast structural
  validation of metadata, Parquet files, and video containers. The separate
  **Run Deep Validation** action remains available when a full decoded-frame
  camera-freshness audit is wanted; it is intentionally not repeated during
  every fusion.
- `meta/telerobot_fusion.json` records the source names, episode counts,
  selections, tasks, creation time, and contribution mode. Quick and Deep
  Validation show the fused dataset's task list and provenance.
- Canonical LeRobot task associations are preserved, including sources that
  already contain multiple tasks. The result uses the ordinary training path;
  there is no separate fused-dataset training engine.

Same-task fusion is recommended for ACT/Diffusion. Mixed tasks are permitted,
but those policies do not use language to distinguish requested behavior.
Language-conditioned VLAs can use the preserved task instructions. Structural
compatibility does not prove that physical camera placement, calibration, or
joint meaning remained identical between recording sessions.

Implementation: `launcher/dataset_fusion.py` owns the operation lifecycle;
`scripts/fuse_datasets.py` runs the installed LeRobot dataset tools. Both platform
launchers use the same controller. Fusion does not change robot control,
teleoperation timing, model availability, or rollout safety gates.

### Policy choices

The training dashboard exposes the registry-backed choices below. ACT and
Diffusion are trained from the selected dataset with `--policy.type=act` or
`--policy.type=diffusion`; existing ACT/Diffusion workflows remain supported.
SmolVLA uses the pretrained `lerobot/smolvla_base` through
`--policy.path=lerobot/smolvla_base`. Pi0 uses
`lerobot/pi0_base` through `--policy.path=lerobot/pi0_base` and its
configured CUDA/bfloat16/compile/checkpointing options. The registry also owns
defaults, reference step counts, warnings, device/dtype hints, and rollout
availability, keeping UI metadata and command construction aligned.

Pi0.5 is available as `pi05` using `--policy.path=lerobot/pi05_base`, sharing
the Pi0 optional environment. Its catalog follows the pinned documented
default of batch 32 with a 3,000-step reference; Pi0.5 uses quantile statistics
by default, while relative actions are optional and need recomputed relative
statistics only when enabled. MolmoAct2 is available as `molmoact2`
using `--policy.path=lerobot/MolmoAct2-SO100_101-LeRobot` in its separate
`lerobot[molmoact2]` environment, following the documented batch-32,
10,000-step reference. The released SO-100/101 checkpoint expects `cam0`/`cam1` camera
renaming and its baked-in joint-frame calibration convention.

ACT and Diffusion need the base `lerobot[training]` environment. SmolVLA adds
Transformers, `num2words`, and Accelerate; Pi0 and Pi0.5 add Transformers and
SciPy; MolmoAct2 adds Transformers, SciPy, and PEFT.
Environment checks only inspect local prerequisites. Pretrained model weights
are not downloaded by the dashboard or preflight unless you explicitly choose
"Install dependencies + weights" in the policy install dialog; that optional
pre-download uses the shared Hugging Face cache associated with the runtime.
When weights are not
pre-downloaded, a selected pretrained training run fetches them automatically
the first time LeRobot training starts (lazy download via
<code>--policy.path=lerobot/smolvla_base</code> and friends), which remains the
default fallback. SmolVLA, Pi0, Pi0.5, and MolmoAct2 require image inputs,
`observation.state`, and a non-empty natural-language task. Pi0.5 uses the
gated PaliGemma tokenizer and Gemma weight terms; accept the Google terms and
authenticate with Hugging Face before training. MolmoAct2's released weights
do not carry an explicit license tag, so review the upstream terms before use.
The recording path
writes the configured `dataset.single_task` into each frame and validation/task
metadata is checked before VLA training. A missing task is a fail-closed VLA
error, not a reason to remove task-free ACT/Diffusion support.

The current policy rollout helper is intentionally available for compatible
ACT/Diffusion checkpoints only. SmolVLA, Pi0, Pi0.5, and MolmoAct2 are
recognized and inspected, but their 30 Hz chunked inference/buffering path
remains explicitly gated until
hardware timing and safe action delivery are verified. Checkpoint selection,
dataset compatibility, task presence, server session, signed authorization,
and the dataset-derived pose interlock all still apply before any policy action.

### Recording and automatic reset

Each fresh program launch enables dataset recording and disables both test
modes (dummy robot and no cameras). Other preferences remain saved. Stopping
and restarting the server within the same dashboard session keeps your choices.

Recording is an optional dataset configuration. `reset_after_recording` defaults
to enabled and is shown read-only to the WebXR client as auto-return state. On
Save or Discard, the active episode is closed first; only after a successful
close does the backend attempt the existing bounded reset to the server-start
pose. Disabling the setting skips that automatic reset but does not remove the
explicit, cooldown-protected reset action. If episode closing fails, reset is
not started; if reset fails after a successful save/discard, the completed
episode is preserved and the failure is reported.

### Validation and tests

**Run Deep Validation** checks the complete dataset through LeRobot's normal
loader. In addition to structure, dimensions, finite values, camera presence,
and frame readability, it reports each camera's post-encoding decoded distinct
FPS and exact post-encoding adjacent duplicate count/percentage, plus camera
averages. Lossy H.264 inter-frame quantization can make adjacent decoded frames
identical even when source images differed, so these values are visual evidence
after encoding, not camera/source freshness. Duplicate comparisons
are kept inside episode boundaries, and elapsed time is summed per episode, so a
timestamp reset or repeated image between two episodes is not misclassified.

These are truthful decoded-dataset measurements, not invented capture metrics.
Older/current LeRobot recordings do not persist the Windows camera reader's
source frame identity or capture timestamp, so Deep Validation explicitly marks
true source-camera freshness as unavailable. Live recording cadence remains the
authoritative source-level measurement when those identifiers were not stored.

The repository has broad hardware-free coverage for supervisor/API contracts,
Windows launch and camera/USB handoff, native-Linux preflight/device paths,
dataset roots and motion audits, camera cadence, episode save/discard/reset
ordering, WebSocket action authorization, policy pose/rollout interlocks,
training command/resume/checkpoint handling, settings/config writers, and
release hygiene. `tests/test_policy_pose_controller.py` covers the VLA rollout
gate; `tests/test_recording_episode_safety.py` covers close-before-reset and
the opt-out; `tests/test_training_configuration.py` covers registry arguments;
and `tests/test_controller_input_safety.py` plus
`tests/test_cli_input_safety.py` cover controller ownership, monotonic timeout,
disconnect cleanup, neutral rearming, mapper reset, fetched-frame discard, and
exactly-once loss handling.
Native Linux robot/camera operation still needs supervised physical acceptance,
SmolVLA/Pi0/Pi0.5/MolmoAct2 rollout remains hardware-untested by design, and the controller-loss
layer has hardware-free regression coverage but still needs its deliberate
powered-arm disconnect/reconnect test. Do not describe those paths as validated
until the required clean-host and timing tests have been run.
