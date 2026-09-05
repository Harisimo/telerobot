# KNOWN-GOOD TELEOP BASELINE

**Status: SAFE BASELINE — designated starting point for all future TeLeRobot development.**

- Date: 2026-09-05
- Checkpoint commit: 2f5cf6569a733aa50f909c75219a7c65aa2d1169 ("Checkpoint 3.1: known-good teleop with logging and UI polish")
- Tag: `checkpoint-known-good-teleop-2026-09-05` (annotated, targets the commit above)
- Branch: `codex/post-0.6-development` (continues from the checkpoint)
- Parent: 6ab0f7f2b83e9bd5ce89147f460243f56ea6ed20 "Complete Checkpoint 3 teleop hardening"
- Runtime: LeRobot 0.6.1 (WSL venv ~/telerobot-venv-0.6, per install/setup_windows.ps1)
- Focus: SO-101 single arm + Quest WebXR teleoperation
- Control target: 30 Hz (configured target; the live "Loop ... robot: X Hz" telemetry line is measured, not an echo)
- Cameras: Windows-native (cameras remain on Windows; WSL never owns them)

## What this checkpoint is
- Checkpoint 3 teleop behavior is the trusted PHYSICAL baseline (validated on hardware; motion feel confirmed good).
- This checkpoint adds ONLY logging / desktop observability / dashboard presentation polish.
- WebXR behavior/layout remains the known-good Checkpoint 3 version (no UI or control changes).
- Motion / IK / controller / robot-I/O behavior was intentionally NOT changed.
- Full regression: 766 passed / 81 environmental skips / 0 failures (pytest 9.1.1, dedicated test env).

## What is NOT here
- The previous pre-HIL safety/runtime experiment was archived on branch
  `archive/pre-hil-safety-experimental-broken-2026-09-05` and is NOT the active baseline.
  It is retained only for selective code/reference recovery: physical motion feel regressed
  there and settings snapback / desktop UI problems existed. Do NOT merge it back wholesale.

## Project direction
TeLeRobot is now: A Quest-first teleoperation, data-collection and human-intervention/HIL
layer for LeRobot, initially focused on SO-101.

Priority order:
1. Excellent Quest teleop
2. HIL / correction takeover
3. Refine teleop/HIL
4. Phone teleop
5. Eventual LeLab/plugin integration

Existing training/inference stays. Broad LeLab competition is frozen.
