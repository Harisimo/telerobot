# TeLeRobot

VR teleoperation for SO-ARM101 arms using a Meta Quest headset.

## Prerequisites

- ### A Meta Quest headset 
I only tested with Quest 3, but it should work with Quest 2 as well. If you have a different model and want to help support it, please open an issue or submit a PR!
- ### Python 3.11+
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

Telerobot requires a machine-local `config.yaml` at the project root. The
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

**The laptop and the VR headset must be on the same Wi-Fi network.**

Find your laptop's local IP address:

```bash
# macOS
ipconfig getifaddr en0
```

## Connecting the Headset

Open the Meta Quest browser and navigate to:

```
https://<YOUR_IP>:8765
```

Replace `<YOUR_IP>` with your laptop's local IP.

> Since the server uses self-signed SSL certificates, the browser will show a security warning on first connection â€” accept it to proceed.
---

## Updated Launcher Workflow

For the current Windows + WSL setup, first run the one-time installer:

```text
Setup_TeLeRobot.bat
```

It installs the Windows launcher packages, selects a compatible Ubuntu WSL
distribution, creates the locked LeRobot 0.6 environment under the current
WSL user's home directory, installs TeLeRobot, configures the required firewall
ports, and generates local HTTPS certificates. It is safe to rerun after moving
the project folder to another Windows computer.

After setup, the recommended way to start TeLeRobot is:

```text
Run_UI.bat
```

`Run_UI.bat` starts the Windows supervisor in the background and opens the
browser interface automatically. If the browser dashboard cannot start, the
desktop interface is shown as a fallback. You can also open the fallback
directly with:

```text
Run_Desktop_UI.bat
```

An experimental supervisor that has no Tk/desktop dependency is available as:

```text
Run_Headless_UI_Experimental.bat
```

It supports the browser dashboard, Windows camera scanning and role previews,
saved camera roles, backend Start/Stop, and orderly Exit. Until it has completed
a real robot-and-camera validation, keep `Run_UI.bat` as the normal launcher.
For the validation, confirm in order: camera role scan, server Start, both camera
streams, teleoperation at 30 Hz, one saved episode, server Stop, then dashboard
Exit. If any step fails, return to `Run_UI.bat` and retain the terminal log.

or directly:

```powershell
python launcher\launcher.py
```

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
launcher/launcher.py              Main GUI and launch orchestration
launcher/camera_prompt.py         Camera role assignment popup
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
workflows while continuing to route process lifecycle, hardware ownership, and
interlocks through the existing launcher. Their System Logs are kept separate,
matching the desktop interface.

Use **Copy Dashboard Link** to copy the plain LAN dashboard address for a phone,
headset, or laptop on the same local network. The dashboard does not require a
passkey or pairing token. Because TeLeRobot uses a self-signed local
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
same confirmed return-to-server-start-pose reset used by the desktop UI.
Robot-motion actions show an explicit workspace-clearance confirmation and
then reuse the same launcher-owned backend, interlocks, and stop paths as the
desktop UI.

To remove the installed environment, run `Uninstall_TeLeRobot.bat`. Existing
datasets and WSL training-output folders are not deleted by the uninstaller.
