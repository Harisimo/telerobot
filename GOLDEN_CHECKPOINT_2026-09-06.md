# TeLeRobot golden handoff — 2026-09-06

## Required rollback warning

**THIS IS THE KNOWN-GOOD PHYSICALLY VALIDATED TELEOP BASELINE.** Preserve this
commit and tag as the rollback point for future IK, teleop, and safety
development. If teleoperation feel, clutch/re-latching, or WebXR behavior
regresses, stop testing and return to `golden-teleop-2026-09-06`. Do not
continue on, or promote, the excluded safety/clamp experiment; it is not part
of this known-good baseline.

## Golden baseline and intended direction

- Validated source parent before the final fixes:
  `39934e3f92afd35111c35a92db4ca18efa90c625`.
- Product direction: Quest-first teleoperation, data collection, and HIL for
  LeRobot **0.6.1**, initially SO-101. Training/model-management expansion is
  out of scope.
- Runtime baseline: **Python 3.12**.
- Historically validated control cadence: **30 Hz**. **50 Hz** has also been
  physically successful; do not infer a cadence change from camera fresh-FPS
  diagnostics.
- Windows capture uses the native camera path and **MSMF**; WSL consumes the
  native bridge's HTTP frames.
- Windows/WSL launch provenance is fail-closed: imported TeLeRobot modules and
  the config must resolve under the active checkout, or launch is rejected.
- Low fresh FPS from inexpensive cameras and their drivers (including repeated
  frames/driver pacing) is an accepted hardware/driver limitation. It is
  diagnostic information, not a reason to change the control loop, recording
  format, or robot behavior.

## Uncommitted freeze contents

The working tree is still uncommitted relative to `39934e3`; no commit, tag,
promotion, package, push, or hardware operation has occurred. The freeze
contains the reviewed launcher provenance/runtime-boundary work, Windows-native
camera/WSL recording path, session-only teleop-setting persistence boundary,
desktop dashboard edit-guard work and regression tests, plus presentation-only
logging polish:

- successful camera-role intermediate chatter is hidden in normal logs but
  retained in debug;
- low camera-FPS warnings are concise and cause-neutral;
- loop telemetry says `Cameras`;
- the robot-frequency danger hint is removed while range validation and
  restart-required semantics remain.

No IK, controller motion, VR pose processing, clutch/re-latching, robot I/O,
control-loop timing, camera capture implementation, dataset format, LeRobot
safety, or WebXR controls are part of this presentation freeze.

## Identity for the future golden checkpoint

The intended immutable tag is exactly `golden-teleop-2026-09-06`; the intended
active future branch is exactly `telerobot-teleop-and-ik`. Neither is asserted
by this uncommitted file. The immutable commit identity must be resolved with:

```text
git rev-parse golden-teleop-2026-09-06^{commit}
```

The final promotion report must record that command's literal full SHA. This
document cannot contain its own eventual commit SHA before the checkpoint
commit exists.
