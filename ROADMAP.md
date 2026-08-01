# TeLeRobot Roadmap

This roadmap defines the intended order of work after the LeRobot 0.6 migration,
camera-cadence stabilization, and the first launcher cleanup checkpoints.

The guiding approach is:

- Work in small, independently reversible Git checkpoints.
- Separate behavior changes from structural refactoring.
- Preserve working teleoperation, recording, training, and inference behavior.
- Run non-hardware tests after every checkpoint.
- Require focused hardware regression testing at major stability gates.
- Keep the existing desktop launcher operational until its replacement is proven.

## Current Baseline

The current program includes:

- VR teleoperation through WebXR.
- Dataset recording, episode saving, stopping, and discarding.
- Dataset selection, validation, and motion-quality checks.
- ACT and Diffusion training with presets, batch-size selection, checkpointing,
  and training resume.
- Checkpoint discovery, dataset association, and autonomous policy execution.
- Dataset-derived starting poses.
- Windows-native camera capture with synchronized, selectable dataset sampling
  profiles.
- Native Linux/V4L2 camera code retained for future Linux support.
- Persistent camera-role assignment.
- Support for as many as eight configured cameras. Multi-camera support is an
  existing capability that all future work must preserve.

## Phase 1 — Finish Code Cleanup and Modularization

Status: structural checkpoint complete; stateful launcher ownership is retained deliberately.

Phase 1 extracted deterministic helpers into focused modules for dataset
validation, training configuration/runtime/run links, policy preparation,
process primitives, and camera/USB identity. Tkinter workflow ownership,
hardware authorization, process lifecycle, shutdown ordering, and Windows
camera/USB orchestration remain in the launcher because their safety boundaries
are shared and stateful.

### 1. Dataset validation module

- Extract pure metadata parsing, validation, audit-summary, and formatting logic.
- Keep Tkinter updates, background-thread ownership, and cancellation in the
  launcher until their boundaries are clear.
- Retain only checks that produce reliable, actionable information.
- Preserve automatic lightweight validation and optional deep validation.

### 2. Training-run and checkpoint module

- Extract trained-run discovery and sorting.
- Extract checkpoint metadata parsing and validation.
- Extract checkpoint-to-dataset association.
- Preserve automatic selection and inspection behavior.

### 3. Training service

- Extract fresh-training and resume preparation.
- Extract progress parsing and checkpoint selection.
- Extract training stop and process finalization.
- Preserve ACT and Diffusion presets, batch sizes, output naming, and 5,000-step
  checkpoint intervals.

### 4. Policy service

- Extract policy initialization, dataset-derived pose preparation, rollout
  lifecycle, and stopping.
- Preserve backend ownership of the robot and cameras.
- Preserve inference/teleoperation/recording interlocks.
- Do not alter policy motion behavior during structural extraction.

### 5. Process manager

- Centralize Windows and WSL subprocess registration.
- Centralize output collection and progress-line handling.
- Centralize process-tree termination and shutdown timeouts.
- Add focused tests for clean exit, failure, cancellation, and repeated startup.

### 6. Camera and USB service

- Separate camera-role configuration from launcher widgets.
- Separate Windows-native camera-service lifecycle.
- Separate USBIP robot attachment and native-Linux camera discovery.
- Preserve camera tokens, localhost-only transport, and token redaction.
- Preserve up-to-eight-camera configuration support.

### 7. Launcher final cleanup

- Remove wrappers and imports made obsolete by the extracted modules.
- Remove dead callbacks, duplicate state, stale terminology, and proven-unused
  compatibility code.
- Retain compatibility paths that protect real datasets, checkpoints, calibration
  files, or training resumes.
- Review the remaining launcher code for unnecessary redraws and blocking work.

## Phase 2 — Stability Gate

Before replacing the desktop UI:

1. Run the complete non-hardware test suite.
2. Compile-check all Python files.
3. Syntax-check all WebXR JavaScript.
4. Confirm that no runtime data, camera tokens, caches, datasets, checkpoints, or
   generated configuration files are tracked accidentally.
5. Manually inspect the desktop Control Center and Training & AI tabs.
6. Perform a focused hardware regression:
   - VR teleoperation and reset.
   - Windows-native camera startup.
   - Camera-role persistence.
   - 30 FPS recording cadence.
   - Episode save and discard.
   - Dataset validation.
   - Training startup, progress, cancellation, and resume.
   - Checkpoint selection.
   - Dataset-derived pose.
   - Autonomous policy start and stop.
   - Clean backend and camera-service shutdown.
7. Create a stable Git checkpoint and backup ZIP.

## Phase 3 — Web UI Foundation

Status: functional foundation complete. During the transition, the Windows
launcher process hosts the supervisor runtime while the state, command queue,
API, and dashboard remain Tk-independent modules. Splitting the desktop window
into a separate supervisor client is deferred until migrated workflows no
longer depend on Tk-owned dialogs.

Goal: establish a browser interface without changing robot behavior or removing
the proven desktop launcher.

### Checkpoint 3.1 — State and command inventory

- Inventory every launcher state the browser must display: server, cameras,
  recording, datasets, validation, training, checkpoints, policies, settings,
  processes, and logs.
- Inventory every user command and its existing authorization/interlock owner.
- Mark Windows-only orchestration that must remain launcher-owned initially.
- Define the Windows supervisor as the always-running control plane and the WSL
  robot backend as a supervised child; the web UI must remain available when
  the robot backend is stopped.
- Define the supervisor as a single-instance process with an explicit lifetime
  independent of Tk windows, authenticated local IPC, bounded child-process
  ownership, and clear startup/crash-recovery behavior.
- Produce an API contract before selecting UI components.

### Checkpoint 3.2 — Shared backend state model

- Add one typed, serializable supervisor state snapshot assembled from existing
  services and backend events.
- Give long-running operations explicit idle, starting, running, stopping,
  succeeded, and failed states.
- Include stable identifiers and timestamps so clients can reject stale updates.
- Add unit tests without changing desktop behavior.

### Checkpoint 3.3 — Read-only supervisor API

- Expose snapshots, health, and bounded log updates from the always-running
  Windows supervisor.
- Host the dashboard, API, authentication, and TLS in the Windows supervisor so
  they remain available while the WSL backend is stopped.
- Mirror WSL backend state into the supervisor instead of making the browser
  infer process state from logs.
- Reuse protocols or filtering logic from the authenticated WebXR/terminal
  transport where practical, but do not depend on its WSL-hosted lifetime.
- Keep camera tokens and action secrets out of URLs, logs, and browser storage.
- Bind sensitive endpoints according to the existing network trust model.

### Checkpoint 3.4 — Read-only dashboard

- Choose the smallest practical web stack based on the API contract.
- Display server, robot, camera, dataset, training, and policy status.
- Display the filtered system log with reconnect and stale-state handling.
- Make the layout responsive for desktop and phone-sized browsers.
- Do not add robot commands in this checkpoint.

### Checkpoint 3.5 — First controlled command

- Add only Start/Stop Server as the first authenticated write workflow.
- Route it through existing launcher/backend ownership rather than duplicating
  process or hardware logic in the web layer.
- Preserve recording, training, inference, and teleoperation interlocks.
- Verify browser disconnects and duplicate requests cannot leave ambiguous state.

### Phase 3 exit gate

- Desktop and web clients show the same backend state and filtered logs.
- Start/Stop Server works from the web UI with the same cleanup behavior.
- Existing desktop, WebXR, recording, training, and inference tests still pass.
- The desktop launcher remains the supported fallback.
- A hardware smoke test and backup checkpoint pass before Phase 4 begins.

## Phase 4 — Web UI Workflow Migration

Status: complete. The foundation provides
structured status, separate Control/AI logs, authenticated server lifecycle
control, HTTPS LAN pairing, and browser-first startup. The migration is
organized as four independently reversible workflow checkpoints:

1. Cameras and teleoperation. **Complete.** Browser controls reuse the existing
   camera profile, controlled restart, persistent role assignment, still-image
   identification, and live teleoperation settings paths.
2. Recording and datasets. **Complete.** Browser recording configuration,
   explicit new/resume recording startup, project dataset selection, automatic
   quick validation, and deep-validation start/cancel are complete. Episode
   save/discard/finalize controls remain intentionally on the existing WebXR
   path where recording occurs, preserving their reset and shutdown semantics.
3. Training and policies. **Complete.** Browser controls cover training
   configuration, progress, resume, outputs, trained-run discovery, checkpoint
   selection, dataset-derived pose movement, and autonomous policy start/stop.
   Browser motion commands reuse the launcher-owned backend and existing
   confirmations/interlocks rather than introducing another motor owner.
4. System completion. **Complete.** Health, repair, certificates,
   settings, diagnostics, separate logs, authenticated LAN pairing, and
   browser-first startup are complete. Calibration file import/export/deletion
   remains in the desktop fallback because it depends on Windows-local file
   selection; this is the documented maintenance-only exception to browser
   parity. The portable installer and regression gate close the phase.

The dashboard continues to reuse launcher-owned configuration, process
lifecycle, hardware ownership, and interlocks rather than duplicating them.

The desktop interface remains available until every replacement workflow passes
its regression tests.

## Phase 5 — Phone Teleoperation

Phone teleoperation is a dedicated product phase, not a minor WebXR option.

- Define phone control modes and supported device orientations.
- Design touch, motion-sensor, and optional gamepad input paths.
- Add explicit enable, connect, disconnect, and emergency-stop states.
- Apply the same backend ownership and recording compatibility as VR teleoperation.
- Provide camera layouts designed for a phone screen.
- Support dataset recording through the phone interface.
- Test network interruption, backgrounding, screen rotation, and reconnection.
- Ensure phone and VR clients cannot control the robot simultaneously.

## Phase 6 — TeLeRobot Lite

TeLeRobot Lite will be a simplified edition built specifically around the phone
experience.

- Provide a guided setup path for users who do not need VR or the full desktop
  control surface.
- Focus on phone teleoperation, camera viewing, recording, basic dataset
  management, and policy execution.
- Hide advanced training, calibration, and diagnostic tools by default.
- Reuse the same backend and safety-critical logic as full TeLeRobot rather than
  creating a separate incompatible implementation.
- Offer a lightweight installation and update process.
- Design the interface for small screens and non-technical users.
- Clearly document hardware requirements and supported deployment layouts.

## Phase 7 — Native Linux Version

The Linux-native edition is a separate platform phase.

- Remove Windows launcher and PowerShell assumptions from the runtime path.
- Use native serial discovery instead of Windows USBIP orchestration.
- Use the preserved V4L2 camera path and validate multi-camera bandwidth.
- Add Linux-native dependency installation and service management.
- Validate camera-role persistence across Linux device enumeration changes.
- Package the backend and web UI for straightforward Linux installation.
- Test supported Linux distributions and GPU configurations.
- Preserve dataset and checkpoint compatibility between Windows and Linux.
- Confirm that TeLeRobot Lite and the full web interface can connect to the same
  Linux-native backend.

## Phase 8 — Product Completion and Distribution

- Add a first-run setup wizard.
- Improve installation, updates, recovery, and diagnostics.
- Finalize user and developer documentation.
- Add configuration export and import where useful.
- Establish release/versioning conventions.
- Produce clean release archives without datasets, checkpoints, caches, secrets,
  or runtime files.
- Run complete Windows, phone, VR, and Linux regression matrices.

## Checkpoint Workflow

For each checkpoint:

1. A bounded audit identifies the smallest safe change.
2. The implementation worker makes only that change.
3. The orchestrator reviews the diff and architectural implications.
4. Relevant focused tests and the full non-hardware suite run.
5. One isolated commit is created.
6. Work proceeds automatically unless hardware testing or a meaningful product
   decision requires user input.
