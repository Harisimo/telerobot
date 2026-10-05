"use strict";

const POLL_MS = 2500;
const MAX_BACKOFF_MS = 30000;
const MAX_VISIBLE_LOGS = 2000;
const state = { instanceId: null, revision: -1, cursor: 0, aiCursor: 0, logs: [], aiLogs: [], logTelemetry: "", aiLogTelemetry: "", retryMs: POLL_MS, timer: null, refreshGeneration: 0, serverClockOffsetMs: 0, capabilities: null, connectionLinksLoaded: false, pendingAction: null, pendingStartErrorCode: null, pendingStartRevision: -1, serverStartBlocked: false, serverStatus: "unknown", serverLastErrorCode: null, validationStatus: "unknown", validationMode: "", validationDetailsOpen: false, validationDetailsDataset: "", recordingTarget: {}, datasetLibrary: [], trainingPolicyCatalog: [], trainingPolicyEnvironments: {}, trainingResumeAvailable: false, trainingResumeWarning: false, launcherTogglesPending: false, cameraProfileDirty: false, cameraProfilePending: false, cameraRolesDirty: false, cameraRolesPending: false, cameraRoleSelections: {}, cameraRoleSelectionKey: "", serialKeySelection: "", cameraAssignment: {}, cameraAssignmentSubmitting: false, cameraAssignmentCancelPending: false, cameraAssignmentClosedLaunchId: null, cameraAssignmentOpenLaunchId: null, teleopDirty: false, teleopPending: false, teleopTracePending: false, teleopTraceFile: "", recordingDirty: false, recordingPending: false, datasetPending: false, validationPending: false, trainingDirty: false, trainingPending: false, trainingPendingValues: null, trainingPendingAt: 0, trainingEditingField: null, trainingPolicyPending: null, trainingPolicyInstallAwaiting: null, trainingPolicyPendingAt: 0, trainingPolicyConfirmed: null, policyPending: false, policyConfigPending: false, policyConfigDirty: false, policyConfigEditing: false, calibrationPending: false, shutdownRequested: false, fusion: { active: false, stage: "idle", sources: [], review: null, reviewKey: "", ownedOperation: "", awaitingOperation: false, operationDeadline: 0, busyNotice: false }, lastResetStatus: "idle", mappingDraftActive: false, appliedMapping: { scheme: "Standard", bindings: {} }, teleopOptions: {}, lastTeleopSettings: {}, mappingNotice: "", pendingMappingDraft: null, mappingAppliedFlash: false, mappingAppliedFlashTimer: null };
const byId = (id) => document.getElementById(id);
const text = (value) => value === null || value === undefined || value === "" ? "—" : String(value);
// Avoid replacing an unchanged text node. Reassigning textContent on every
// snapshot destroys a user's active text selection and makes copying longer
// status reports, such as deep-validation evidence, unreliable.
const setText = (target, value) => {
  const next = String(value);
  if (target.textContent !== next) target.textContent = next;
};
const FRIENDLY_ERRORS = Object.freeze({
  camera_assignment_active: "Finish or cancel camera role setup first.",
  dataset_not_found: "The selected dataset folder could not be found.",
  invalid_dataset_name: "Use a simple dataset name without folders or special path characters.",
  recording_active: "Stop and save or discard the current recording first.",
  server_must_be_running: "Start the server before using this action.",
  server_not_running: "Start the server before using this action.",
  reset_blocked_while_recording: "Save or discard the active episode before resetting.",
  reset_protocol_disabled: "Server-start pose reset is not available for this session. Restart the server and try again.",
  reset_unavailable: "Server-start pose reset is not available. Restart the server and try again.",
  motor_interlock_active: "Another robot operation is active. Wait for it to finish, then try again.",
  reset_not_verified: "The robot did not reach the start pose. Check the Activity Log and try again.",
  server_must_be_stopped: "Stop the server before using this action.",
  server_transition_active: "Wait for the current server operation to finish.",
  stale_revision: "The dashboard state changed. Please try the action again.",
  validation_active: "Wait for the current dataset validation to finish.",
  optional_environment_operation_active: "Wait for the current optional policy environment operation to finish.",
  optional_environment_in_use: "Stop training or policy use before uninstalling this environment.",
  policy_environment_unavailable: "Install or repair the selected policy environment before using it.",
  training_active: "Stop training before fusing datasets.",
  // Reachability note (review round 2): the fusion_* codes below come from
  // the executed result of a queued dataset.fusion.* command. The
  // browser only ever sees the queue-admission response (202) plus polled
  // snapshots, so they are currently unreachable through the dashboard error
  // path; they stay for direct/synchronous API consumers and for the queue's
  // internal results. The reachable sibling is dataset_fusion_active below:
  // the training/deep-validation gates emit it, the client's own-fusion
  // rejection path already carries a terminal snapshot with a matching id,
  // and dashboard_view renders it from the polled fusion snapshot.
  fusion_review_unavailable: "Dataset compatibility review could not start.",
  fusion_conflict: "Stop the active TeLeRobot operation before fusing datasets.",
  fusion_start_failed: "Dataset fusion could not start.",
  fusion_active: "Wait for the current dataset fusion operation to finish.",
  fusion_not_active: "No dataset fusion operation is running.",
  dataset_fusion_active: "A dataset fusion is running. Wait for it to finish before starting this operation.",
  launcher_busy: "Wait for the current launcher operation (such as a dataset fusion) to finish, then try again.",
  body_too_large: "The dashboard sent a request that was too large. Refresh the dashboard and try again."
});
// Resolve a reason code to its operator-facing sentence ("" when unknown).
// Fusion conflicts surface through polled snapshots rather than command
// rejections, so dashboard_view needs the same table responseError uses.
const friendlyError = (reason) => FRIENDLY_ERRORS[reason] || "";
function setConnectionStatus(message, status = "connected") {
  const node = byId("connection-status");
  node.textContent = message;
  node.dataset.state = status;
  node.hidden = !message;
}
function responseError(result, statusCode) {
  const reason = result?.error?.code || result?.reason_code;
  if (reason && FRIENDLY_ERRORS[reason]) return FRIENDLY_ERRORS[reason];
  if (result?.error?.message) return result.error.message;
  if (result?.message) return result.message;
  return statusCode >= 500
    ? "TeLeRobot could not complete the request. Check the Activity Log and try again."
    : "The request could not be completed. Refresh the dashboard and try again.";
}
const supportsCommand = (name) => state.capabilities === null || state.capabilities.commands.has(name);
const supportsRead = (name) => state.capabilities === null || state.capabilities.reads.has(name);
const supportsFeature = (name) => state.capabilities === null || state.capabilities.features[name] === true;
function setCapabilityVisibility(id, visible) {
  const node = byId(id);
  node.hidden = !visible;
  if (!visible && "disabled" in node) node.disabled = true;
}
function setCapabilityPanel(id, visible) {
  const panel = byId(id).closest("section.panel, details.panel");
  if (panel) panel.hidden = !visible;
}
function applyCapabilities(manifest) {
  const valid = manifest && manifest.version === 1 && Array.isArray(manifest.commands) && Array.isArray(manifest.reads);
  if (!valid) {
    state.capabilities = null;
  } else {
    state.capabilities = {
      commands: new Set(manifest.commands),
      reads: new Set(manifest.reads),
      features: manifest.features && typeof manifest.features === "object" ? manifest.features : {}
    };
  }
  setCapabilityVisibility("dashboard-copy-address", supportsRead("remote-link"));
  setCapabilityVisibility("webxr-copy-address", supportsRead("webxr-link"));
  setCapabilityVisibility("dashboard-go-page", supportsRead("remote-link"));
  setCapabilityVisibility("webxr-go-page", supportsRead("webxr-link"));
  byId("dashboard-connect-card").hidden = !supportsRead("remote-link");
  byId("webxr-connect-card").hidden = !supportsRead("webxr-link");
  setCapabilityVisibility("restart-program", supportsCommand("launcher.restart"));
  setCapabilityVisibility("exit-program", supportsCommand("launcher.exit"));
  const deviceHint = document.querySelector(".device-hint");
  if (deviceHint) deviceHint.textContent = state.capabilities !== null && !supportsCommand("launcher.exit")
    ? "Closing this tab disconnects only this device. Stop TeLeRobot from the laptop."
    : "Closing this tab disconnects only this device. Use Exit TeLeRobot to shut down the program for every connected device.";
  setCapabilityVisibility("server-action", supportsCommand("server.start") || supportsCommand("server.stop"));
  setCapabilityVisibility("server-reset-pose", supportsCommand("server.reset_pose"));
  for (const id of ["dummy-mode", "no-cameras-mode", "debug-logs"]) {
    const label = byId(id).closest("label");
    if (label) label.hidden = !supportsCommand("launcher.toggles");
  }
  // The manual file-capture row reuses the existing teleop.capture command;
  // hide it as a unit where that command is unavailable.
  const diagnosticsCaptureRow = byId("diagnostics-capture-row");
  if (diagnosticsCaptureRow) diagnosticsCaptureRow.hidden = !supportsCommand("teleop.capture");
  // The server-side trace row needs the trace command; hide it as a unit
  // where that command is unavailable (the render still fails closed when
  // the snapshot trace field itself is absent).
  const teleopTraceRow = byId("teleop-trace-row");
  if (teleopTraceRow) teleopTraceRow.hidden = !supportsCommand("teleop.trace");
  const profileRow = byId("camera-profile-apply").closest(".camera-profile-row");
  if (profileRow) profileRow.hidden = !(supportsCommand("camera.profile") || supportsCommand("camera.profile.restart"));
  setCapabilityPanel("camera-scan", supportsCommand("camera.scan") && supportsCommand("camera.roles"));
  setCapabilityPanel("teleop-workspace-scale", supportsCommand("teleop.settings"));
  setCapabilityPanel("recording-enabled", supportsCommand("recording.config"));
  const datasetVisible = supportsCommand("dataset.select") || supportsCommand("dataset.import_path") || supportsCommand("dataset.fusion.review") || supportsCommand("dataset.fusion.start") || supportsCommand("validation.deep.start") || supportsCommand("validation.deep.cancel");
  setCapabilityPanel("dataset-choose-open", datasetVisible);
  const trainingVisible = supportsCommand("training.config") || supportsCommand("training.start") || supportsCommand("training.stop") || supportsCommand("training.output.open");
  setCapabilityPanel("training-action", trainingVisible);
  const policyVisible = supportsCommand("checkpoint.select") || supportsCommand("checkpoint.select_path") || supportsCommand("policy.start") || supportsCommand("policy.stop") || supportsCommand("policy.pose");
  setCapabilityPanel("policy-action", policyVisible);
  const calibrationVisible = supportsCommand("calibration.import") || supportsCommand("calibration.delete") || supportsRead("calibration-export");
  setCapabilityPanel("calibration-import", calibrationVisible);
  const healthVisible = supportsCommand("health.refresh") || supportsCommand("health.repair") || supportsCommand("health.certificates");
  setCapabilityPanel("health-refresh", healthVisible);
  const secondaryVisible = supportsCommand("recording.config") || datasetVisible || trainingVisible || policyVisible || supportsRead("logs.ai");
  byId("training-tab").hidden = !secondaryVisible;
  if (!secondaryVisible) byId("training-panel").hidden = true;
  else if (state.capabilities !== null && supportsCommand("recording.config") && !datasetVisible && !trainingVisible && !policyVisible) byId("training-tab").textContent = "Recording";
  else byId("training-tab").textContent = "Training & AI";
  const controlLog = byId("logs-body").closest("section.log-panel");
  if (controlLog) controlLog.hidden = !supportsRead("logs");
  const aiLog = byId("ai-logs-body").closest("section.log-panel");
  if (aiLog) aiLog.hidden = !supportsRead("logs.ai");
}
const progressText = (value) => {
  if (!value || typeof value !== "object" || Array.isArray(value)) return text(value);
  const step = Number(value.step) || 0;
  const total = Number(value.total) || 0;
  if (step <= 0 && total <= 0 && value.loss === null) return "—";
  const base = total > 0 ? `${step} / ${total}` : String(step);
  return value.loss === null || value.loss === undefined ? base : `${base} — loss ${value.loss}`;
};
const detail = (target, rows) => {
  target.replaceChildren();
  for (const [label, value] of rows) { const row = document.createElement("div"); const key = document.createElement("dt"); const datum = document.createElement("dd"); key.textContent = label; datum.textContent = text(value); if (typeof value === "string" && value.length > 28) datum.title = value; row.append(key, datum); target.append(row); }
};
const status = (name, value) => { const node = byId(`${name}-status`); const valueText = text(value || "unknown"); node.textContent = valueText; node.dataset.status = valueText.toLowerCase(); };
const formatTime = (value) => { if (!value) return "—"; const date = new Date(value); return Number.isNaN(date.valueOf()) ? String(value) : date.toLocaleString(); };
const operation = (name, values) => { status(name, values.status); detail(byId(`${name}-details`), values.rows); };

export {
  POLL_MS, MAX_BACKOFF_MS, MAX_VISIBLE_LOGS, state, byId, text,
  setConnectionStatus, responseError, friendlyError, supportsCommand, supportsRead, supportsFeature,
  applyCapabilities, progressText, detail, status, operation, formatTime, setText
};
