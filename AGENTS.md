\# TeLeRobot Agent Rules



This repository controls a real robot arm. Prefer small, safe changes.



\## Hard Rules



\- Do not make broad rewrites.

\- Do not change robot motion behavior unless explicitly asked.

\- Do not change reset, calibration, E-STOP, or camera architecture without explaining the risk first.

\- Do not put Windows Camera Bridge URL cameras back into `duo\_robot.cameras` in real-arm mode.

\- Do not remove calibration auto-accept for non-interactive launcher mode.

\- Do not re-enable A/B base rotation.

\- Do not switch URL camera reading back to snapshot polling.

\- Do not add WebRTC jitter buffer hacks unless explicitly asked.

\- Do not run install/uninstall scripts unless explicitly asked.

\- Do not delete files.

\- Do not install packages.



\## Architecture Notes



Windows Camera Bridge:

\- Runs on Windows.

\- Binds only to `127.0.0.1`.

\- Requires token authentication.

\- Streams MJPEG URL cameras.

\- Supports dynamic resolution/FPS/JPEG/latency overlay.

\- Must stop on E-STOP, launcher close, and uninstall cleanup.



Real-arm bridge mode:

\- LeRobot connects and controls the physical arm.

\- Bridge cameras stay separate from LeRobot cameras.

\- TeLeRobot opens bridge cameras through `LatestUrlCameraReader`.

\- Initial arm pose must still be captured so soft reset works.



Dummy mode:

\- Skips physical robot connection.

\- Can still use bridge camera streaming.



\## Windows / WSL Boundary



\- Windows launcher files run with Windows Python.

\- Backend/runtime commands must run through WSL.

\- If executing backend commands, use `wsl` explicitly.

\- Do not assume Windows Python and WSL Python have the same packages.



\## Safe Agent Tasks



Good tasks:

\- comments/docstrings

\- logging cleanup

\- setup/uninstaller consistency

\- small isolated bug fixes

\- code review reports



Risky tasks:

\- dataset recording

\- robot movement

\- reset behavior

\- calibration

\- E-STOP

\- camera connection architecture

\- VR control mapping



When in doubt, produce a plan/report instead of editing.



