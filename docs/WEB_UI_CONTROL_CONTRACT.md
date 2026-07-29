# Web UI Control Contract (Phase 3.1)

Status: proposed contract based on the current implementation. This document
does not expose new controls or change robot behavior.

## 1. Process and lifetime boundaries

| Process | Required lifetime and responsibility |
| --- | --- |
| Windows supervisor (proposed) | Single-instance, always-running control plane. Owns Windows/WSL process orchestration, the management API, durable desired configuration, state revisioning, and cleanup. It must remain available while the WSL backend is stopped. This responsibility currently lives in `launcher/launcher.py`. |
| Tk desktop client | A client of the supervisor after migration. It may render dialogs and request commands, but must not retain an independent process-state machine or bypass supervisor authorization. It remains the supported fallback through Phase 3. |
| WSL backend | Supervised child that owns the robot connection, live camera readers, dataset recording truth, WebXR/WebRTC, and all motor-operation interlocks. See `src/telerobot/cli.py` and `src/telerobot/server/websocket_server.py`. |
| Windows camera service | One localhost-only bridge process per enabled role. Each process owns capture and stream health; the supervisor owns its lifecycle and selected profile. Bridge URLs and tokens remain private to supervisor/backend configuration. See `launcher/camera_bridge_windows.py` and `TelerobotLauncher.start_camera_bridges` / `stop_camera_bridge`. |
| Management browser | Untrusted, reconnectable client of the Windows supervisor. It owns no process, robot, recording, or safety state. Closing it must not start, stop, or orphan an operation. |
| WebXR browser | Existing teleoperation client of the WSL backend. Phase 3 management APIs must not weaken or silently replace its backend-enforced control path. |

The supervisor must be separable from the Tk window lifetime. Closing or
crashing a desktop client must not terminate the supervisor. Supervisor
packaging, auto-start, and crash recovery are implementation decisions for a
later checkpoint.

## 2. Authoritative owners

| State or command | Authoritative owner | Current evidence |
| --- | --- | --- |
| Supervisor/API health, client sessions, snapshot revision | Windows supervisor | New Phase 3 responsibility. |
| WSL backend lifecycle and last exit | Windows supervisor | `launch_server`, `start_backend_server`, `_handle_backend_exit`, `_request_shutdown`, `_shutdown_worker`, `_finish_shutdown`. |
| Robot connection and observation | WSL backend | Backend constructs and owns the robot in `src/telerobot/cli.py`; `WebSocketServer` reads it. |
| Active motor operation and dispatch interlock | WSL backend | Signed reset, dataset-pose, and policy handlers in `src/telerobot/server/websocket_server.py`; arbitrary `send_action` is rejected. |
| Camera role/profile desired state | Windows supervisor | Currently launcher variables, `_runtime/camera_roles.json`, and `config.yaml`. |
| Camera process and capture health | Windows camera process, aggregated by supervisor | `start_camera_bridges` checks localhost health; bridge processes bind `127.0.0.1`. |
| Backend camera readers and frames | WSL backend | `LatestUrlCameraReader` and backend-shared readers in `src/telerobot/cli.py`. |
| Recording configured/active/finalized | WSL backend | Locked `set_dataset_state` / `get_dataset_state` and `get_dataset_state` WebSocket request. |
| Dataset selection and validation operation | Windows supervisor | Currently launcher selection plus quick/deep validation workers. |
| Training process and run/checkpoint links | Windows supervisor | Currently `start_training`, `stop_training`, `launcher/training_runtime.py`, and `launcher/training_runs.py`. |
| Policy preparation/helper lifecycle | Windows supervisor | Currently `start_policy_rollout`, launcher pose preparation, and tracked WSL helpers. |
| Policy session/action execution | WSL backend | Signed, sequenced policy protocol in `WebSocketServer`. |
| Runtime setting desired values | Windows supervisor | Currently launcher writes `runtime_settings.yaml`; WebXR can send validated settings to the backend. Supervisor must reconcile the desired and backend-applied values. |
| Filtered management logs | Windows supervisor | Currently `log_to_terminal` and `_start_webxr_log_mirror`; the backend WebXR server only mirrors launcher-filtered lines. |
| Calibration files and import/export workflow | Windows supervisor; backend/LeRobot validates use | Current launcher calibration handlers and WSL commands. |

Only an authoritative owner may transition its state. Other processes publish
observations or requests. Logs are never authoritative state.

## 3. Supervisor snapshot

`GET /api/v1/snapshot` returns one typed snapshot. Required envelope:

```json
{
  "schema_version": 1,
  "supervisor_instance_id": "opaque-boot-id",
  "revision": 42,
  "generated_at": "RFC3339 UTC timestamp",
  "server": {},
  "robot": {},
  "cameras": [],
  "recording": {},
  "dataset": {},
  "validation": {},
  "training": {},
  "checkpoint": {},
  "policy": {},
  "settings": {},
  "interlocks": [],
  "logs": {}
}
```

Common operation status enum:

`idle | starting | running | stopping | succeeded | failed | cancelled | unknown`

Required fields:

- `server`: `status`, `ready`, `session_id` (opaque), `started_at`,
  `stopped_at`, `last_exit_code`, `last_error_code`, `restart_pending`.
- `robot`: `status` (`disconnected | connecting | ready | busy | fault |
  unknown`), `backend_session_id`, `active_operation`; no raw action secret.
- `cameras[]`: stable `role`, friendly name, desired and active
  `{width,height,fps}`, process status, health status, measured capture FPS,
  last-frame time, and error code. Never include bridge URL or token.
- `recording`: `status` (`disabled | configured | recording | finalizing |
  finalized | failed | unknown`), dataset identity, episode index, and the
  authoritative backend revision/time.
- `dataset`: selected path/repository/name, existence, compatibility summary,
  and whether a fresh target is required after a camera-profile change.
- `validation`: common operation status, mode (`quick | deep | motion_audit`),
  progress, result summary, and selected-dataset identity.
- `training`: common operation status, run ID, policy type, progress, output
  identity, resumable checkpoint, and stop-requested flag.
- `checkpoint`: selection, inspection status, associated dataset, and
  compatibility summary.
- `policy`: common operation status plus phase (`awaiting_backend |
  awaiting_pose | rollout`), policy session ID, sequence, stop reason, and
  return-pose status.
- `settings`: desired values, backend-applied values, and each value's revision.
- `interlocks[]`: stable code, human-readable reason, owner, severity, and
  commands currently blocked.
- `logs`: latest cursor/revision and truncation indicator.

Unknown or unreachable child state must be represented as `unknown`, never
inferred as stopped or safe.

## 4. Proposed management API

All endpoints below are supervisor endpoints. Phase 3.3 initially implements
only health, snapshot, logs, events, and the server lifecycle command added in
Phase 3.5. Other write endpoints are reserved for Phase 4.

### Reads

- `GET /healthz` — supervisor liveness only.
- `GET /api/v1/snapshot` — complete current snapshot, `Cache-Control: no-store`.
- `GET /api/v1/logs?after=<cursor>&limit=<bounded>` — filtered, bounded log
  entries and next cursor.
- `GET /api/v1/events?after_revision=<n>` — authenticated SSE or WebSocket
  stream of `snapshot.changed`, `operation.progress`, `log.appended`, and
  `supervisor.resync_required`.

Every event contains `supervisor_instance_id`, `revision`, `event_id`, and
`emitted_at`. A gap or instance change requires a fresh snapshot.

### Command envelope

```json
{
  "command_id": "client-generated UUID",
  "expected_revision": 42,
  "issued_at": "RFC3339 UTC timestamp",
  "expires_at": "RFC3339 UTC timestamp",
  "payload": {}
}
```

Response: `accepted | rejected | already_applied`, stable reason code,
`operation_id` when applicable, and resulting/current revision.

Proposed endpoints:

- Phase 3.5: `POST /api/v1/server/start`, `/server/stop`.
- Reserved: `/server/estop`, `/camera/roles`, `/camera/profile/apply`,
  `/settings/runtime`, `/dataset/select`, `/dataset/validate`,
  `/training/start`, `/training/stop`, `/checkpoint/select`,
  `/policy/prepare`, `/policy/start`, `/policy/stop`,
  `/robot/reset/preview`, `/robot/reset/confirm`,
  `/robot/dataset-pose/preview`, `/robot/dataset-pose/confirm`, and
  calibration/health/repair endpoints.

The supervisor routes commands through existing owners. It must not implement a
generic motor-action endpoint.

## 5. Authorization and secrets

- Serve the management UI/API over TLS. Define LAN bind policy, certificate
  bootstrap, operator authentication, session expiry, and recovery before
  enabling writes.
- Browser sessions use `Secure`, `HttpOnly`, `SameSite` cookies (or an
  equivalently reviewed mechanism), origin checks, and CSRF protection.
- Read access and command access are separate permissions. Motor-adjacent
  confirmations require a recently authenticated operator.
- The launcher-generated action secret remains supervisor-to-backend only.
  Never return it to a browser, place it in a URL, persist it in browser
  storage, or include it in snapshots/events/logs.
- Camera bridge tokens remain localhost-only and supervisor/backend-only.
- Signed reset, dataset-pose, gripper, and policy messages remain short-lived,
  context-bound, and backend-verified. The supervisor cannot substitute a
  browser session token for those protocols.
- Existing WebXR ports `8765` and backend WebSocket port `8080` are
  backend-owned. The always-running management UI/API must be Windows-hosted
  and must not depend on either WSL service being alive.
- Redact local paths where they disclose credentials; never expose token files,
  process command lines containing secrets, or raw environment values.

## 6. Stale state, replay, and idempotency

- Mutating commands require `command_id`, `expected_revision`, issue/expiry
  times, and an authenticated session. Reject expired or future-dated requests.
- Cache command results for a bounded interval. Repeating the same command ID
  with the same body returns `already_applied`; reuse with a different body is
  rejected.
- Reject stale revisions for commands whose safety depends on current state.
  Return the current revision and blocker codes; never silently rebase.
- Start/stop are idempotent only when the authoritative state already matches
  the requested state. `starting`, `stopping`, or `unknown` is not equivalent.
- Confirmation workflows bind a one-use confirmation ID to operator, backend
  session, preview digest/target, selected dataset/checkpoint, and expiry.
- Policy actions retain backend sequence checks. Browser retries must never
  create or replay policy actions.
- After supervisor restart, clients discard cached state and pending
  confirmations when `supervisor_instance_id` changes.

## 7. Windows-only operations

These remain supervisor-owned unless a later native-Linux phase replaces them:

- Windows USB enumeration and `usbipd` sharing/attachment for the robot serial
  adapter (`launcher/usb.py`).
- Windows camera enumeration, role persistence, bridge process creation,
  localhost health checks, token files, and bounded cleanup.
- Starting WSL, temporary keepalive, backend/helper process launch, Windows
  `taskkill`, bounded Linux `pkill`, and `wsl --shutdown`.
- Writing launcher-controlled `config.yaml` and `runtime_settings.yaml`.
- Windows/WSL path conversion and file-picker mediation.
- Firewall checks/rules and local certificate generation.
- Calibration import/export across the Windows/WSL boundary.
- Desktop launcher restart, Windows supervisor update/restart, and
  single-instance enforcement.

Training, validation, and inference execute in WSL, but their process ownership,
cancellation, progress, and cleanup remain supervisor state.

## 8. Mandatory interlocks

The snapshot must expose blockers, but enforcement remains at the existing
authoritative owner:

- Recording blocks reset, dataset-pose movement, policy start/actions, camera
  profile restart, and incompatible dataset reuse.
- Policy pending/live blocks VR motor dispatch, recording, reset,
  dataset-pose, camera restart, and conflicting helpers.
- Reset and dataset-pose transitions are mutually exclusive with every other
  motor operation and require preview plus explicit confirmation.
- Training/validation/deep validation/tracked helpers block shutdown-sensitive
  transitions according to existing launcher rules.
- Camera profile changes are next-launch settings unless a controlled full
  server restart is explicitly confirmed; shutdown uncertainty never
  auto-relaunches.
- E-STOP/Stop Policy/backend disconnect/camera or inference failure stops
  autonomous execution and performs bounded cleanup.
- Arbitrary WebSocket `send_action` remains disabled.
- A/B base rotation remains disabled.
- Unknown process, recording, robot, authorization, or interlock state fails
  closed.

## 9. Phase 4 workflow mapping

| Phase 4 workflow | Supervisor/API state | Existing implementation to preserve |
| --- | --- | --- |
| Status, logs, server lifecycle | Snapshot, events, logs, server start/stop/E-STOP | Launcher launch/shutdown ordering and filtered log mirror. |
| Camera roles, identification, settings | Camera desired/active state, role/profile commands, controlled restart | Camera prompt/candidates, bridge lifecycle, token redaction, dataset compatibility gate. |
| Teleoperation configuration | Desired/applied runtime settings | `write_runtime_settings` and backend/WebXR validation; no motor mapping changes. |
| Recording and episode controls | Backend-authoritative recording/episode state | `WebSocketServer.get_dataset_state` and current backend recording path. |
| Dataset library and validation | Dataset selection plus validation operation | Launcher quick/deep/motion audit and safe dataset naming. |
| Training | Training operation/run/checkpoint state | Launcher training lifecycle and extracted training modules. |
| Policy | Checkpoint compatibility, pose preparation, policy operation | Launcher preparation/helpers plus signed backend policy protocol. |
| Calibration, health, repair | Explicit Windows operations with confirmations | Existing launcher handlers; preserve calibration and local-data safety. |
| General settings/diagnostics | Versioned desired state and read-only diagnostics | Existing machine-local configuration and health checks. |

## 10. Open decisions

- Windows supervisor packaging, auto-start policy, update strategy, crash
  recovery, and behavior when the desktop client closes.
- TLS certificate and first-operator authentication/bootstrap on a LAN.
- SSE versus WebSocket event transport and bounded retention sizes.
- Whether camera bridges run while WSL is stopped to provide identification
  previews; today their lifecycle is coupled to server launch/stop.
- Canonical dataset identity across Windows paths, WSL paths, and repository
  IDs.
- Web E-STOP semantics and availability when supervisor child state is unknown.
- Which health/repair/calibration actions are safe to expose remotely versus
  desktop-only.

These decisions must be resolved before their corresponding write endpoint is
enabled.
