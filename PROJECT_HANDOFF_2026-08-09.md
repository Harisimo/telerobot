# TeLeRobot Project Handoff — 2026-08-09

## Executive summary

TeLeRobot is a Windows + Ubuntu WSL VR teleoperation system for an SO-ARM101 arm using a Meta Quest headset. It combines a Windows supervisor and camera layer with a Python backend in WSL. The system currently supports real-time 30 Hz arm control, Windows-native multi-camera capture, browser and desktop control interfaces, LeRobot dataset recording and validation, policy training, and policy rollout.

This document describes the repository at Git tag `checkpoint-2026-08-09`. The safest way to give the project to another assistant is to provide this report, the checkpoint ZIP, and the public fork/commit link if the checkpoint has been pushed.

## Non-negotiable behavior

- The teleoperation control loop must remain at 30 Hz. Timing deviations can make the physical arm erratic.
- Use Windows Media Foundation (MSMF) for Windows cameras. DirectShow has been unreliable on this hardware.
- Cameras remain owned by Windows; the robot serial adapter is attached to WSL.
- Preserve persistent multi-camera role assignment, WebXR, dataset compatibility, and existing safety interlocks.
- Prefer small, reversible changes with focused tests and a physical smoke test for hardware-related changes.
- Do not simplify by silently removing working features.

## Repository and checkpoint

- Local branch: `codex/lerobot-0.6-migration`
- Fork remote: `https://github.com/Harisimo/telerobot.git`
- Upstream remote: `https://github.com/vladfatu/telerobot.git`
- Checkpoint tag: `checkpoint-2026-08-09`
- Python package version: `0.1.0`
- Python target: 3.12 in the current Windows/WSL installation
- LeRobot runtime target: 0.6.0

The ZIP checkpoint is created with `git archive`, so it contains the exact committed project state and excludes `.git`, local datasets, `_runtime`, generated machine configuration, virtual environments, and other ignored runtime data.

## Architecture

### Windows supervisor

`launcher/launcher.py` is the central orchestrator and desktop fallback UI. It owns:

- startup and shutdown sequencing;
- USBIP and WSL coordination;
- camera discovery, role assignment, and bridge lifecycle;
- generation of `config.yaml` and `runtime_settings.yaml`;
- browser dashboard state and commands;
- dataset, training, policy, and validation process management;
- safety interlocks and bounded process cleanup.

Related modules under `launcher/` separate camera parsing/snapshots, configuration writing, USB helpers, process runtimes, training, policy execution, dataset validation, supervisor state/API, restart handoff, and instance guarding.

### Browser dashboard

`launcher/web_dashboard/` contains the Windows supervisor dashboard. It is normally available locally at:

`https://127.0.0.1:8770`

The dashboard provides Control Center and Training & AI workflows. Remote trusted devices can use a paired LAN link. Authentication is exchanged for a secure HTTP-only session cookie, and the credential is removed from the address bar.

### WSL backend and teleoperation

`src/telerobot/cli.py` loads configuration, initializes the arm/cameras, manages dataset recording, and runs the teleoperation loop. The loop is paced from `cfg.fps`, normally 30 Hz, using precise sleep based on each iteration's elapsed time. Recent camera and dashboard fixes did not alter this timing.

Important backend areas:

- `src/telerobot/controller/`: kinematics, VR pose processing, smoothing, and motion presets.
- `src/telerobot/server/webxr_server.py`: HTTPS/WebXR/WebRTC server, LAN port 8765.
- `src/telerobot/server/websocket_server.py`: headset/control messages and safety handling, port 8080.
- `src/telerobot/dataset/`: LeRobot dataset recording.
- `src/telerobot/web_ui/`: Quest WebXR client.

### Windows camera bridge

`launcher/camera_bridge_windows.py` captures cameras through OpenCV MSMF. Each enabled camera role gets a localhost-only authenticated MJPEG endpoint. WSL reads these streams through generated camera URLs.

Supported roles include `right_wrist`, `left_wrist`, `workspace`, `side`, `overhead`, and `disabled`. Saved roles are reused when the detected camera indexes still match. Snapshots and the browser assignment prompt are only needed when cameras are unknown or the saved mapping no longer matches.

The current proven profile is 640×480 at a requested/recording rate of 30 FPS. Displayed ingress measurements are real measured values, not merely requested settings.

## Setup and normal workflow

1. Run `Setup_TeLeRobot.bat` once, or rerun it for installation repair.
2. Start the browser-first supervisor with `Run_UI.bat`.
3. Use `Run_Desktop_UI.bat` if the browser dashboard cannot start.
4. Select Start Server.
5. The launcher checks saved camera roles before taking snapshots. If required, assign roles in the browser and continue.
6. The robot serial adapter is attached to WSL; cameras stay on Windows.
7. Windows camera bridges start, followed by the WSL backend.
8. On the Quest, open `https://<laptop-LAN-IP>:8765` and accept the self-signed certificate warning if prompted.

The laptop and Quest must be on the same LAN/Wi-Fi. Guest-network client isolation can prevent connection even if the laptop itself is configured correctly.

Required Windows inbound TCP rules are:

- 8765: Quest WebXR/HTTPS;
- 8080: backend WebSocket/control traffic;
- 8770: supervisor dashboard.

## Generated and private local state

The following are machine-specific and intentionally omitted from the Git ZIP:

- `config.yaml`: generated robot, camera, and dataset configuration;
- `runtime_settings.yaml`: live workspace scale, trigger, smoothing, and gripper settings;
- `_runtime/`: saved camera mappings, process/session state, and temporary credentials;
- `datasets/`: recordings and derived data;
- locally generated TLS material and other ignored installation artifacts.

Do not paste live camera tokens, private keys, Hugging Face credentials, or personal datasets into a public chat or repository.

## Current functional state

The following have been demonstrated during recent physical testing:

- real SO-101 VR teleoperation works;
- the Quest can connect to the WebXR server;
- two Windows cameras can operate near the 30 FPS target at 640×480;
- persistent browser camera-role selection works;
- dataset recording can be enabled from the launcher;
- browser and desktop server start/stop flows work.

The most recent changes address three restart/UI problems:

1. Camera restart reliability: the bridge now has an authenticated localhost `/shutdown` endpoint. The launcher requests graceful shutdown and waits for MSMF to release the capture handle before reopening. Termination and kill remain bounded fallbacks.
2. Quest LAN access: the Windows firewall rules for ports 8765, 8080, and 8770 were restored. Firewall detection now uses non-admin `netsh`; non-elevated `Get-NetFirewallRule` incorrectly hid valid local rules on this laptop.
3. Stable telemetry display: loop/camera FPS now updates in a dedicated fixed status area in both desktop and browser interfaces instead of repeatedly becoming the final log line and disturbing text selection.

Focused verification for these changes: 129 tests passed and 1 platform-specific test was skipped. The next physical verification should perform Start → Stop → Start twice, confirm both cameras reopen, and reconnect the Quest from the same Wi-Fi.

## Known risks and constraints

- MSMF camera release is driver- and hardware-sensitive. A blocked `VideoCapture` open can still occur if another application owns the camera or Windows Camera Frame Server is wedged.
- Do not switch to DirectShow as a generic fallback; it has consistently failed in this setup.
- Self-signed HTTPS requires certificate acceptance on each new client device.
- Windows firewall, third-party security software, VPN routing, or Wi-Fi client isolation can block LAN access.
- `launcher/launcher.py` remains large and cross-cutting. Refactor incrementally, retaining one owner for startup/shutdown and safety state.
- Hardware-affecting changes require a physical smoke test even when unit tests pass.
- The repository includes `PRE_LINUX_SLIMMING_RECOMMENDATIONS.md`, which proposes cleanup before the planned Linux-native transition. Treat it as recommendations, not permission to remove features wholesale.

## Testing

Tests are under `tests/` and primarily use `unittest`. The existing WSL environment can run focused files with:

```text
wsl.exe -d Ubuntu-24.04 --cd /mnt/c/Users/pavlo/Desktop/telerobot-fork -- /home/pavlo/telerobot-venv-0.6/bin/python -m unittest discover -s tests -p test_name.py
```

Run focused tests while iterating, then the complete suite before a major checkpoint. Unit tests cannot validate physical arm stability, actual camera release, Wi-Fi routing, or Quest certificate behavior.

## Roadmap

`ROADMAP.md` describes staged modularization, stability gates, Web UI migration, phone teleoperation, TeLeRobot Lite, native Linux support, and product distribution. Current work is in/after the Web UI workflow migration, with Windows + WSL still the supported architecture.

`PRE_LINUX_SLIMMING_RECOMMENDATIONS.md` inventories code-size reduction opportunities. Its main principle is to consolidate duplicated orchestration and compatibility paths while preserving camera, WebXR, recording, training, policy, and safety behavior.

## Best way to hand this project to ChatGPT

Provide all of the following in one conversation:

1. Upload the checkpoint ZIP.
2. Upload or paste this handoff report.
3. Link the fork and name the checkpoint tag/commit after it is pushed.
4. State the exact next task and whether physical hardware is connected.
5. Ask ChatGPT to inspect relevant files before proposing edits.

A repository link is useful, but a ZIP is more reliable because it captures the exact local checkpoint. A private fork link only works if the ChatGPT session has authorized GitHub access. A public fork should be accessible by URL, but the checkpoint must be pushed first.

Suggested initial prompt:

> Treat `PROJECT_HANDOFF_2026-08-09.md` as the current project context and inspect the attached checkpoint before changing code. Preserve the fixed 30 Hz teleop loop, MSMF Windows camera ownership, persistent multi-camera roles, WebXR, LeRobot dataset compatibility, and all safety interlocks. Make small reversible checkpoints with focused tests. Do not remove features merely to reduce line count. The next task is: [describe task]. Hardware availability: [connected/not connected].

## High-value files for a new assistant

- `PROJECT_HANDOFF_2026-08-09.md`: this report.
- `README.md`: setup and user workflow.
- `ROADMAP.md`: planned development phases.
- `PRE_LINUX_SLIMMING_RECOMMENDATIONS.md`: cleanup audit.
- `launcher/launcher.py`: Windows orchestration and desktop UI.
- `launcher/camera_bridge_windows.py`: MSMF camera process.
- `launcher/supervisor_api.py` and `launcher/supervisor_state.py`: dashboard backend.
- `launcher/web_dashboard/`: browser supervisor UI.
- `src/telerobot/cli.py`: backend startup, teleop loop, and recording.
- `src/telerobot/controller/`: arm motion processing.
- `src/telerobot/server/`: WebXR and WebSocket services.
- `tests/`: behavioral contracts and regression coverage.
