# B6.1 Wrist-Pivot Calibration Checkpoint

Date: 2026-09-14
Base: `0dc85cc02768ab26aea05035e358f704863cc434`
Branch: `telerobot-teleop-and-ik`

## Purpose

B6.1 adds a durable, per-hand wrist-pivot calibration workflow for the raw
WebXR controller pose. It is a UI/calibration feature only; normal teleop,
camera/video, recording, safety, and calibration math behavior are otherwise
unchanged. The final visual polish makes the normal CONTROL and TERMINAL
background surfaces fully opaque while retaining their existing colors
(`CONTROL #1a1a2e`, `TERMINAL #111820`).

## Convention and workflow

- B6.0 solves the stationary pivot and controller-local offset using
  `c = p_i + R_i r`.
- Raw WebXR samples are the selected controller grip pose in the renderer/XR
  reference space: position in metres and quaternion `[x, y, z, w]`, captured
  before clutch deltas, remapping, smoothing, or end-effector construction.
  World-space conversion is used only for the HOME guide/readiness display.
- Calibration uses three gestures: twist like a doorknob, nod up/down, and
  sweep left/right.
- SET HOME captures a current tracked pose and displays a world-space HOME
  guide. A 5 cm pre-gesture gate and countdown require the controller to be
  back in HOME; leaving HOME aborts the countdown.
- A/X uses a fresh rising edge; HOME haptics repeat while waiting and stop on
  transition/cancel. Countdown and capture are separate phases, with sampling
  beginning only after the GO cue.
- Valid results persist durably per hand, with save/clear and reconnect-safe
  UI state. B6.2 live pivot compensation is explicitly **not active**.

## Runtime-settings authority fix

During B6.1, the WebXR panel waits for authoritative runtime-settings
hydration before echoing its displayed clamp tuple. Pre-hydration packets omit
stale UI defaults; accepted/rejected server acknowledgements and later updates
remain authoritative and durable across the runtime session.

## Physical validation

The complete calibration interaction was physically validated on Quest: clear
instructions, SET HOME gating, A-only progression, countdown abort on HOME
exit, HOME haptics, haptic stop behavior, capture timing, and overall feel all
passed.

Representative captures:

| Run | Offset (mm) | Magnitude (mm) | Samples | RMS (mm) | Max (mm) | Condition |
|---|---|---:|---:|---:|---:|---:|
| 1 | `[33.856, 15.539, 43.843]` | 57.532 | 543 | 17.407 | 33.597 | 3.57 |
| 2 | `[25.857, 14.151, 36.095]` | 46.601 | 542 | 16.304 | 30.282 | 3.54 |

Approximate pairwise offset distance: **11.2 mm**.

## Scope boundary and next step

B6.2 live pivot compensation with a persistent runtime On/Off toggle is the
next step and remains inactive in this checkpoint. B6.3 reduced orientation
remains a separate future feature.
