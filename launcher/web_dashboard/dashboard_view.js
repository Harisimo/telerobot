import {
  MAX_VISIBLE_LOGS, state, byId, text, supportsCommand, supportsFeature,
  applyCapabilities, progressText, detail, status, operation, formatTime, setText,
  friendlyError
} from "./dashboard_core.js";
import { guard, applyServerControl } from "./edit_guard.js";

// B7 display order for the Custom bindings editor: Grip, Trigger, A / X,
// B / Y, then the two thumbstick axes (Up / Down, Left / Right). All six
// inputs have an editor row; Clutch (engage) is an ordinary action on the
// eligible rows (see the snapshot compatibility table), so there is no
// separate selector.
const CONTROL_BINDING_INPUT_ORDER = [
  "grip", "trigger", "face_primary", "face_secondary",
  "thumbstick_y", "thumbstick_x",
];

function renderSnapshot(snapshot) {
  const serverTimeMs = Date.parse(snapshot.server_time);
  if (Number.isFinite(serverTimeMs)) state.serverClockOffsetMs = serverTimeMs - Date.now();
  const isNewInstance = state.instanceId && state.instanceId !== snapshot.supervisor_instance_id;
  if (isNewInstance) {
    window.location.reload();
    return;
  }
  // Polls and command completion requests can finish out of order. A stale
  // scanning snapshot must never reopen a dialog already closed by a newer
  // terminal assignment snapshot.
  if (state.instanceId === snapshot.supervisor_instance_id && snapshot.revision < state.revision) return;
  state.instanceId = snapshot.supervisor_instance_id; state.revision = snapshot.revision;
  byId("instance-id").textContent = text(snapshot.supervisor_instance_id); byId("revision").textContent = text(snapshot.revision); byId("generated-at").textContent = formatTime(snapshot.generated_at);
  operation("supervisor", { status: "running", rows: [["Schema", snapshot.schema_version], ["Snapshot", formatTime(snapshot.generated_at)]] });
  const interlocks = snapshot.interlocks || [];
  const desired = snapshot.settings?.desired || {};
  // Desired values may be admitted before the WSL controller confirms that
  // the live process applied them.  The applied projection is authoritative
  // for the controls while a live update is pending or rejected.
  const applied = snapshot.settings?.applied || {};
  const teleop = { ...desired, ...applied };
  const teleopApply = snapshot.settings?.revisions?.teleop || {};
  if (teleopApply.status === "rejected") {
    const teleopControls = [
      "teleop-workspace-scale", "teleop-gripper-trigger", "teleop-motion-smoothing",
      "teleop-natural-wrist-arc",
      "teleop-gripper-speed", "teleop-movement-clamps", "teleop-joint-custom-deg",
      "teleop-end-effector-custom-cm", "teleop-frequency",
      "teleop-control-scheme",
      "teleop-binding-grip", "teleop-binding-trigger", "teleop-binding-face_primary",
      "teleop-binding-face_secondary", "teleop-binding-thumbstick_y",
      "teleop-binding-thumbstick_x",
    ].map((id) => byId(id)).filter(Boolean);
    if (teleopControls.some((control) => guard.groupFor(control))) {
      guard.noteSubmitFailed(teleopControls);
    }
  }
  // A live dataset fusion owns the same volumes training and deep validation
  // write to (the server enforces this symmetric gate with the
  // dataset_fusion_active reason).  The polled fusion snapshot is the only
  // browser-visible signal for that async rejection, so reflect it honestly.
  const fusionBusy = ["reviewing", "running"].includes((desired.dataset_fusion || {}).status);
  applyCapabilities(desired.capabilities);
  state.cameraAssignment = desired.camera_assignment || {};
  state.serverStartBlocked = interlocks.some((item) => (item.blocked_commands || []).includes("server.start"));
  const server = snapshot.server || {}; const previousServerStatus = state.serverStatus; state.serverStatus = server.status || "unknown";
  // The last live telemetry sample belongs to the session that just ended.
  // Reset the slot to its placeholder the moment the server reports stopped
  // so a completed run can never present its final sample as current status.
  if (["running", "stopping"].includes(previousServerStatus) && serverIsStopped(state.serverStatus)) state.logTelemetry = "";
  state.serverLastErrorCode = server.last_error_code || null; operation("server", { status: server.status, rows: [["Ready", server.ready], ["Started", formatTime(server.started_at)], ["Stopped", formatTime(server.stopped_at)], ["Last exit", server.last_exit_code], ["Last error", server.last_error_code], ["Restart pending", server.restart_pending]] }); renderServerAction(server); renderStartupProgress(snapshot.startup || {}, server);
  const robot = snapshot.robot || {}; operation("robot", { status: robot.status, rows: [["Operation", robot.active_operation], ["Backend session", robot.backend_session_id]] }); renderResetAction(server, robot, snapshot.policy || {});
  const recording = snapshot.recording || {}; operation("recording", { status: recording.status, rows: [["Dataset", recording.dataset_id], ["Episode", recording.episode_index]] });
  const dataset = snapshot.dataset || {}; operation("dataset", { status: dataset.status, rows: [["Identity", dataset.identity || dataset.name], ["Exists", dataset.exists], ["Fresh target", dataset.fresh_target_required]] });
  const validation = snapshot.validation || {};
  const previousValidationStatus = state.validationStatus;
  state.validationStatus = validation.status || "unknown";
  state.validationMode = validation.mode || "";
  if (validation.status === "running" && previousValidationStatus !== "running") state.validationDetailsOpen = false;
  if (previousValidationStatus === "running" && validation.status === "succeeded" && validation.mode === "deep") state.validationDetailsOpen = true;
  operation("validation", { status: validation.status, rows: [["Mode", validation.mode], ["Progress", progressText(validation.progress)], ["Summary", validation.summary]] });
  const training = snapshot.training || {}; operation("training", { status: training.status, rows: [["Run", training.run_id], ["Policy", training.policy_type], ["Progress", progressText(training.progress)]] });
  const checkpoint = snapshot.checkpoint || {}; operation("checkpoint", { status: checkpoint.status, rows: [["Selection", checkpoint.selection], ["Dataset", checkpoint.associated_dataset_id], ["Compatibility", checkpoint.compatibility]] });
  const policy = snapshot.policy || {}; operation("policy", { status: policy.status, rows: [["Phase", policy.phase], ["Sequence", policy.sequence], ["Stop reason", policy.stop_reason]] });
  state.launcherTogglesLastSnapshot = { ...(desired.launcher_toggles || {}) };
  // Confirm admitted panel saves BEFORE rendering: only a snapshot strictly
  // newer than a submit (revision > submitRevision) whose values match the
  // latest user intent adopts the server values in this same cycle. Anything
  // older keeps bridging inside the guard, so a stale snapshot can never
  // visually undo a newer command.
  const confirmResult = guard.confirmPendingGroup(collectGuardConfirmValues(teleop, snapshot), snapshot.revision);
  renderLauncherToggles(desired.launcher_toggles || {}, server.status, snapshot.revision);
  renderCameraProfile(desired.camera_profile || {}, server.status, snapshot.revision);
  renderCameraRoles(desired.camera_assignment || {}, server.status, snapshot.revision);
  renderTeleop(teleop, desired.teleop_options || {}, snapshot.revision);
  renderTeleopPerformance(desired.runtime_telemetry || {}, server.status);
  renderTeleopTrace(snapshot.trace, server.status);
  state.recordingTarget = desired.recording_target || {};
  state.recordingLastSnapshot = { ...(desired.recording_config || {}) };
  renderRecordingConfig(desired.recording_config || {}, server.status, snapshot.revision);
  renderDatasetLibrary(desired.dataset_library || [], dataset, validation, server.status, fusionBusy, snapshot.revision);
  if (typeof window.renderDatasetFusion === "function") {
    window.renderDatasetFusion(desired.dataset_fusion || null, validation, server.status);
  }
  state.trainingLastSnapshot = { ...(desired.training_config || {}) };
  renderTraining(desired.training_config || {}, training, validation, desired.policy_addons || {}, fusionBusy);
  renderPolicy(desired.trained_runs || {}, desired.inference_config || {}, checkpoint, policy, server, dataset, snapshot.revision);
  renderHealth(desired.system_health || {}, server.status);
  renderCalibration(desired.calibration || {}, server.status);
  renderCameras(snapshot.cameras || []); renderInterlocks(interlocks);
  // Panel success/expiry notes run after the renders so their exact status
  // text is not overwritten by render defaults (renders skip status text
  // while the panel's dirty flag is still set).
  for (const group of confirmResult.confirmedGroups) {
    if (typeof group.onConfirmed === "function") group.onConfirmed();
  }
  for (const group of confirmResult.expiredGroups) {
    if (typeof group.onExpired === "function") group.onExpired();
  }
}
// Server values for every guard-owned control, keyed by element id. Role
// selects carry list-scoped ids (see updateCameraRoleCard); detached selects
// from a previous candidate set fall back to their current DOM value so they
// can never block confirmation of the live group.
function collectGuardConfirmValues(desired, snapshot) {
  const values = {};
  const toggles = desired.launcher_toggles || {};
  values["dummy-mode"] = Boolean(toggles.dummy_mode);
  values["no-cameras-mode"] = Boolean(toggles.no_cameras_mode);
  values["debug-logs"] = Boolean(toggles.debug_logs);
  const profile = desired.camera_profile || {};
  values["camera-resolution"] = profile.resolution || "";
  values["camera-fps"] = profile.fps === undefined || profile.fps === null ? "" : profile.fps;
  values["teleop-workspace-scale"] = desired.workspace_scale || "";
  values["teleop-gripper-trigger"] = desired.gripper_trigger_mode || "";
  values["teleop-motion-smoothing"] = desired.motion_smoothing || "";
  values["teleop-gripper-speed"] = desired.gripper_speed_mode || "";
  values["teleop-wrist-roll-speed"] = desired.wrist_roll_speed_mode || "";
  values["teleop-natural-wrist-arc"] = desired.natural_wrist_arc || "Off";
  values["teleop-movement-clamps"] = sharedClampDisplay(desired.joint_movement_clamp, desired.end_effector_movement_clamp);
  values["teleop-joint-custom-deg"] = Number(desired.joint_movement_clamp_custom_deg) || 10;
  values["teleop-end-effector-custom-cm"] = (Number(desired.end_effector_movement_clamp_custom_cm) || 10) * 10;
  values["teleop-frequency"] = Number(desired.teleop_frequency) || 30;
  // The main-page scheme select carries the applied scheme token in .value:
  // the payload carries one control_scheme key, so this entry intentionally
  // uses a direct assignment. Keep it that way: the C1 confirmation
  // extractor derives payload keys from direct per-key assignments out of
  // the desired settings.
  values["teleop-control-scheme"] = desired.control_scheme || "";
  // Bindings confirm by element id: the payload carries one control_bindings
  // object, so these entries intentionally use computed keys. Keep it that
  // way: the C1 confirmation extractor derives payload keys from direct
  // per-key assignments out of the desired settings, and a per-input line in
  // that shape would falsely advertise one payload key per input.
  const storedControlBindings = desired.control_bindings || {};
  for (const inputId of CONTROL_BINDING_INPUT_ORDER) {
    values[`teleop-binding-${inputId}`] = storedControlBindings[inputId] || "";
  }
  const recording = desired.recording_config || {};
  values["recording-enabled"] = Boolean(recording.enabled);
  values["recording-dataset-name"] = recording.dataset_name || "";
  values["recording-push-to-hub"] = Boolean(recording.push_to_hub);
  values["recording-reset-after"] = recording.reset_after_recording !== false;
  const repository = String(recording.repository_id || "");
  const separator = repository.indexOf("/");
  values["recording-hf-owner"] = separator >= 0 ? repository.slice(0, separator) : "";
  values["recording-hf-repository"] = separator >= 0 ? repository.slice(separator + 1) : repository;
  values["dataset-library"] = (snapshot.dataset || {}).path || "";
  const inference = desired.inference_config || {};
  values["policy-task-instruction"] = inference.task_instruction || "";
  values["policy-action-smoothing"] = inference.action_smoothing || "off";
  const candidates = state.cameraAssignment.candidates || [];
  for (const select of document.querySelectorAll("select.camera-role-select")) {
    if (!select.id) continue;
    const candidate = candidates.find((item) => item.key === select.dataset.key);
    values[select.id] = candidate ? (candidate.role || "disabled") : select.value;
  }
  return values;
}
function renderLauncherToggles(toggles, serverStatus, revision = state.revision) {
  state.launcherTogglesLastSnapshot = { ...toggles };
  const stopped = serverIsStopped(serverStatus);
  const fields = [["dummy-mode", "dummy_mode"], ["no-cameras-mode", "no_cameras_mode"], ["debug-logs", "debug_logs"]];
  for (const [id, key] of fields) {
    const input = byId(id);
    // The guard owns the value: user edits and admitted-but-unapplied saves
    // keep the local checkbox; only clean controls take the snapshot.
    applyServerControl(input, Boolean(toggles[key]), revision);
    input.disabled = !stopped || state.launcherTogglesPending;
  }
  if (!state.launcherTogglesPending) byId("launcher-toggles-status").textContent = stopped ? "" : "Stop the server before changing system toggles.";
}
function setOptions(select, values) {
  const normalized = (values || []).map((item) => typeof item === "object" ? { value: String(item.value), text: String(item.text) } : { value: String(item), text: String(item) });
  const key = normalized.map((item) => `${item.value}\u0000${item.text}`).join("\u0001");
  if (select.dataset.optionsKey === key) return;
  select.dataset.optionsKey = key;
  select.replaceChildren();
  for (const item of normalized) { const option = document.createElement("option"); option.value = item.value; option.textContent = item.text; select.append(option); }
}
function renderCameraProfile(profile, serverStatus, revision = state.revision) {
  const resolution = byId("camera-resolution");
  const fps = byId("camera-fps");
  const apply = byId("camera-profile-apply");
  setOptions(resolution, profile.resolution_options);
  setOptions(fps, profile.fps_options);
  applyServerControl(resolution, profile.resolution || "", revision);
  applyServerControl(fps, profile.fps === undefined ? "" : String(profile.fps), revision);
  const serverStopped = ["idle", "failed", "succeeded", "cancelled"].includes(serverStatus);
  const serverRunning = serverStatus === "running";
  const restartSupported = supportsCommand("camera.profile.restart");
  const stable = serverStopped || (serverRunning && restartSupported);
  resolution.disabled = !stable || state.cameraProfilePending;
  fps.disabled = !stable || state.cameraProfilePending;
  apply.disabled = !stable || !state.cameraProfileDirty || state.cameraProfilePending;
  apply.textContent = serverRunning && restartSupported ? "Apply & Restart Server" : "Apply Camera Profile";
  if (!state.cameraProfileDirty && !state.cameraProfilePending) byId("camera-profile-status").textContent = serverRunning ? (restartSupported ? "Select a new profile to perform a controlled restart." : "Stop the server before changing the camera profile.") : "Changes apply on the next server launch.";
}
function renderCameraRoles(assignment, serverStatus, revision = state.revision) {
  // Camera-role probing happens before any robot/WSL/backend work.  The
  // server lifecycle correctly says "starting", but role selection remains
  // safe and must stay interactive while that start is paused.
  const stopped = ["idle", "failed", "succeeded", "cancelled"].includes(serverStatus) || cameraAssignmentWaiting(assignment);
  const scanning = assignment.scan_status === "running";
  const scan = byId("camera-scan");
  const save = byId("camera-roles-apply");
  scan.disabled = !stopped || state.cameraRolesPending || scanning;
  scan.textContent = scanning ? "Capturing previews..." : "Scan Cameras";
  const candidates = assignment.candidates || [];
  const candidateKey = candidates.map((item) => item.key).join("\u0000");
  if (state.cameraRoleSelectionKey !== candidateKey) {
    state.cameraRoleSelectionKey = candidateKey;
    state.cameraRoleSelections = Object.fromEntries(candidates.map((camera) => [camera.key, camera.role || "disabled"]));
    state.cameraRolesDirty = false;
  } else if (!state.cameraRolesDirty && !state.cameraRolesPending && !state.cameraAssignmentSubmitting) {
    for (const camera of candidates) state.cameraRoleSelections[camera.key] = camera.role || "disabled";
  }
  renderCameraRoleCards(byId("camera-role-list"), assignment, stopped, scanning, revision, "camera-role-main-");
  save.hidden = candidates.length === 0;
  save.disabled = !stopped || !state.cameraRolesDirty || state.cameraRolesPending || state.cameraAssignmentSubmitting || scanning || !cameraRoleAssignmentsValid();
  if (!stopped) byId("camera-roles-status").textContent = "Stop the server before scanning or changing camera roles.";
  else if (assignment.scan_status === "required") byId("camera-roles-status").textContent = "Assign and save camera roles before launching the server. Scan Cameras to capture identification previews.";
  else if (assignment.scan_status === "failed") byId("camera-roles-status").textContent = "No connected cameras were found.";
  else if (!state.cameraRolesDirty && !state.cameraRolesPending) byId("camera-roles-status").textContent = candidates.length ? "Camera roles are ready." : "Scan to identify connected cameras.";
  renderCameraAssignmentDialog(assignment, stopped, scanning, revision);
}
function cameraRoleAssignments() {
  return (state.cameraAssignment.candidates || []).map((camera) => ({ key: camera.key, role: state.cameraRoleSelections[camera.key] || "disabled" }));
}
function cameraRoleAssignmentsValid() {
  const enabled = cameraRoleAssignments().filter((item) => item.role !== "disabled");
  return enabled.length > 0 && new Set(enabled.map((item) => item.role)).size === enabled.length;
}
function createCameraRoleCard(camera) {
  const card = document.createElement("label");
  card.className = "assignment-card";
  card.dataset.cameraKey = camera.key;
  const name = document.createElement("strong"); name.className = "camera-role-name";
  const identity = document.createElement("span"); identity.className = "camera-role-identity";
  const preview = document.createElement("div"); preview.className = "camera-preview preview-placeholder"; preview.dataset.cameraPreview = "true";
  const select = document.createElement("select"); select.className = "camera-role-select"; select.dataset.key = camera.key;
  select.addEventListener("change", () => {
    state.cameraRoleSelections[camera.key] = select.value;
    state.cameraRolesDirty = true;
    // The page list and the dialog list mirror the same shared selection.
    // Sync the twin select before the shared re-render below, so the guard
    // owns both and the poll cannot revert the twin to the old server role.
    for (const twin of document.querySelectorAll("select.camera-role-select")) {
      if (twin.dataset.key !== camera.key || twin === select) continue;
      if (document.activeElement !== twin) twin.value = select.value;
      guard.noteUserEdit(twin);
    }
    guard.noteUserEdit(select);
    // This updates the buttons and the matching card in the other view,
    // without replacing this select while its native menu is in use.
    renderCameraRoles(state.cameraAssignment, state.serverStatus);
  });
  card.append(name, identity, preview, select);
  return card;
}
function updateCameraRoleCard(card, camera, roleOptions, stopped, scanning, revision, idPrefix) {
  card.dataset.cameraKey = camera.key;
  card.querySelector(".camera-role-name").textContent = camera.name || camera.busid || "Camera";
  card.querySelector(".camera-role-identity").textContent = camera.busid || "Camera device";
  let preview = card.querySelector("[data-camera-preview]");
  const previewIsImage = preview.tagName === "IMG";
  if (Boolean(camera.preview_url) !== previewIsImage) {
    const replacement = document.createElement(camera.preview_url ? "img" : "div");
    replacement.dataset.cameraPreview = "true";
    preview.replaceWith(replacement);
    preview = replacement;
  }
  preview.className = camera.preview_url ? "camera-preview" : "camera-preview preview-placeholder";
  if (camera.preview_url) {
    if (preview.src !== new URL(camera.preview_url, location.href).href) preview.src = camera.preview_url;
    preview.alt = `Preview from ${camera.name || camera.busid || "camera"}`;
  } else {
    preview.removeAttribute("src");
    preview.textContent = camera.preview_status === "pending" ? "Capturing preview..." : "Preview unavailable";
  }
  const select = card.querySelector(".camera-role-select");
  // List-scoped stable ids (page list vs dialog list) so the guard can own
  // each select across polls while the candidate set is unchanged.
  select.id = `${idPrefix}${String(camera.key).replace(/[^A-Za-z0-9_-]/g, "_") || "unknown"}`;
  setOptions(select, roleOptions);
  const serverRole = camera.role || "disabled";
  // Polling must never overwrite an open/focused native dropdown. Its
  // change handler has already kept the shared selection state current.
  // Otherwise the guard decides: clean controls adopt the server role (and
  // the shared selection follows), while user edits and admitted-but-
  // unapplied saves keep their local value.
  if (document.activeElement !== select) {
    const decision = applyServerControl(select, serverRole, revision);
    if (decision.write) state.cameraRoleSelections[camera.key] = serverRole;
    else if (select.value !== (state.cameraRoleSelections[camera.key] || "disabled")) {
      select.value = state.cameraRoleSelections[camera.key] || "disabled";
    }
  }
  const disabled = !stopped || state.cameraRolesPending || state.cameraAssignmentSubmitting || scanning;
  if (select.disabled !== disabled) select.disabled = disabled;
}
function renderCameraRoleCards(list, assignment, stopped, scanning, revision = state.revision, idPrefix = "camera-role-main-") {
  const existing = new Map(Array.from(list.children).map((card) => [card.dataset.cameraKey, card]));
  const retained = new Set();
  let previous = null;
  for (const camera of assignment.candidates || []) {
    let card = existing.get(camera.key);
    if (!card) card = createCameraRoleCard(camera);
    updateCameraRoleCard(card, camera, assignment.role_options, stopped, scanning, revision, idPrefix);
    const expectedBefore = previous ? previous.nextSibling : list.firstChild;
    if (card !== expectedBefore) list.insertBefore(card, expectedBefore);
    previous = card;
    retained.add(card);
  }
  for (const card of existing.values()) if (!retained.has(card)) card.remove();
}
function cameraAssignmentWaiting(assignment = state.cameraAssignment) {
  return Boolean(assignment.resume_pending) || ["scanning", "awaiting_roles"].includes(assignment.workflow_state);
}
function renderCameraAssignmentDialog(assignment, stopped, scanning, revision = state.revision) {
  const dialog = byId("camera-assignment-dialog");
  const waiting = cameraAssignmentWaiting(assignment);
  const launchId = assignment.launch_id || null;
  // A launch ID is an authoritative, one-time assignment workflow. Once
  // its terminal state is observed, ignore late poll responses that still
  // describe that same scan or assignment.
  if (waiting && launchId && launchId !== state.cameraAssignmentClosedLaunchId) {
    state.cameraAssignmentDialogActive = true;
    state.cameraAssignmentOpenLaunchId = launchId;
  }
  if (state.cameraAssignmentDialogActive && !waiting) {
    state.cameraAssignmentDialogActive = false;
    state.cameraAssignmentSubmitting = false;
    state.cameraAssignmentClosedLaunchId = state.cameraAssignmentOpenLaunchId;
    state.cameraAssignmentOpenLaunchId = null;
    if (dialog.open) dialog.close();
    return;
  }
  if (!state.cameraAssignmentDialogActive) return;
  const workflow = assignment.workflow_state || assignment.scan_status;
  const candidates = assignment.candidates || [];
  const message = byId("camera-assignment-message");
  if (workflow === "scanning" || scanning) message.textContent = "Scanning connected cameras and device identities…";
  else if (workflow === "failed" || assignment.scan_status === "failed") message.textContent = "No camera preview was found. Check the camera connections, then scan again.";
  else if (candidates.length) {
    message.textContent = "Assign a role to each connected camera, then continue. The robot arm is detected automatically.";
  }
  else message.textContent = "Waiting for camera previews…";
  renderCameraRoleCards(byId("camera-assignment-role-list"), assignment, stopped, scanning, revision, "camera-role-dialog-");
  const canContinue = stopped && !scanning && !state.cameraRolesPending && !state.cameraAssignmentSubmitting && candidates.length > 0 && cameraRoleAssignmentsValid();
  byId("camera-assignment-continue").disabled = !canContinue;
  byId("camera-assignment-rescan").disabled = !stopped || scanning || state.cameraRolesPending || state.cameraAssignmentSubmitting;
  byId("camera-assignment-cancel").disabled = state.cameraAssignmentCancelPending || state.cameraAssignmentSubmitting;
  if (state.cameraAssignmentSubmitting) byId("camera-assignment-status").textContent = "Camera roles saved. Waiting for the server launch to continue...";
  else if (!state.cameraRolesPending && !state.cameraAssignmentCancelPending) byId("camera-assignment-status").textContent = canContinue ? "Roles are ready. Continue to launch the server." : (candidates.length ? "Enable at least one camera and use each active role only once." : "");
  // Scanning is intentionally non-modal. The page status and Start/Stop
  // control remain visible while the background scan runs. Show the dialog
  // only once the scan needs a role decision or recovery action.
  if (!dialog.open && typeof dialog.showModal === "function" && workflow !== "scanning" && !scanning) dialog.showModal();
}
// B7 configurable controller mapping, dashboard-local draft edition.
// Scheme options, per-input compatible actions, presets, and labels all come
// from the snapshot's teleop_options; the APPLIED validity and the effective
// mapping are backend-computed (control_bindings_valid,
// control_bindings_errors, effective_control_bindings) and never re-derived
// here. No compatibility table is hard-coded in the dashboard. Clutch
// (engage) is an ordinary action on the eligible rows, so there is no
// separate selector: the row holding engage reads "<base> — Clutch". While
// the mapping sub-page is open (state.mappingDraftActive) the draft selects
// keep their local DOM values: snapshot renders refresh only options/labels
// and never overwrite the draft, and the inline status line is owned by the
// draft validator in app.js.
function renderControlMapping(settings, options, revision = state.revision) {
  state.teleopOptions = options || {};
  state.lastTeleopSettings = settings || {};
  // The applied mapping is the snapshot truth used by non-mapping auto-saves
  // (leak prevention) and by Back-to-Controls discard. It never follows the
  // hidden draft DOM.
  state.appliedMapping = {
    scheme: settings.control_scheme || "Standard",
    bindings: { ...(settings.control_bindings || {}) },
  };
  const draftActive = Boolean(state.mappingDraftActive);
  const appliedScheme = settings.control_scheme || "Standard";
  const mappingDisabled = state.teleopPending || (state.serverStatus === "running" && !supportsFeature("teleop_live"));
  // Main-page Control Scheme select: the single desktop scheme control. Its
  // value follows the applied scheme; the guard owns the value so a fresh
  // pick bridges the admission gap. The options are the server-provided
  // scheme list with snapshot labels; a missing/empty list disables the
  // select instead of inventing tokens.
  const schemeSelect = byId("teleop-control-scheme");
  if (schemeSelect) {
    const schemeOrder = Array.isArray(options.control_scheme) ? options.control_scheme.map(String) : [];
    const schemeLabels = options.control_scheme_labels || {};
    if (schemeOrder.length) {
      setOptions(schemeSelect, schemeOrder.map((token) => ({ value: token, text: String(schemeLabels[token] || token) })));
    }
    applyServerControl(schemeSelect, appliedScheme, revision);
    schemeSelect.disabled = mappingDisabled || draftActive || schemeOrder.length === 0;
  }
  const storedBindings = draftActive
    ? Object.fromEntries(CONTROL_BINDING_INPUT_ORDER.map((inputId) => {
      const select = byId(`teleop-binding-${inputId}`);
      return [inputId, select ? select.value : ""];
    }))
    : (settings.control_bindings || {});
  // The engage holder in display order (or null when the draft holds no
  // engage, e.g. after the holder row was cycled to another action: the
  // draft is then invalid and the local validator reports it).
  const holderInput = CONTROL_BINDING_INPUT_ORDER.find(
    (inputId) => (storedBindings[inputId] || "") === "engage"
  ) || null;
  const compatibility = options.control_binding_compatibility || {};
  const actionLabels = options.control_action_labels || {};
  const inputLabels = options.control_binding_input_labels || {};
  for (const inputId of CONTROL_BINDING_INPUT_ORDER) {
    const select = byId(`teleop-binding-${inputId}`);
    if (!select) continue;
    const preserved = draftActive ? select.value : null;
    // Every row offers its FULL snapshot compatibility list: engage is an
    // ordinary action on the eligible rows. Generic over the metadata; no
    // input list is hard-coded here.
    const compatible = compatibility[inputId] || options.control_binding_actions || [];
    setOptions(select, compatible.map((action) => ({ value: String(action), text: String(actionLabels[action] || action) })));
    if (draftActive && preserved !== null && preserved !== "") {
      try { select.value = preserved; } catch (error) { /* keep DOM */ }
    } else if (!draftActive) {
      applyServerControl(select, storedBindings[inputId] || "", revision);
    }
    // Human-readable row labels come from the snapshot input labels; the row
    // holding engage carries the "<base> — Clutch" suffix instead.
    const labelNode = byId(`teleop-binding-${inputId}-label`);
    if (labelNode) {
      const base = String(inputLabels[inputId] || labelNode.textContent || inputId);
      const withoutSuffix = base.replace(/\s+—\s+Clutch$/, "");
      labelNode.textContent = inputId === holderInput ? `${withoutSuffix} — Clutch` : withoutSuffix;
    }
    select.disabled = mappingDisabled || !draftActive;
  }
  // Sub-page visibility: the normal Controls page stays uncluttered behind
  // the nav button; the dedicated mapping page hosts the editor.
  const main = byId("teleop-controls-main");
  const subpage = byId("teleop-mapping-subpage");
  const openButton = byId("teleop-mapping-open");
  const backButton = byId("teleop-mapping-back");
  const applyButton = byId("teleop-mapping-apply");
  if (main) main.hidden = draftActive;
  if (subpage) subpage.hidden = !draftActive;
  if (openButton) openButton.disabled = mappingDisabled || appliedScheme !== "Custom";
  if (backButton) backButton.disabled = state.teleopPending;
  // Custom-only bindings editor: the grid is shown whenever the draft is
  // open. Gripper contextual rows below always follow the backend EFFECTIVE
  // mapping, never the draft.
  const editor = byId("teleop-control-bindings");
  if (editor) editor.hidden = !draftActive;
  const summary = byId("teleop-mapping-summary");
  if (summary && !draftActive) {
    const schemeLabel = String((options.control_scheme_labels || {})[appliedScheme] || appliedScheme);
    if (appliedScheme === "Custom") {
      summary.textContent = `Applied: ${schemeLabel}. Select Edit Custom Mapping to change bindings.`;
    } else {
      // Options hint rendered from the server-provided order (display prose
      // only; the select logic never invents tokens).
      const orderText = (Array.isArray(options.control_scheme) && options.control_scheme.length ? options.control_scheme.map(String) : ["Standard", "Alternative", "Custom"]).join(" → ");
      summary.textContent = `Applied: ${schemeLabel}. Control Scheme options: ${orderText}. Select Custom to edit bindings.`;
    }
  }
  // While the draft is active the Apply control is owned by the local draft
  // validator (app.js refreshMappingDraftUI): a snapshot render must never
  // re-enable Apply under an invalid draft. Only force-disable while a save
  // is in flight; otherwise leave the validator's state untouched.
  if (applyButton) {
    if (!draftActive) applyButton.disabled = state.teleopPending;
    else if (state.teleopPending) applyButton.disabled = true;
  }
  // Contextual gripper rows follow the backend-computed EFFECTIVE mapping:
  // the Standard fallback always carries gripper_analog. Preference reversal:
  // the trigger-direction row ALWAYS stays visible; without an effective
  // analog gripper its select is disabled (non-interactive) instead of the
  // row hiding. The value persists untouched and is still submitted normally.
  // A mapping with no gripper motion at all keeps hiding the speed row (that
  // row's historical hide behavior is unchanged). Source is always the
  // EFFECTIVE applied mapping, never the draft.
  const effectiveActions = Object.values(settings.effective_control_bindings || {});
  const hasAnalogGripper = effectiveActions.includes("gripper_analog");
  const hasAnyGripperMotion = effectiveActions.some((action) => action === "gripper_analog" || action === "gripper_open" || action === "gripper_close");
  // E1: the wrist roll speed row mirrors the grip-speed hide convention
  // over the roll actions (analog or digital).
  const hasAnyWristRollMotion = effectiveActions.some((action) => action === "wrist_roll_analog" || action === "wrist_roll_left" || action === "wrist_roll_right");
  const triggerRow = byId("teleop-gripper-trigger-row");
  if (triggerRow) triggerRow.hidden = false;
  const triggerSelect = byId("teleop-gripper-trigger");
  if (triggerSelect && !hasAnalogGripper) triggerSelect.disabled = true;
  const speedRow = byId("teleop-gripper-speed-row");
  if (speedRow) speedRow.hidden = !hasAnyGripperMotion;
  const wristSpeedRow = byId("teleop-wrist-roll-speed-row");
  if (wristSpeedRow) wristSpeedRow.hidden = !hasAnyWristRollMotion;
  // Server-derived validity display when NOT editing: formats the backend's
  // verdict only. While the draft is active the inline status line is owned
  // by the local draft validator (app.js) so polling can never overwrite an
  // in-progress reason.
  if (draftActive) return;
  const mappingStatus = byId("teleop-control-mapping-status");
  if (mappingStatus) {
    // Brief post-Apply confirmation (Quest parity): the authoritative echo
    // confirmed the exact draft payload. Reopening the editor clears it.
    if (state.mappingAppliedFlash) {
      mappingStatus.textContent = "Mapping applied";
      return;
    }
    const selectedScheme = appliedScheme;
    const draftValid = settings.draft_control_bindings_valid !== undefined
      ? settings.draft_control_bindings_valid
      : settings.control_bindings_valid;
    if (selectedScheme !== "Custom") {
      mappingStatus.textContent = "";
    } else if (draftValid === false) {
      // Closed-page fallback stays id-free (Quest parity): backend error
      // entries carry raw input/action ids in both fields, so no per-error
      // detail suffix is rendered here. The full reasons remain visible in
      // the open editor's draft validator.
      mappingStatus.textContent = "Mapping invalid — Standard fallback is currently effective.";
    } else {
      mappingStatus.textContent = "Custom mapping valid.";
    }
  }
}
// Shared movement-clamp select: the canonical mode order is the
// server-provided snapshot option list (options.joint_movement_clamp /
// options.end_effector_movement_clamp, sourced from launcher_options.py and
// config.py via supervisor_snapshot.py). No dashboard-side enum is kept. A
// legacy snapshot whose joint/EE fields disagree renders a transient Mixed
// option (display-only, never written back); picking any canonical mode
// writes that token to BOTH backend fields (see onClampSelectChange in
// app.js) and drops the transient option.
function clampSelectValue(select) {
  if (!select || select.value === null || select.value === undefined) return "";
  return String(select.value);
}
function sharedClampDisplay(jointValue, eeValue) {
  const joint = jointValue || "";
  const ee = eeValue || "";
  if (joint && ee) return joint === ee ? joint : "Mixed";
  return joint || ee || "Medium";
}
function syncClampMixedOption(select, display) {
  if (!select) return;
  const options = select.options ? Array.from(select.options) : [];
  const mixed = options.find((option) => String(option.value) === "Mixed");
  if (display === "Mixed" && !mixed) {
    const option = document.createElement("option");
    option.value = "Mixed";
    option.textContent = "Mixed";
    select.append(option);
  } else if (display !== "Mixed" && mixed && typeof mixed.remove === "function") {
    mixed.remove();
  }
}
function renderClampSelect(select, jointOptions, eeOptions, jointValue, eeValue, revision) {
  if (!select) return;
  const optionValues = jointOptions && jointOptions.length ? jointOptions : (eeOptions || []);
  const normalized = (optionValues || []).map((item) => typeof item === "object" ? String(item.value) : String(item));
  if (normalized.length) setOptions(select, normalized);
  // K1: track BOTH real per-field modes across renders. The select VALUE
  // is the shared display (Mixed when the pair disagrees); the saved/payload
  // state is always the pair of real tokens in dataset.jointMode /
  // dataset.eeMode plus the last known good snapshot pair on
  // state.lastClampModes. Mixed is display-only and is never stored as a
  // per-field token.
  const jointToken = jointValue === null || jointValue === undefined ? "" : String(jointValue);
  const eeToken = eeValue === null || eeValue === undefined ? "" : String(eeValue);
  const previous = (state.lastClampModes && typeof state.lastClampModes === "object") ? state.lastClampModes : {};
  const snapshotJoint = jointToken !== "" && jointToken !== "Mixed" ? jointToken : (typeof previous.joint === "string" ? previous.joint : "");
  const snapshotEe = eeToken !== "" && eeToken !== "Mixed" ? eeToken : (typeof previous.ee === "string" ? previous.ee : "");
  if (snapshotJoint !== "" || snapshotEe !== "" || previous.joint || previous.ee) {
    state.lastClampModes = { joint: snapshotJoint, ee: snapshotEe };
  } else if (!state.lastClampModes) {
    state.lastClampModes = { joint: "", ee: "" };
  }
  // The guard owns the value: fresh picks survive the poll and
  // admitted-but-unapplied saves bridge until the snapshot confirms them.
  // applyServerControl writes select.value only when clean; a dirty/pending
  // user pick keeps its value until the snapshot confirms it. Rendering never
  // writes to the backend (no fetch here). Per-field datasets follow the
  // snapshot only while the render owns the select; a dirty/pending user
  // pick keeps its pair until the snapshot confirms it.
  const display = sharedClampDisplay(jointValue, eeValue);
  syncClampMixedOption(select, display);
  const decision = applyServerControl(select, display, revision);
  if (!select.dataset) select.dataset = {};
  const needsSeed = !select.dataset.jointMode || !select.dataset.eeMode;
  if ((decision && decision.write) || needsSeed) {
    if (jointToken !== "" && jointToken !== "Mixed") select.dataset.jointMode = jointToken;
    else if (needsSeed && snapshotJoint !== "" && snapshotJoint !== "Mixed") select.dataset.jointMode = snapshotJoint;
    if (eeToken !== "" && eeToken !== "Mixed") select.dataset.eeMode = eeToken;
    else if (needsSeed && snapshotEe !== "" && snapshotEe !== "Mixed") select.dataset.eeMode = snapshotEe;
    if (needsSeed) {
      if (!select.dataset.jointMode || select.dataset.jointMode === "Mixed") {
        select.dataset.jointMode = snapshotJoint && snapshotJoint !== "Mixed" ? snapshotJoint : display === "Mixed" ? "Medium" : (display || "Medium");
      }
      if (!select.dataset.eeMode || select.dataset.eeMode === "Mixed") {
        select.dataset.eeMode = snapshotEe && snapshotEe !== "Mixed" ? snapshotEe : display === "Mixed" ? "Medium" : (display || "Medium");
      }
      if (select.dataset.jointMode === "Mixed") select.dataset.jointMode = "Medium";
      if (select.dataset.eeMode === "Mixed") select.dataset.eeMode = "Medium";
    }
  }
}
function renderTeleop(settings, options, revision = state.revision) {
  const fields = [
    ["teleop-workspace-scale", "workspace_scale"],
    ["teleop-gripper-trigger", "gripper_trigger_mode"],
    ["teleop-motion-smoothing", "motion_smoothing"],
    ["teleop-gripper-speed", "gripper_speed_mode"],
    ["teleop-wrist-roll-speed", "wrist_roll_speed_mode"],
    ["teleop-natural-wrist-arc", "natural_wrist_arc"]
  ];
  for (const [id, key] of fields) {
    const select = byId(id);
    setOptions(select, options[key]);
    // The guard owns the value: mid-typing/fresh picks survive the poll and
    // admitted-but-unapplied saves bridge until the snapshot confirms them.
    applyServerControl(select, settings[key] || "", revision);
    select.disabled = state.teleopPending || (state.serverStatus === "running" && !supportsFeature("teleop_live"));
  }
  // The shared Movement Clamps select shares the same live-update/disabled/
  // pending gating as the surrounding selects. Its mode order comes from the
  // server-provided option lists above; one control writes the same token to
  // both backend fields (see saveTeleop in app.js).
  const clampDisabled = state.teleopPending || (state.serverStatus === "running" && !supportsFeature("teleop_live"));
  const sharedSelect = byId("teleop-movement-clamps");
  renderClampSelect(sharedSelect, options.joint_movement_clamp, options.end_effector_movement_clamp, settings.joint_movement_clamp || "", settings.end_effector_movement_clamp || "", revision);
  if (sharedSelect) sharedSelect.disabled = clampDisabled;
  const sharedMode = (sharedSelect && clampSelectValue(sharedSelect)) || sharedClampDisplay(settings.joint_movement_clamp, settings.end_effector_movement_clamp);
  const custom = byId("teleop-end-effector-custom-cm");
  applyServerControl(custom, String((Number(settings.end_effector_movement_clamp_custom_cm) || 10) * 10), revision);
  custom.disabled = state.teleopPending || (state.serverStatus === "running" && !supportsFeature("teleop_live")) || sharedMode !== "Custom";
  const jointCustom = byId("teleop-joint-custom-deg");
  applyServerControl(jointCustom, String(Number(settings.joint_movement_clamp_custom_deg) || 10), revision);
  jointCustom.disabled = state.teleopPending || (state.serverStatus === "running" && !supportsFeature("teleop_live")) || sharedMode !== "Custom";
  syncClampCustomVisibility();
  const frequency = byId("teleop-frequency");
  applyServerControl(frequency, String(Number(settings.teleop_frequency) || 30), revision);
  frequency.disabled = state.teleopPending || !serverIsStopped(state.serverStatus);
  renderControlMapping(settings, options, revision);
  if (!state.teleopDirty && !state.teleopPending) byId("teleop-status").textContent = state.serverStatus === "running" ? (supportsFeature("teleop_live") ? "Changes are applied live." : "Stop the server before changing teleoperation settings.") : "Changes apply immediately unless noted. Control frequency requires a server restart.";
}
function syncClampCustomVisibility() {
  const shared = byId("teleop-movement-clamps");
  const jointRow = byId("teleop-joint-custom-row");
  const eeRow = byId("teleop-ee-custom-row");
  const custom = shared && clampSelectValue(shared) === "Custom";
  if (jointRow) jointRow.hidden = !custom;
  if (eeRow) eeRow.hidden = !custom;
}
function renderTeleopPerformance(telemetry, serverStatus) {
  const active = telemetry && telemetry.session_active;
  const last = telemetry && telemetry.last_session;
  const metrics = (active ? telemetry.teleop_metrics : last?.teleop_metrics) || null;
  const list = byId("teleop-performance-list");
  const value = (key, suffix = "") => {
    const raw = metrics && metrics[key];
    return typeof raw === "number" && Number.isFinite(raw) ? `${raw.toFixed(1)}${suffix}` : "unavailable";
  };
  // A completed session presents its LAST VALID sample (the backend retains
  // it across a trailing all-unavailable snapshot); the numbers below are
  // that single sample, never whole-session averages.
  const endedKind = last ? (last.recording_status === "failed" ? "failed" : "completed") : "";
  // `target` is not a sample signal: the backend echoes the scheduler
  // constant on every metrics line, including no-sample transition lines,
  // so only real measurements count toward a valid sample (mirrors
  // `_teleop_sample_valid` in launcher/runtime_telemetry.py).
  const hasValidSample = metrics !== null && ["actual", "work", "jitter_p95", "receive_age", "ik", "read", "send", "command_path"].some((key) => typeof metrics[key] === "number" && Number.isFinite(metrics[key]));
  const rows = [
    ["Session", active ? "Current session" : (last ? `${last.recording_status === "failed" ? "Last session (failed)" : "Last session (completed)"}${telemetry.last_session_ended_at ? ` — ${new Date(Number(telemetry.last_session_ended_at) * 1000).toLocaleString()}` : ""}` : "No completed session")],
    ...(!active && last ? [["Sample", hasValidSample ? `Last valid sample from ${endedKind} session` : "No valid sample recorded"]] : []),
    ["Target", value("target", " Hz")],
    ["Clamp events", active ? (telemetry && Number.isFinite(Number(telemetry.clamp_events)) ? text(telemetry.clamp_events) : "0") : (last && Number.isFinite(Number(last.clamp_events)) ? text(last.clamp_events) : "0")],
    ["EE clamp events", metrics && Number.isFinite(Number(metrics.ee_clamp_events)) ? text(metrics.ee_clamp_events) : "0"],
    ["Actual", value("actual", " Hz")],
    ["Work", value("work", " ms")],
    ["Jitter p95", value("jitter_p95", " ms")],
    ["Overruns", metrics && metrics.overruns !== undefined ? text(metrics.overruns) : "unavailable"],
    ["Quest receive age", value("receive_age", " ms")],
    ["IK", value("ik", " ms")],
    ["Robot read", value("read", " ms")],
    ["Robot send", value("send", " ms")],
    ["Command path", value("command_path", " ms")],
  ];
  list.replaceChildren();
  for (const [label, display] of rows) {
    const row = document.createElement("div");
    const dt = document.createElement("dt"); dt.textContent = label;
    const dd = document.createElement("dd"); dd.textContent = display;
    row.append(dt, dd); list.append(row);
  }
  const capture = telemetry.capture || {};
  const running = capture.status === "capturing";
  const captureProgress = running && (capture.duration_s != null || capture.samples > 0)
    ? ` Samples: ${text(capture.samples ?? 0)}; Duration: ${Number(capture.duration_s ?? 0).toFixed(1)} s`
    : "";
  renderDiagnosticCapture(capture, running, captureProgress, serverStatus);
}
// Debug-only Testing tab: visibility follows the already-snapshotted Debug
// Mode flag (launcher_toggles.debug_logs) — no new snapshot field, and Debug
// Mode alone never starts a capture (no side effects here). Debug OFF hides
// the tab and its panel; if the user was viewing Testing, fall back to
// Control Center. Debug ON only reveals the tab; it never auto-switches.
const DASHBOARD_TABS = [
  ["control-tab", "control-panel"],
  ["training-tab", "training-panel"],
  ["testing-tab", "testing-panel"],
];
function activateTab(tabId, panelId) {
  for (const [otherTab, otherPanel] of DASHBOARD_TABS) {
    const active = otherTab === tabId;
    const tab = byId(otherTab);
    if (tab) {
      tab.classList.toggle("active", active);
      tab.setAttribute("aria-selected", String(active));
    }
    const panel = byId(otherPanel);
    if (panel) panel.hidden = !active;
  }
}
function renderTestingTabVisibility(debugOn) {
  const tab = byId("testing-tab");
  const panel = byId("testing-panel");
  if (!tab || !panel) return;
  tab.hidden = !debugOn;
  if (!debugOn) {
    const viewingTesting = !panel.hidden;
    panel.hidden = true;
    if (viewingTesting) {
      activateTab("control-tab", "control-panel");
    } else {
      tab.classList.toggle("active", false);
      tab.setAttribute("aria-selected", "false");
    }
  }
  // Debug ON: visible and selectable; never auto-navigate away from the
  // user's current tab.
}
// Startup Options manual capture row. Capability (Debug Mode) comes from the
// already-snapshotted launcher toggles — no new snapshot field — while the
// session state comes from the same fresh telemetry above, which resets on
// session begin/end, so a reconnect can never show a phantom active capture.
// Debug Mode alone never starts a file capture; only this action does.
function renderDiagnosticCapture(capture, running, captureProgress, serverStatus) {
  const start = byId("diagnostic-capture-start");
  const stop = byId("diagnostic-capture-stop");
  const statusNode = byId("diagnostic-capture-status");
  if (!start || !stop || !statusNode) return;
  const diagnosticsEnabled = state.launcherTogglesLastSnapshot
    && state.launcherTogglesLastSnapshot.debug_logs === true;
  const serverRunning = serverStatus === "running";
  start.disabled = !serverRunning || running || !diagnosticsEnabled;
  // Stopping is always safe: gate only on a live session, never on the
  // capability flag (the flag cannot change mid-session anyway — toggles
  // require a stopped server).
  stop.disabled = !serverRunning || !running;
  if (!diagnosticsEnabled) {
    statusNode.textContent = "Diagnostics: disabled — enable Debug Mode to allow capture.";
  } else if (running) {
    statusNode.textContent = `Diagnostics: enabled · Capture: recording…${captureProgress}`;
  } else if (capture.last_path) {
    statusNode.textContent = `Diagnostics: enabled · Capture: stopped · Last capture: ${text(capture.last_path)}`;
  } else {
    statusNode.textContent = "Diagnostics: enabled · Capture: stopped";
  }
  // The Testing tab lives on the same capability flag; keep it in sync with
  // every capture render (the render path for both rows).
  renderTestingTabVisibility(diagnosticsEnabled);
}
// Server-side teleop trace controls (Debug-only Testing tab). State arrives
// through the top-level snapshot `trace` field with the explicit-session
// contract `{available, session: "idle"|"recording"|"stopped", recording,
// records, last_path, files}`. Only an explicit session counts: "idle" means
// Start was never pressed (background collection is never shown as a user
// trace), "recording" is the live explicit session, "stopped" is the frozen
// Save-able session. A missing field fails closed ("Trace unavailable",
// everything disabled) and never renders a guess. The buttons post through
// the existing postCommand helper (app.js); this render only reflects the
// snapshot truthfully. No headset machinery lives here.
function traceFileName(trace) {
  const files = trace && Array.isArray(trace.files) ? trace.files : [];
  const newest = files.find((entry) => entry && typeof entry.name === "string" && entry.name !== "");
  if (newest) return newest.name;
  const lastPath = trace && typeof trace.last_path === "string" ? trace.last_path : "";
  if (!lastPath) return "";
  const parts = lastPath.split(/[/\\]/);
  return parts[parts.length - 1] || lastPath;
}
function renderTeleopTrace(trace, serverStatus) {
  const start = byId("teleop-trace-start");
  const stop = byId("teleop-trace-stop");
  const save = byId("teleop-trace-save");
  const download = byId("teleop-trace-download");
  const statusNode = byId("teleop-trace-status");
  if (!start || !stop || !save || !download || !statusNode) return;
  const present = trace !== null && typeof trace === "object" && !Array.isArray(trace);
  const capable = supportsCommand("teleop.trace");
  const serverRunning = serverStatus === "running";
  const pending = Boolean(state.teleopPending || state.teleopTracePending);
  const unavailable = present && trace.available === false;
  // Explicit-session truth: only `session === "recording"` is a live user
  // trace. The legacy `recording` boolean is ignored so background collection
  // can never render as Recording.
  const session = present && typeof trace.session === "string" ? trace.session : "";
  const isRecording = session === "recording";
  const isStoppedSession = session === "stopped";
  const isIdle = !isRecording && !isStoppedSession;
  const records = present && typeof trace.records === "number" && Number.isFinite(trace.records) && trace.records >= 0
    ? Math.floor(trace.records)
    : null;
  const lastName = present ? traceFileName(trace) : "";
  // Remember the newest artifact for the Download action (app.js); empty
  // means no file exists yet, so Download stays disabled.
  state.teleopTraceFile = lastName;
  const gated = !capable || !present || unavailable || !serverRunning || pending;
  start.disabled = gated || isRecording;
  stop.disabled = gated || !isRecording;
  // Save needs an explicit session: idle (Start never pressed, including a
  // legacy snapshot with no session) stays disabled even when a background
  // record count is present. A started 0-record session may be saved.
  save.disabled = gated || isIdle;
  download.disabled = gated || !lastName;
  if (!present) {
    statusNode.textContent = "Trace unavailable";
  } else if (unavailable) {
    statusNode.textContent = "Trace unavailable — enable Debug Mode.";
  } else if (isRecording) {
    const count = records === null ? "" : ` · ${records} records`;
    const last = lastName ? ` · Last trace: ${lastName}` : "";
    statusNode.textContent = `Recording${count}${last}`;
  } else if (isStoppedSession) {
    const count = records === null ? "" : ` · ${records} records`;
    const last = lastName ? ` · Last trace: ${lastName}` : "";
    statusNode.textContent = `Stopped${count}${last}`;
  } else {
    // Idle: no explicit session, so never show a background record count as
    // the session count; only a saved file may be named.
    const last = lastName ? ` · Last trace: ${lastName}` : "";
    statusNode.textContent = `Stopped${last}`;
  }
}
function serverIsStopped(status) { return ["idle", "failed", "succeeded", "cancelled"].includes(status); }
function renderRecordingConfig(config, serverStatus, revision = state.revision) {
  const stopped = serverIsStopped(serverStatus);
  byId("recording-task-status").textContent = `Task instruction: ${config.task_instruction || "not selected"}`;
  const fields = ["recording-enabled", "recording-dataset-name", "recording-push-to-hub", "recording-reset-after", "recording-hf-owner", "recording-hf-repository"];
  // The guard owns every value: typing, checkbox picks, and admitted-but-
  // unapplied saves all survive the poll; only clean controls take the
  // snapshot. There is exactly one ownership mechanism (no pendingValues).
  applyServerControl(byId("recording-enabled"), Boolean(config.enabled), revision);
  applyServerControl(byId("recording-dataset-name"), config.dataset_name || "", revision);
  applyServerControl(byId("recording-push-to-hub"), Boolean(config.push_to_hub), revision);
  applyServerControl(byId("recording-reset-after"), config.reset_after_recording !== false, revision);
  const repository = String(config.repository_id || "");
  const separator = repository.indexOf("/");
  applyServerControl(byId("recording-hf-owner"), separator >= 0 ? repository.slice(0, separator) : "", revision);
  applyServerControl(byId("recording-hf-repository"), separator >= 0 ? repository.slice(separator + 1) : repository, revision);
  const push = byId("recording-push-to-hub").checked;
  byId("recording-hub-fields").hidden = !push;
  for (const id of fields) byId(id).disabled = !stopped || state.recordingPending || ((id === "recording-hf-owner" || id === "recording-hf-repository") && !push);
  if (!state.recordingDirty && !state.recordingPending) byId("recording-config-status").textContent = stopped ? "Recording setup is saved for the next server launch." : "Stop the server before changing recording setup.";
}
function appendValidationText(parent, tag, className, value) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  node.textContent = value == null ? "" : String(value);
  parent.append(node);
  return node;
}
function appendValidationRows(parent, rows) {
  const list = document.createElement("dl");
  list.className = "validation-detail-rows";
  (Array.isArray(rows) ? rows : []).forEach((row) => {
    if (!row || row.label == null || row.value == null) return;
    appendValidationText(list, "dt", "", row.label);
    appendValidationText(list, "dd", "", row.value);
  });
  parent.append(list);
}
function appendValidationSection(parent, title) {
  const section = document.createElement("section");
  section.className = "validation-detail-section";
  appendValidationText(section, "h4", "", title);
  parent.append(section);
  return section;
}
function fusionSourceEpisodeCount(source) {
  for (const key of ["included_episodes", "contributed_episodes", "selected_episodes", "episode_count", "episodes", "count"]) {
    const value = Number(source?.[key]);
    if (Number.isFinite(value) && value >= 0) return value;
  }
  return Array.isArray(source?.selected_episode_indices) ? source.selected_episode_indices.length : null;
}
function renderValidationDetails(node, model) {
  node.replaceChildren();
  if (!model || typeof model !== "object") {
    appendValidationText(node, "p", "hint", "Detailed validation evidence is unavailable.");
    return;
  }
  const overview = appendValidationSection(node, "Overview");
  appendValidationRows(overview, model.overview);
  const taskSection = appendValidationSection(node, "Task");
  const tasks = Array.isArray(model.tasks) && model.tasks.length ? model.tasks : ["Task not found"];
  const taskList = document.createElement("ol");
  taskList.className = "validation-task-list";
  tasks.forEach((task) => appendValidationText(taskList, "li", "validation-task", task));
  taskSection.append(taskList);
  const pose = Array.isArray(model.starting_pose) ? model.starting_pose : [];
  const poseSection = appendValidationSection(node, "Starting Pose");
  if (pose.length) {
    const grid = document.createElement("div");
    grid.className = "validation-pose-grid";
    grid.setAttribute("role", "list");
    pose.forEach((joint) => {
      const chip = document.createElement("div");
      chip.className = "validation-pose-chip";
      chip.setAttribute("role", "listitem");
      appendValidationText(chip, "span", "validation-pose-label", joint.label);
      appendValidationText(chip, "strong", "validation-pose-value", joint.value);
      grid.append(chip);
    });
    poseSection.append(grid);
  } else appendValidationText(poseSection, "p", "hint", "Starting pose unavailable.");
  const cameraSection = appendValidationSection(node, "Camera Evidence");
  const cameraRows = Array.isArray(model.camera_evidence) ? model.camera_evidence : [];
  if (cameraRows.length) {
    const list = document.createElement("div");
    list.className = "validation-camera-list";
    cameraRows.forEach((camera) => {
      const card = document.createElement("article");
      card.className = "validation-camera-row";
      appendValidationText(card, "h5", "validation-camera-name", camera.name || "Camera");
      appendValidationRows(card, [
        { label: "Decoded distinct FPS (post-encoding)", value: camera.decoded_distinct_fps == null ? "Unavailable" : Number(camera.decoded_distinct_fps).toFixed(2) },
        { label: "Exact adjacent duplicates (post-encoding)", value: camera.exact_adjacent_duplicate_percentage == null ? "Unavailable" : `${Number(camera.exact_adjacent_duplicate_percentage).toFixed(2)}%` },
      ]);
      list.append(card);
    });
    cameraSection.append(list);
  } else appendValidationText(cameraSection, "p", "hint", "Per-camera evidence unavailable.");
  const cameraSummary = model.camera_summary || {};
  const summaryRows = [];
  if (cameraSummary.average_decoded_distinct_fps != null) summaryRows.push({ label: "Camera average", value: `${Number(cameraSummary.average_decoded_distinct_fps).toFixed(2)} post-encoding decoded distinct FPS` });
  if (cameraSummary.average_exact_adjacent_duplicate_percentage != null) summaryRows.push({ label: "Average exact adjacent duplicates (post-encoding)", value: `${Number(cameraSummary.average_exact_adjacent_duplicate_percentage).toFixed(2)}%` });
  appendValidationRows(cameraSection, summaryRows);
  if (model.fusion && Array.isArray(model.fusion.sources) && model.fusion.sources.length) {
    const fusionSection = appendValidationSection(node, "Fusion Sources");
    model.fusion.sources.forEach((source) => {
      const row = document.createElement("article");
      row.className = "validation-fusion-source";
      appendValidationText(row, "strong", "", source.name || "Source");
      const count = fusionSourceEpisodeCount(source);
      appendValidationText(row, "span", "validation-fusion-source-count", `${count == null ? "Unknown" : count} contributed episode${count === 1 ? "" : "s"}`);
      fusionSection.append(row);
    });
  }
  if (Array.isArray(model.issues) && model.issues.length) {
    const issues = appendValidationSection(node, "Validation Notes");
    model.issues.forEach((issue) => appendValidationText(issues, "p", "validation-issue", issue));
  }
}
function renderDatasetLibrary(library, dataset, validation, serverStatus, fusionBusy = false, revision = state.revision) {
  const select = byId("dataset-library");
  const path = byId("dataset-path");
  state.datasetLibrary = library;
  if (state.fusion.active) {
    const available = new Set(library.map((item) => item.path));
    const retained = state.fusion.sources.filter((item) => available.has(item.path));
    if (retained.length !== state.fusion.sources.length) {
      state.fusion.sources = retained;
      state.fusion.review = null;
      state.fusion.reviewKey = "";
    }
  }
  renderDatasetOptions();
  // The guard owns the selection while a select submit is unconfirmed, so a
  // stale snapshot cannot revert the user's pick before the owner applies it.
  if (!state.fusion.active) applyServerControl(select, dataset.path || "", revision);
  path.value = dataset.path || "";
  const validationActive = validation.status === "running" || state.validationPending;
  select.disabled = !library.length || validationActive || state.datasetPending;
  byId("dataset-choose-open").disabled = !library.length || validationActive || state.datasetPending;
  const fusionOpen = byId("dataset-fusion-open");
  fusionOpen.disabled = library.length < 2 || validationActive || state.datasetPending || !supportsCommand("dataset.fusion.review");
  byId("dataset-select").disabled = !select.value || validationActive || state.datasetPending;
  byId("dataset-manual-path").disabled = validationActive || state.datasetPending;
  byId("dataset-import-path").disabled = validationActive || state.datasetPending;
  const deep = byId("deep-validation-action");
  const deepActive = validation.status === "running" && validation.mode === "deep";
  // A queued deep-validation start would be owner-loop-rejected with
  // dataset_fusion_active while a fusion owns the volumes; only the start is
  // gated, so a live deep validation can still be cancelled.
  const deepStartBlocked = fusionBusy && !deepActive;
  deep.disabled = state.validationPending || deepStartBlocked || (!deepActive && (!dataset.path || validation.status === "running"));
  deep.textContent = deepActive ? "Cancel Deep Validation" : "Run Deep Validation";
  if (deepStartBlocked) deep.title = friendlyError("dataset_fusion_active");
  else deep.removeAttribute("title");
  if (validationActive) byId("dataset-library-status").textContent = deepActive ? "Deep validation is running." : "Quick validation is running.";
  else if (deepStartBlocked) byId("dataset-library-status").textContent = friendlyError("dataset_fusion_active");
  else if (dataset.path) byId("dataset-library-status").textContent = "Dataset selection is validated automatically.";
  else byId("dataset-library-status").textContent = "Choose a project dataset to validate it.";
  const presentation = validation.summary || {};
  const lines = Array.isArray(presentation.lines) ? presentation.lines : [];
  const details = Array.isArray(presentation.details_lines) ? presentation.details_lines : [];
  const selectedPath = dataset.path || "";
  if (selectedPath !== state.validationDetailsDataset) {
    state.validationDetailsDataset = selectedPath;
    state.validationDetailsOpen = false;
  }
  setText(byId("dataset-summary"), lines.length ? lines.join("\n") : "None selected");
  const moreButton = byId("dataset-more-info");
  const detailsNode = byId("dataset-validation-details");
  if (moreButton && detailsNode) {
    const available = details.length > 0;
    moreButton.hidden = !available;
    moreButton.disabled = !available;
    moreButton.textContent = state.validationDetailsOpen ? "Hide More Info" : "Show More Info";
    detailsNode.hidden = !available || !state.validationDetailsOpen;
    renderValidationDetails(detailsNode, presentation.details_model);
  }
  setText(byId("dataset-validation-status"), presentation.status_text || "Dataset Status: Not selected");
}
function renderTraining(config, training, validation, policyEnvironments, fusionBusy = false) {
  const running = ["running", "starting", "stopping"].includes(training.status);
  if (state.trainingPending && (running || ["failed", "succeeded", "cancelled"].includes(training.status))) {
    state.trainingPending = false;
  } else if (state.trainingPending && Date.now() - state.trainingPendingAt > 20000) {
    // Bounded latch (reviewer F3): the command queue answers 202 on admission
    // and an owner-loop rejection (e.g. dataset_fusion_active behind the B5
    // gate) never moves training.status off "idle", so the original clear
    // condition above could strand the Train button and every training field
    // disabled until a page reload.  Expire the latch the same 20s way the
    // other pending guards do — no new timer, just the render-poll cadence —
    // and surface why.  A legitimate start moves the status off "idle" well
    // before the window closes, so it is never blocked by this.
    state.trainingPending = false;
    byId("training-progress").textContent = fusionBusy
      ? friendlyError("dataset_fusion_active")
      : "Training did not start. Check the Activity Log and try again.";
  }
  if (state.trainingPolicyPending && Date.now() - state.trainingPolicyPendingAt > 20000) {
    state.trainingPolicyPending = null;
    state.trainingPolicyPendingAt = 0;
    byId("training-policy").value = state.trainingPolicyConfirmed || config.policy || "act";
  }
  state.trainingPolicyCatalog = config.policy_catalog || [];
  state.trainingResumeAvailable = Boolean(config.resume_available);
  if (state.trainingResumeAvailable) state.trainingResumeWarning = false;
  state.trainingPolicyEnvironments = policyEnvironments || {};
  if (state.trainingPendingValues?.policy && Date.now() - state.trainingPendingAt > 20000) {
    state.trainingPendingValues = null;
    state.trainingPolicyConfirmed = config.policy || state.trainingPolicyConfirmed;
  }
  if (!state.trainingPolicyPending && !(state.trainingPendingValues && "policy" in state.trainingPendingValues)) state.trainingPolicyConfirmed = config.policy || state.trainingPolicyConfirmed;
  const policyOptions = state.trainingPolicyCatalog.map((spec) => {
    const addon = spec.addon_family ? policyEnvironments[spec.addon_family] : null;
    const installed = !spec.addon_family || addon?.status === "installed";
    return { value: spec.type, text: installed ? spec.label : `${spec.label} (Not installed)` };
  });
  const awaiting = state.trainingPolicyInstallAwaiting;
  if (awaiting) {
    const addon = state.trainingPolicyCatalog.find((spec) => spec.type === awaiting)?.addon_family;
    if (addon && policyEnvironments[addon]?.status === "installed" && !state.trainingPending && !state.trainingDirty) {
      byId("training-policy").value = awaiting;
      state.trainingPolicyInstallAwaiting = null;
      state.trainingPolicyConfirmed = awaiting;
      state.trainingDirty = true;
      byId("training-policy").dispatchEvent(new Event("change"));
    }
  }
  // The preset dropdown shows the current policy reference first, followed by
  // general presets.  Reference presets belonging to another policy are
  // deliberately filtered out: otherwise switching ACT <-> Diffusion leaves
  // the old reference visible until a later refresh (and can make it look like
  // it is still the active policy's default).
  const currentPolicyType = (state.trainingPendingValues && "policy" in state.trainingPendingValues)
    ? state.trainingPendingValues.policy
    : (byId("training-policy").value || config.policy || "act");
  const currentSpec = state.trainingPolicyCatalog.find((spec) => spec.type === currentPolicyType);
  const referencePresets = new Set(state.trainingPolicyCatalog.map((spec) => spec.reference_preset).filter(Boolean));
  const generalPresetOptions = (config.preset_options || []).map((item) =>
    typeof item === "object" ? { value: String(item.value), text: String(item.text) } : { value: String(item), text: String(item) }
  ).filter((item) => !referencePresets.has(item.value));
  const presetOptions = [];
  const presetValues = new Set(presetOptions.map((item) => item.value));
  const appendPreset = (value) => {
    if (value && !presetValues.has(value)) {
      presetValues.add(value);
      presetOptions.push({ value, text: value });
    }
  };
  // Insert the active policy reference before every general option.
  if (currentSpec?.reference_preset) appendPreset(currentSpec.reference_preset);
  for (const item of generalPresetOptions) appendPreset(item.value);
  appendPreset("Custom");
  // Preserve a legacy stored general value for validation/loading. A legacy
  // reference from another policy stays hidden rather than becoming a second
  // visible reference option.
  if (config.preset && (!referencePresets.has(config.preset) || (currentSpec && config.preset === currentSpec.reference_preset))) appendPreset(config.preset);
  const fields = [["training-policy", policyOptions], ["training-batch", config.batch_size_options], ["training-preset", presetOptions]];
  for (const [id, values] of fields) setOptions(byId(id), values);
  if (!state.trainingDirty && !state.trainingPending) {
    const pending = state.trainingPendingValues;
    const valueFor = (key, fallback) => pending && Object.prototype.hasOwnProperty.call(pending, key)
      ? pending[key] : fallback;
    byId("training-policy").value = valueFor("policy", config.policy || "");
    byId("training-batch").value = String(valueFor("batch_size", config.batch_size || ""));
    // A legacy reference belonging to another policy is intentionally hidden.
    // Keep rendering side-effect free while selecting the active reference as
    // the display fallback instead of leaving the native select blank.
    const renderedPreset = config.preset && presetValues.has(config.preset)
      ? config.preset
      : (currentSpec?.reference_preset || "");
    const pendingPreset = valueFor("preset", null);
    byId("training-preset").value = pendingPreset && presetValues.has(pendingPreset)
      ? pendingPreset : renderedPreset;
    setTrainingInputValue("training-custom-steps", valueFor("custom_steps", config.custom_steps || 1000));
    setTrainingInputValue("training-checkpoint-interval", valueFor("checkpoint_interval", config.checkpoint_interval || 5000));
    byId("training-resume").checked = config.resume_available
      ? Boolean(valueFor("resume", config.resume))
      : false;
    setTrainingInputValue("training-output-name", valueFor("output_name", config.output_name || ""));
    if (pending) {
      const authoritative = {
        policy: config.policy,
        batch_size: String(config.batch_size || ""),
        preset: config.preset,
        checkpoint_interval: Number(config.checkpoint_interval || 5000),
        resume: Boolean(config.resume),
        output_name: config.output_name || "",
        custom_steps: Number(config.custom_steps || 0),
      };
      if (Object.keys(pending).every((key) => String(pending[key]) === String(authoritative[key]))) {
        state.trainingPendingValues = null;
      }
    }
  }
  const selectedSpec = state.trainingPolicyCatalog.find((spec) => spec.type === byId("training-policy").value);
  const custom = byId("training-preset").value === "Custom";
  byId("training-custom-steps-row").hidden = !custom;
  byId("training-policy-details").textContent = selectedSpec
    ? `${selectedSpec.warning} Reference: ${Number(selectedSpec.reference_steps || 0).toLocaleString()} steps, batch ${selectedSpec.default_batch_size}. Dependencies: ${selectedSpec.dependency_group}.`
    : "Policy metadata unavailable.";
  const environment = training.environment || {};
  const environmentBlocked = environment.available === false;
  if (environmentBlocked) byId("training-policy-details").textContent += ` ${environment.message || "This policy cannot run in the current environment."}`;
  for (const id of ["training-policy", "training-batch", "training-preset", "training-checkpoint-interval", "training-output-name", "training-custom-steps"]) byId(id).disabled = running || state.trainingPending;
  byId("training-resume").disabled = running || state.trainingPending;
  const resumeWarning = byId("training-resume-warning");
  const resumeUnavailable = !config.resume_available;
  // Keep an interaction warning visible while the user still has no
  // checkpoint; renderSnapshot must not erase it on the next poll.
  resumeWarning.hidden = !(state.trainingResumeWarning && resumeUnavailable);
  const action = byId("training-action");
  action.dataset.action = running ? "stop" : "start";
  action.textContent = training.status === "stopping" ? "Stopping Training..." : (running ? "Stop Training" : "Train Policy");
  // The B5 owner-loop gate rejects a queued training.start with
  // dataset_fusion_active while the status stays "idle"; reflect that from
  // the polled fusion snapshot so the button never promises a silent no-op.
  const trainStartBlockedByFusion = fusionBusy && !running;
  action.disabled = state.trainingPending || (!running && (trainStartBlockedByFusion || validation.status !== "succeeded" || state.trainingDirty || environmentBlocked));
  if (trainStartBlockedByFusion) action.title = friendlyError("dataset_fusion_active");
  else action.removeAttribute("title");
  byId("training-output-open").disabled = running || !config.output_available;
  byId("training-progress").textContent = environmentBlocked
    ? (environment.message || "Training is disabled until the selected policy environment is available.")
    : (running || (training.progress && Number(training.progress.total) > 0) ? progressText(training.progress) : "");
}
function setTrainingInputValue(id, value) {
  if (state.trainingEditingField !== id) byId(id).value = String(value);
}
function renderDatasetOptions() {
  const select = byId("dataset-library");
  const previous = select.multiple
    ? Array.from(select.selectedOptions).map((option) => option.value)
    : [select.value];
  const keyword = byId("dataset-filter").value.trim().toLocaleLowerCase();
  const sort = byId("dataset-sort").value || "recent";
  const visible = state.datasetLibrary.filter((item) =>
    !keyword || `${item.name || ""} ${item.category || ""}`.toLocaleLowerCase().includes(keyword)
  );
  visible.sort((left, right) => {
    if (sort === "episodes-desc") return Number(right.episodes || 0) - Number(left.episodes || 0) || String(left.name).localeCompare(String(right.name));
    if (sort === "episodes-asc") return Number(left.episodes || 0) - Number(right.episodes || 0) || String(left.name).localeCompare(String(right.name));
    if (sort === "name") return String(left.name).localeCompare(String(right.name));
    return Number(right.modified_at || 0) - Number(left.modified_at || 0) || String(left.name).localeCompare(String(right.name));
  });
  const key = `${keyword}\u0002${sort}\u0002${visible.map((item) => `${item.path}\u0000${item.category}\u0000${item.name}\u0000${item.episodes}`).join("\u0001")}`;
  if (select.dataset.libraryKey === key) return;
  select.replaceChildren(); select.dataset.libraryKey = key;
  const placeholder = document.createElement("option"); placeholder.value = ""; placeholder.textContent = visible.length ? "Choose a project dataset" : (state.datasetLibrary.length ? "No matching datasets" : "No project datasets found"); select.append(placeholder);
  for (const item of visible) {
    const option = document.createElement("option"); option.value = item.path;
    option.textContent = `${item.category}: ${item.name} — ${Number(item.episodes || 0)} episode${Number(item.episodes || 0) === 1 ? "" : "s"}`;
    select.append(option);
  }
  for (const option of select.options) {
    if (previous.includes(option.value)) option.selected = true;
  }
  byId("dataset-select").disabled = !select.value || state.datasetPending || state.validationPending;
}
function renderPolicy(runs, config, checkpoint, policy, server, dataset, revision = state.revision) {
  const select = byId("trained-run");
  const choices = runs.choices || [];
  const active = ["starting", "running", "stopping"].includes(policy.status);
  setOptions(select, choices.map((item) => item.label));
  if (!state.checkpointPending && choices.some((item) => item.label === runs.selected)) select.value = runs.selected;
  select.disabled = !choices.length || state.checkpointPending || active;
  byId("checkpoint-search-open").disabled = state.checkpointPending || active;
  byId("checkpoint-presentation").textContent = runs.checkpoint_details || "Checkpoint Status: Not selected";
  const taskRow = byId("policy-task-row");
  taskRow.hidden = !config.requires_task;
  const task = byId("policy-task-instruction");
  const smoothing = byId("policy-action-smoothing");
  setOptions(smoothing, config.action_smoothing_options || []);
  const smoothingSupported = Boolean((config.action_smoothing_options || []).length);
  byId("policy-advanced").hidden = !smoothingSupported;
  // Guard-owned values: typing in the task field and admitted-but-unapplied
  // saves survive the poll; only clean controls take the snapshot.
  applyServerControl(task, config.task_instruction || "", revision);
  applyServerControl(smoothing, config.action_smoothing || "off", revision);
  task.disabled = active || state.policyConfigPending;
  smoothing.disabled = active || state.policyConfigPending || !smoothingSupported;
  const action = byId("policy-action");
  action.dataset.action = active ? "stop" : "start";
  action.textContent = policy.status === "starting" ? "Stop Policy Startup" : (policy.status === "stopping" ? "Stopping Policy..." : (active ? "Stop Autonomous Policy" : "Start Autonomous Policy"));
  action.disabled = state.policyPending || state.policyConfigPending || state.policyConfigDirty || (active ? policy.status === "stopping" : !server.ready || checkpoint.status !== "valid" || dataset.status !== "succeeded" || (config.requires_task && !task.value.trim()));
  byId("policy-pose").disabled = state.policyPending || active || !server.ready || dataset.status !== "succeeded";
  byId("policy-browser-status").textContent = policy.phase
    ? `Policy: ${text(policy.phase)}`
    : (runs.start_pose_status || "Select a valid dataset and checkpoint to run a policy.");
}
function renderHealth(health, serverStatus) {
  const list = byId("health-list");
  list.replaceChildren();
  const entries = Object.entries(health);
  for (const [label, value] of entries.length ? entries : [["Status", "Not checked"]]) {
    const row = document.createElement("div"); const term = document.createElement("dt"); const detail = document.createElement("dd");
    term.textContent = label; detail.textContent = text(value); row.append(term, detail); list.append(row);
  }
  const stopped = serverIsStopped(serverStatus);
  byId("health-repair").disabled = !stopped;
  byId("health-certificates").disabled = !stopped;
}
function renderCalibration(calibration, serverStatus) {
  const stopped = serverIsStopped(serverStatus);
  byId("calibration-import").disabled = !stopped || state.calibrationPending;
  byId("calibration-delete").disabled = !stopped || state.calibrationPending;
  byId("calibration-export").disabled = state.calibrationPending;
  if (!state.calibrationPending) byId("calibration-status").textContent = calibration.message || "Calibration maintenance is ready.";
}
function renderCameras(cameras) { const body = byId("camera-list"); body.replaceChildren(); byId("cameras-status").hidden = cameras.length > 0; for (const camera of cameras) { const row = document.createElement("tr"); const profile = camera.active || camera.desired || {}; [camera.role || camera.name, camera.process_status || camera.status, camera.health_status, `${text(profile.width)} × ${text(profile.height)} @ ${text(profile.fps)}`, camera.capture_fps].forEach((value) => { const cell = document.createElement("td"); cell.textContent = text(value); row.append(cell); }); body.append(row); } }
function renderInterlocks(interlocks) { const list = byId("interlock-list"); list.replaceChildren(); byId("interlocks-status").hidden = interlocks.length > 0; for (const item of interlocks) { const row = document.createElement("li"); row.textContent = `${text(item.severity)}: ${text(item.reason)} (${text(item.code)})`; list.append(row); } }
function isLiveTelemetry(line) { return /^(?:(?:⏱\s*)?Loop\s+\d+\s*\|.*\b(?:loop\s+fps:|actual:|robot:)\s*|⏳\s*Training\b)/i.test(line); }
function isTrainingTerminal(line) { return /^(?:✅|❌|⏹️?)\s*Training\b/i.test(line); }
function visibleLogText(lines) { return lines.slice(-MAX_VISIBLE_LOGS).join("\n"); }
function logSelectionOffsets(node) {
  const selection = window.getSelection();
  if (!selection || selection.rangeCount !== 1 || !node.contains(selection.anchorNode) || !node.contains(selection.focusNode)) return null;
  const range = selection.getRangeAt(0);
  const beforeStart = document.createRange(); beforeStart.selectNodeContents(node); beforeStart.setEnd(range.startContainer, range.startOffset);
  const beforeEnd = document.createRange(); beforeEnd.selectNodeContents(node); beforeEnd.setEnd(range.endContainer, range.endOffset);
  return [beforeStart.toString().length, beforeEnd.toString().length];
}
function replaceLogText(node, nextText) {
  const currentText = node.textContent || "";
  if (currentText === nextText) return false;
  const wasAtBottom = node.scrollHeight - node.scrollTop - node.clientHeight <= 2;
  const scrollTop = node.scrollTop;
  const textNode = node.childNodes.length === 1 && node.firstChild.nodeType === Node.TEXT_NODE ? node.firstChild : null;
  // Appending to the existing text node preserves a user selection in the
  // log. Replacing is reserved for bounded-history trimming and telemetry.
  if (textNode && nextText.startsWith(currentText)) textNode.appendData(nextText.slice(currentText.length));
  else {
    const selection = logSelectionOffsets(node);
    const replacement = document.createTextNode(nextText);
    node.replaceChildren(replacement);
    if (selection) {
      const [start, end] = selection.map((offset) => Math.min(offset, nextText.length));
      const activeSelection = window.getSelection();
      if (typeof activeSelection.setBaseAndExtent === "function") activeSelection.setBaseAndExtent(replacement, start, replacement, end);
    }
  }
  node.scrollTop = wasAtBottom ? node.scrollHeight : scrollTop;
  return true;
}
function setTextIfChanged(node, value) { if (node.textContent !== value) node.textContent = value; }
function renderLogs(payload, channel = "control") {
  const ai = channel === "ai"; const linesKey = ai ? "aiLogs" : "logs"; const cursorKey = ai ? "aiCursor" : "cursor"; const telemetryKey = ai ? "aiLogTelemetry" : "logTelemetry";
  if (payload.resync_required || payload.truncated) { state[linesKey] = []; state[telemetryKey] = ""; state[cursorKey] = 0; }
  for (const entry of payload.entries || []) {
    const line = text(entry.line);
    if (isLiveTelemetry(line)) state[telemetryKey] = line;
    else {
      state[linesKey].push(line);
      if (ai && isTrainingTerminal(line)) state[telemetryKey] = "";
    }
    state[cursorKey] = Math.max(state[cursorKey], Number(entry.cursor) || 0);
  }
  state[linesKey] = state[linesKey].slice(-MAX_VISIBLE_LOGS);
  replaceLogText(byId(ai ? "ai-log-output" : "log-output"), visibleLogText(state[linesKey]));
  if (!ai) {
    setTextIfChanged(byId("live-telemetry"), state.logTelemetry || "Live telemetry: waiting for server");
    setTextIfChanged(byId("logs-status"), payload.resync_required ? "Log history was truncated; resynchronized." : `${state.logs.length} visible lines`);
  } else {
    const live = byId("ai-live-telemetry");
    setTextIfChanged(live, state.aiLogTelemetry);
    live.hidden = !state.aiLogTelemetry;
  }
}

function renderServerAction(server) {
  const button = byId("server-action");
  const serverStatus = server.status || "unknown";
  const running = serverStatus === "running";
  const cameraAssignmentWaitingForRoles = cameraAssignmentWaiting();
  // A Start includes role probing/scanning and native camera warmup before a
  // backend PID exists.  It must remain cancellable throughout that period.
  const starting = serverStatus === "starting" || state.pendingAction === "start" || cameraAssignmentWaitingForRoles;
  // A start is only pending while the launcher reports a transitional or live
  // server.  In particular, do not strand the primary button in "Starting"
  // after a robot/camera connection failure returns the launcher to idle.
  const hasNewStartError = state.revision > state.pendingStartRevision
    && server.last_error_code
    && server.last_error_code !== state.pendingStartErrorCode;
  if (state.pendingAction === "start" && cameraAssignmentWaitingForRoles) {
    state.pendingAction = null;
    byId("server-action-status").textContent = "Camera setup is waiting for your role selections.";
  } else if (state.pendingAction === "start" && (serverStatus === "failed" || hasNewStartError)) {
    state.pendingAction = null;
    byId("server-action-status").textContent = "Server failed to start. Check the Activity Log and try again.";
  } else if (state.pendingAction === "start" && serverStatus === "running") {
    state.pendingAction = null;
  } else if (state.pendingAction === "stop" && serverStatus === "idle") {
    state.pendingAction = null;
  }
  const stopping = state.pendingAction === "stop" || serverStatus === "stopping";
  const stoppingOrLive = running || starting || stopping;
  const available = stoppingOrLive || (["idle", "failed", "succeeded", "cancelled"].includes(serverStatus) && !state.serverStartBlocked);
  button.disabled = !available || stopping || state.recordingPending;
  button.dataset.action = stoppingOrLive ? "stop" : "start";
  button.textContent = stopping ? "Stopping Server…" : (stoppingOrLive ? "Stop Server" : (available ? "Start Server" : "Server Unavailable"));
}
function renderStartupProgress(startup, server) {
  const node = byId("server-action-status");
  if (state.pendingAction === "stop") return;
  if (server.status === "starting") {
    node.textContent = `${startup.message || "Preparing the robot server"}… You can stop safely at any time.`;
    node.dataset.status = "working";
    return;
  }
  if (startup.status === "cancelled") {
    node.textContent = "Server start cancelled. Hardware startup has stopped.";
    node.dataset.status = "cancelled";
    return;
  }
  if (startup.status === "failed" && ["idle", "failed"].includes(server.status)) {
    const stage = startup.message ? ` during “${startup.message}”` : "";
    node.textContent = `Server could not start${stage}. Fix the reported connection, then press Start Server to retry.`;
    node.dataset.status = "failed";
    return;
  }
  if (server.ready) {
    node.textContent = "Robot server, WebXR, and camera services are ready.";
    node.dataset.status = "ready";
  }
}
function renderResetAction(server, robot, policy = {}) {
  const button = byId("server-reset-pose");
  // Admission is not success: completion arrives through the polled
  // policy.reset_status (the robot section carries no active_operation, so
  // the reset slot is derived here). Reflect each transition once; idle
  // leaves the app.js-owned admission/rejection text untouched.
  const resetStatus = policy.reset_status || "idle";
  const resetting = robot.active_operation === "reset" || resetStatus === "preparing";
  button.disabled = !server.ready || Boolean(robot.active_operation) || resetting || state.policyPending;
  button.textContent = resetting ? "Returning to Start Pose…" : "Return to Start Pose";
  if (resetStatus !== state.lastResetStatus) {
    state.lastResetStatus = resetStatus;
    const node = byId("server-reset-status");
    if (node) {
      if (resetting) {
        node.textContent = "Reset in progress…";
        node.dataset.status = "working";
      } else if (resetStatus === "verified") {
        node.textContent = "Reset complete. The robot is at the server-start pose.";
        node.dataset.status = "ready";
      } else if (resetStatus === "failed") {
        node.textContent = `Reset failed. ${friendlyError("reset_not_verified")}`;
        node.dataset.status = "failed";
      }
    }
  }
}

export {
  renderSnapshot, renderLogs, renderServerAction, renderLauncherToggles,
  serverIsStopped, renderCameraProfile, cameraRoleAssignments,
  cameraRoleAssignmentsValid, cameraAssignmentWaiting, renderCameraRoles,
  renderCalibration, renderDatasetOptions, renderTeleop, syncClampCustomVisibility,
  renderTeleopPerformance, renderDiagnosticCapture, renderTestingTabVisibility,
  renderTeleopTrace, traceFileName,
  activateTab, DASHBOARD_TABS
};
