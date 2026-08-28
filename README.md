# TeLeRobot

VR teleoperation for SO-ARM101 arms using a Meta Quest headset.

## Prerequisites

- ### A Meta Quest headset 
I only tested with Quest 3, but it should work with Quest 2 as well. If you have a different model and want to help support it, please open an issue or submit a PR!
- ### Python 3.12
- ### [Poetry](https://python-poetry.org/) for dependency management:
```bash
curl -sSL https://install.python-poetry.org | python3 -
``` 
> and add Poetry's bin directory in to your PATH environment variable (as suggested by the installer) 

## Install

Move to the project directory and install dependencies:
```bash
poetry install
```

## Generate SSL certificates (required for HTTPS/WebRTC):

```bash
mkdir -p ssl_cert && openssl req -x509 -newkey rsa:4096 -keyout ssl_cert/server.key -out ssl_cert/server.crt -days 365 -nodes -subj '/CN=localhost'
```

## Configuration

TeLeRobot requires a machine-local `config.yaml` at the project root. The
Windows launcher generates this ignored file from the selected robot, camera,
and dataset settings before starting the backend.

### Port and camera index settings(mandatory)
At minimum, update the `port` field(s) under `arms` to match your robot's serial port, and the `index` field(s) under `cameras` to match your connected cameras.

#### Dataset recording settings (optional)
To record episodes to a LeRobot dataset, uncomment the `dataset` section and update the fields as follows:
- `dataset.repo_id` â€” the Hugging Face Hub repo where the dataset will be stored (e.g. `your-username/vr-episodes`)
- `dataset.single_task` â€” a string describing the task being performed in the recorded episodes (e.g. "Pick and place the cube")
- `dataset.push_to_hub` â€” set to true to automatically push the dataset to Hugging Face Hub on save. Run the following command to log in to your Hugging Face account before starting telerobot if you want to use this feature:
``` bash
huggingface-cli login
```

When Dataset Recording is enabled, the browser confirms both the dataset name and
task instruction before creating a new recording dataset. Resuming an existing
dataset shows its task from LeRobot's canonical task metadata and does not allow
that task to be changed; use a new dataset name for a different instruction.

#### Other notable settings (optional):
- `regularization` â€” adjust to increase/decrease the smoothness of the robot's motion (higher = smoother but less responsive) A regularization of 3.0e-3 or 4.0e-3 should allow you to move the controller fast all the way to the edge of it's reach without the arm shaking, but it also means that the arm will be less responsive to small controller movements.
- `end_effector_step_sizes` â€” adjust to increase/decrease the robot's reach compared to the VR controller's movement (with values of { x: 0.8, y: 0.8, z: 0.8 }, the robot's end effector will move 80cm when you move the controller by 1m)

## Usage

```bash
poetry run telerobot
```

To use a custom config file:

```bash
poetry run telerobot -c path/to/config.yaml
```

## Calibration
The first time you run telerobot, the arms will be in calibration mode. Follow the instructions in the terminal and move the arm to the middle of it's range and press enter. Then move each joint to the max and min positions and press enter. Do this for each arm.

For a more detailed explanation of the calibration process, see [this video from LeRobot](https://huggingface.co/docs/lerobot/so101#calibration-video).

## Network Setup

**The Windows laptop and VR headset must be on the same non-guest Wi-Fi
network.** The installer creates the local firewall rules and HTTPS
certificate used by the dashboard and WebXR page.

## Connecting the Headset

Start `Run_UI.bat`, expand **Connect a headset or another device**, and scan the
Dashboard or WebXR QR code. The same panel shows the addresses and whether the
dashboard, robot server, WebXR page, cameras, and robot are ready. Since the
server uses a self-signed local certificate, accept the browser warning once on
each new device. If the address is unreachable, run **Check System** or
**Rebuild Local Certificates** from the dashboard. **Repair Project Link**
repairs only the connection between this folder and the existing WSL
environment; rerun `Setup_TeLeRobot.bat` for missing Windows packages or
firewall rules.
---

## Updated Launcher Workflow

### Choosing an edition

The top-level entry point is the platform choice. Windows users run the `.bat`
files; native Linux users run the `_Linux.sh` files. Each setup and uninstaller
is deliberately limited to its own edition, and each uninstaller reverses only
resources recorded as created by that edition. The native Linux installer
refuses WSL because Windows camera and USB integration require the Windows +
WSL edition.

If only one edition is wanted, its unused top-level setup, run, and uninstall
entry points may be moved or deleted without affecting the other edition. Keep
the internal `install/` directory because the visible entry points call it.

For the current Windows + WSL setup, first run the one-time installer:

```text
Setup_TeLeRobot.bat
```

It creates a dedicated Windows launcher environment under `_runtime`, selects a
compatible Ubuntu WSL distribution (installing Ubuntu 24.04 when needed),
installs Python 3.12 and usbipd-win when absent, creates the locked LeRobot 0.6 environment
under the current WSL user's home directory, installs TeLeRobot, configures the
required firewall ports, and generates local HTTPS certificates. Setup records
which system resources it created and the original Windows/WSL settings so the
uninstaller can reverse them. It is safe to rerun after moving the project
folder to another Windows computer. The Windows WSL platform itself is the one
prerequisite setup does not enable automatically; if it is absent, setup gives
the official `wsl --install` and restart instructions, then continues safely
when rerun.

Windows setup also trusts TeLeRobot's generated HTTPS certificate for the
current Windows user, and Windows uninstall removes that exact certificate only
when setup added it. This avoids repeated certificate warnings in browsers that
use the Windows certificate store. The Quest has its own certificate store, so
its browser must still accept the local TeLeRobot certificate once whenever the
certificate is newly generated. If Firefox was configured not to use Windows
certificates, enable its setting to automatically trust third-party root
certificates installed in the operating system.

After setup, the recommended way to start TeLeRobot without a brief console
flash is:

```text
Run_UI.vbs
```

`Run_UI.vbs` is a standard Windows Script Host wrapper around `Run_UI.bat`.
It starts the Tk-free Windows supervisor without a console window and shows a
clear repair message if launch fails. `Run_UI.bat` remains the visible
diagnostic fallback with the full error; a BAT file itself necessarily uses a
console host. Before the hidden process starts, the launcher checks the dashboard
files, PyYAML, and the local certificate/key pair; a failed check remains
repairable instead of silently disappearing. For validation, confirm in
order: camera
role scan, server Start, both camera streams, teleoperation at
30 Hz, one saved episode, server Stop, then dashboard Exit. If the dashboard
workflow fails, enable technical logs and retain the Activity Log output.
The complete physical acceptance procedure is in
[`docs/FINAL_HARDWARE_VALIDATION.md`](docs/FINAL_HARDWARE_VALIDATION.md).

or directly:

```powershell
python -m launcher.headless_windows_main
```

### Native Linux status

The native Linux dashboard and process lifecycle are implemented. Dummy/no-
camera lifecycle is verified; native serial and V4L2 hardware launch is enabled
with stable identity resolution but still requires its first supervised Ubuntu
hardware acceptance test. Install the environment on Ubuntu 24.04 with:

```bash
./Setup_TeLeRobot_Linux.sh
```

Then run the read-only readiness report:

```bash
./Run_UI_Linux.sh --preflight
```

Or start the Linux dashboard:

```bash
./Run_UI_Linux.sh
```

To remove the native Linux installation while preserving the program files:

```bash
./Uninstall_TeLeRobot_Linux.sh
```

The uninstaller reverses only apt packages and `dialout`/`video` memberships
recorded as setup-created. It separately asks whether to delete datasets,
training checkpoints, and robot calibration; all data choices default to No.

The Linux checkout must live on a native Linux filesystem and use Python 3.12.
Inspect the bounded CPU-only setup without changing the machine:

```bash
./install/setup_linux.sh --dry-run
```

The internal setup script defaults to a read-only `--check`; the friendly
top-level setup launcher invokes its explicit `--install` mode. It installs a
pinned NVIDIA profile when a working NVIDIA driver is detected, otherwise the
CPU-only profile. An explicit `--profile cpu` or `--profile nvidia` can override
automatic selection. Setup generates the local HTTPS certificate and
adds the current user to `dialout`/`video` only if needed. It does not change
camera, serial, robot, firewall, or udev settings. A
clean Ubuntu 24.04 installation test is still required before calling this a
supported Linux release.
Linux robot, camera, recording, and 30 Hz hardware operation remain unclaimed
until that supervised validation; the Windows edition remains the supported
hardware reference.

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
dataset metadata and motion/camera health. Training launches LeRobot 0.6.0 in a
bounded worker, and policy helpers inspect checkpoints and send only signed,
supervisor-authorized actions.

### Platform boundaries and entry points

- Windows + WSL starts with `Setup_TeLeRobot.bat` and `Run_UI.bat`.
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
disconnects, the backend clears the retained observation and pauses new
teleoperation commands without resetting the arm, disconnecting the robot, or
changing the 30 Hz control-loop setting. It also clears the mapper's pose and
rotation references, wrist-roll accumulator, button latch, timing state, and
motion smoothing so stale relative motion cannot resume later.

After a timeout or disconnect, an active controller frame is rejected until
the new owner first sends a neutral frame: sculpting/grip must be disabled and
the wrist-roll thumbstick must be inside its deadzone. This neutral rearm avoids
a pose jump when control returns. A loss detected after a frame was fetched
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

### Training and policy choices

The training dashboard exposes the registry-backed choices below. ACT and
Diffusion are trained from the selected dataset with `--policy.type=act` or
`--policy.type=diffusion`; existing ACT/Diffusion workflows remain supported.
SmolVLA uses the pretrained `lerobot/smolvla_base` through
`--policy.path=lerobot/smolvla_base`. Pi0 uses
`lerobot/pi0_base` through `--policy.path=lerobot/pi0_base` and its
configured CUDA/bfloat16/compile/checkpointing options. The registry also owns
defaults, reference step counts, warnings, device/dtype hints, and rollout
availability, keeping UI metadata and command construction aligned.

ACT and Diffusion need the base `lerobot[training]` environment. SmolVLA adds
Transformers, `num2words`, and Accelerate; Pi0 adds Transformers and SciPy.
Environment checks only inspect local prerequisites. Pretrained model weights
are not downloaded by the dashboard or preflight unless you explicitly choose
"Install dependencies + weights" in the policy install dialog; that optional
pre-download uses the shared Hugging Face cache associated with the runtime.
When weights are not
pre-downloaded, a selected pretrained training run fetches them automatically
the first time LeRobot training starts (lazy download via
<code>--policy.path=lerobot/smolvla_base</code> and friends), which remains the
default fallback. SmolVLA and Pi0 require image inputs,
`observation.state`, and a non-empty natural-language task. The recording path
writes the configured `dataset.single_task` into each frame and validation/task
metadata is checked before VLA training. A missing task is a fail-closed VLA
error, not a reason to remove task-free ACT/Diffusion support.

The current policy rollout helper is intentionally available for compatible
ACT/Diffusion checkpoints only. SmolVLA and Pi0 are recognized and inspected,
but their 30 Hz chunked inference/buffering path remains explicitly gated until
hardware timing and safe action delivery are verified. Checkpoint selection,
dataset compatibility, task presence, server session, signed authorization,
and the dataset-derived pose interlock all still apply before any policy action.

### Recording and automatic reset

Recording is an optional dataset configuration. `reset_after_recording` defaults
to enabled and is shown read-only to the WebXR client as auto-return state. On
Save or Discard, the active episode is closed first; only after a successful
close does the backend attempt the existing bounded reset to the server-start
pose. Disabling the setting skips that automatic reset but does not remove the
explicit, cooldown-protected reset action. If episode closing fails, reset is
not started; if reset fails after a successful save/discard, the completed
episode is preserved and the failure is reported.

### Validation and tests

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
SmolVLA/Pi0 rollout remains hardware-untested by design, and the controller-loss
layer has hardware-free regression coverage but still needs its deliberate
powered-arm disconnect/reconnect test. Do not describe those paths as validated
until the required clean-host and timing tests have been run.
