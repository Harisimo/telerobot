import {
  POLL_MS, MAX_BACKOFF_MS, state, byId, text, setConnectionStatus,
  responseError, supportsCommand, supportsRead, supportsFeature, status, friendlyError
} from "./dashboard_core.js";
import {
  renderSnapshot, renderLogs, renderServerAction, renderLauncherToggles,
  serverIsStopped, renderCameraProfile, cameraRoleAssignments,
  cameraRoleAssignmentsValid, cameraAssignmentWaiting, renderCameraRoles,
  renderCalibration, renderDatasetOptions
} from "./dashboard_view.js";
import { guard, readControlValue } from "./edit_guard.js";

// Runtime identity for manual dashboard verification.  This is intentionally
// console-only so it cannot affect the controls or any robot-facing path.
export const DASHBOARD_BUILD_ID = "desktop-edit-guard-asset-v1";
window.__TELEROBOT_DASHBOARD_BUILD__ = DASHBOARD_BUILD_ID;
console.info(`[TeLeRobot dashboard] build ${DASHBOARD_BUILD_ID}`);

const FUSION_OPERATION_ADOPTION_MS = 8000;

// Keep this tiny presentation helper local to the event wiring.  The view
// module also synchronizes visibility during snapshot renders, but app.js
// must not make its startup depend on a newly-added named export from that
// module: a mixed/stale asset graph would otherwise fail the entire module
// before the first snapshot can populate any select controls.
// B7 controller mapping: the Custom bindings editor is shown whenever the
// mapping draft is open, without waiting for the snapshot round-trip. The
// editor is Custom-only (scheme selection lives on the main-page Control
// Scheme select), so no scheme check is needed here.
function syncControlMappingVisibility() {
  const editor = byId("teleop-control-bindings");
  // The mapping editor lives on the dedicated sub-page. Outside the draft it
  // stays hidden with the sub-page; inside the draft it is always shown.
  if (editor) editor.hidden = !state.mappingDraftActive;
}
// Shared movement-clamp select: the canonical mode order is the
// server-provided snapshot option list (options.joint_movement_clamp /
// options.end_effector_movement_clamp, sourced from launcher_options.py and
// config.py via supervisor_snapshot.py and cached on state.teleopOptions).
// No dashboard-side enum is kept. One change writes the same mode token to
// BOTH backend fields through the existing teleop save.
function clampSelectValue(select) {
  if (!select || select.value === null || select.value === undefined) return "";
  return String(select.value);
}
function clampOptionsFor(select) {
  for (const optionKey of ["joint_movement_clamp", "end_effector_movement_clamp"]) {
    const fromState = (state.teleopOptions || {})[optionKey];
    if (Array.isArray(fromState) && fromState.length) {
      return fromState.map((item) => typeof item === "object" ? String(item.value) : String(item));
    }
  }
  // Fallback: the select's own options (excluding the transient Mixed
  // display option, which is never a canonical mode).
  if (select && select.options && select.options.length) {
    const own = Array.from(select.options).map((option) => String(option.value)).filter((token) => token !== "" && token !== "Mixed");
    if (own.length) return own;
  }
  return [];
}
function clampFieldModes(select) {
  // K1: resolve the pair of real tokens for the payload. The select VALUE
  // may be Mixed (display-only for a legacy split pair); the payload must
  // never be Mixed. Order: a valid selected token wins for BOTH fields ->
  // tracked per-field pair -> last known good snapshot pair -> Medium/Medium.
  // Never throws; never returns Mixed.
  const order = clampOptionsFor(select);
  const valid = (token) => typeof token === "string" && token !== "" && token !== "Mixed" && (order.length ? order.indexOf(token) !== -1 : true);
  const current = clampSelectValue(select);
  if (valid(current)) return { joint: current, ee: current };
  const dataset = (select && select.dataset) || {};
  let joint = typeof dataset.jointMode === "string" ? dataset.jointMode : "";
  let ee = typeof dataset.eeMode === "string" ? dataset.eeMode : "";
  const snapshot = (state.lastClampModes && typeof state.lastClampModes === "object") ? state.lastClampModes : {};
  const lastSettings = (state.lastTeleopSettings && typeof state.lastTeleopSettings === "object") ? state.lastTeleopSettings : {};
  const snapshotJoint = valid(snapshot.joint) ? snapshot.joint : (typeof lastSettings.joint_movement_clamp === "string" && valid(String(lastSettings.joint_movement_clamp)) ? String(lastSettings.joint_movement_clamp) : "");
  const snapshotEe = valid(snapshot.ee) ? snapshot.ee : (typeof lastSettings.end_effector_movement_clamp === "string" && valid(String(lastSettings.end_effector_movement_clamp)) ? String(lastSettings.end_effector_movement_clamp) : "");
  if (!valid(joint)) joint = snapshotJoint || "";
  if (!valid(ee)) ee = snapshotEe || "";
  if (!valid(joint)) joint = "Medium";
  if (!valid(ee)) ee = "Medium";
  return { joint, ee };
}
function removeClampMixedOption(select) {
  if (!select || !select.options) return;
  const mixed = Array.from(select.options).find((option) => String(option.value) === "Mixed");
  if (mixed && typeof mixed.remove === "function") mixed.remove();
}
function onClampSelectChange() {
  const select = byId("teleop-movement-clamps");
  if (!select || select.disabled) return;
  const next = clampSelectValue(select);
  const order = clampOptionsFor(select);
  const known = next !== "" && next !== "Mixed" && (order.length ? order.indexOf(next) !== -1 : true);
  // The display-only Mixed token (or an unknown token) never posts: only a
  // concrete canonical pick writes BOTH backend fields.
  if (!known) return;
  if (select.dataset) {
    select.dataset.jointMode = next;
    select.dataset.eeMode = next;
  }
  state.lastClampModes = { joint: next, ee: next };
  removeClampMixedOption(select);
  guard.noteUserEdit(select);
  syncClampCustomVisibility();
  teleopChanged();
}
function syncClampCustomVisibility() {
  const shared = byId("teleop-movement-clamps");
  const jointRow = byId("teleop-joint-custom-row");
  const eeRow = byId("teleop-ee-custom-row");
  const custom = shared && clampSelectValue(shared) === "Custom";
  if (jointRow) jointRow.hidden = !custom;
  if (eeRow) eeRow.hidden = !custom;
}

// Universal input-time edit ownership (RACE A). Dirty flags used to be set on
// `change` only, so typing in a number/text field left the control unowned
// and the 2.5 s poll overwrote it mid-edit. This single delegated listener
// marks the control in the edit guard the moment the user types or picks, so
// periodic renders keep the local value. The per-panel `change` listeners
// below keep their existing save semantics; this only records ownership.
for (const eventName of ["input", "change"]) {
  document.addEventListener(eventName, (event) => {
    const target = event.target;
    if (!event.isTrusted || !target || typeof target.matches !== "function") return;
    if (target.matches("input, select, textarea")) guard.noteUserEdit(target);
  }, false);
}

// Generic submit wrapper for the auto/explicit panel saves. One in-flight
// POST per panel key: admission success keeps the guard group PENDING (never
// clears ownership on 202) and the 150 ms refresh lets the next snapshots
// confirm it; a POST rejection marks the controls DIRTY with the user's DOM
// values retained and never re-renders from the snapshot (RACE D). A second
// save while the POST is in flight only arms `retrigger`, and the in-flight
// attempt then submits the newest DOM values, latest-wins, max 3 attempts
// (RACE C). Confirmation/expiry callbacks run from renderSnapshot.
const panelFlight = new Map();
function armPanelRetrigger(controls) {
  for (const control of controls) {
    if (!control) continue;
    const group = guard.groupFor(control);
    if (group) group.retrigger = true;
  }
}
async function submitPanelSave({ key, elements, readValues, post, onConfirmed, onExpired, onFailure }) {
  const controls = elements
    .map((entry) => (typeof entry === "string" ? byId(entry) : entry))
    .filter(Boolean);
  if (panelFlight.get(key)) {
    armPanelRetrigger(controls);
    return { submitted: false, retriggered: true };
  }
  panelFlight.set(key, true);
  try {
    for (let attempt = 0; attempt < 3; attempt += 1) {
      const values = readValues();
      const group = guard.beginSubmit(controls, values, state.revision);
      if (typeof onConfirmed === "function") group.onConfirmed = onConfirmed;
      if (typeof onExpired === "function") group.onExpired = onExpired;
      try {
        await post(values);
      } catch (error) {
        guard.noteSubmitFailed(controls);
        if (typeof onFailure === "function") onFailure(error);
        return { submitted: false, failed: true };
      }
      window.clearTimeout(state.timer);
      state.timer = window.setTimeout(refresh, 150);
      const current = controls.length ? guard.groupFor(controls[0]) : null;
      const fresh = readValues();
      const changed = current !== null && Object.keys(values).some((field) => String(fresh[field]) !== String(values[field]));
      if (current) {
        if (current.retrigger && changed) {
          current.retrigger = false;
          continue;
        }
        current.retrigger = false;
      }
      return { submitted: true };
    }
    return { submitted: true };
  } finally {
    panelFlight.delete(key);
  }
}

async function getJson(path) { const response = await fetch(path, { cache: "no-store", credentials: "same-origin" }); if (!response.ok) throw new Error(`Request failed (${response.status})`); return response.json(); }
async function postCommand(path, payload, stillApplicable, operationId = "") {
  for (let attempt = 0; attempt < 2; attempt += 1) {
    const issued = new Date(Date.now() + state.serverClockOffsetMs);
    const envelope = {
      // A fusion submission mints its operation id up front and passes it
      // here, so the host's admission response (operation_id = command_id)
      // and the fusion snapshot carry the exact same identity. A stale
      // revision retry reuses the id: the first attempt was never queued.
      command_id: operationId || crypto.randomUUID(),
      expected_revision: state.revision,
      issued_at: issued.toISOString(),
      expires_at: new Date(issued.valueOf() + 20000).toISOString(),
      payload
    };
    const response = await fetch(path, {
      method: "POST",
      credentials: "same-origin",
      cache: "no-store",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(envelope)
    });
    const result = await response.json();
    const reasonCode = result.error?.code || result.reason_code;
    if (!response.ok && reasonCode === "stale_revision" && attempt === 0) {
      const snapshot = await getJson("/api/v1/snapshot");
      renderSnapshot(snapshot);
      if (!stillApplicable(snapshot)) throw new Error("State changed; command was not sent.");
      continue;
    }
    if (!response.ok) throw new Error(responseError(result, response.status));
    return result;
  }
  throw new Error("Command could not be applied.");
}

async function waitForSnapshot(predicate, timeoutMs = 5000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const snapshot = await getJson("/api/v1/snapshot");
    if (predicate(snapshot)) {
      renderSnapshot(snapshot);
      return snapshot;
    }
    await new Promise((resolve) => window.setTimeout(resolve, 100));
  }
  throw new Error("The requested setting was not applied in time.");
}

async function sendServerCommand(payload = {}) {
  const button = byId("server-action");
  const action = button.dataset.action;
  if (!["start", "stop"].includes(action) || button.disabled) return;
  state.pendingAction = action;
  if (action === "start") {
    state.pendingStartErrorCode = state.serverLastErrorCode;
    state.pendingStartRevision = state.revision;
  }
  button.disabled = true;
  button.textContent = action === "start" ? "Starting Server…" : "Stopping Server…";
  byId("server-action-status").textContent = `${action === "start" ? "Starting" : "Stopping"} server...`;
  try {
    await postCommand(`/api/v1/server/${action}`, payload, (snapshot) => {
      const serverStatus = snapshot.server?.status;
      return action === "stop"
        ? ["starting", "running"].includes(serverStatus)
        : ["idle", "failed", "succeeded", "cancelled"].includes(serverStatus) && !state.serverStartBlocked;
    });
    byId("server-action-status").textContent = "Command accepted.";
    window.clearTimeout(state.timer);
    state.timer = window.setTimeout(refresh, 150);
  } catch (error) {
    state.pendingAction = null;
    byId("server-action-status").textContent = `Command rejected: ${error.message}`;
    renderServerAction({ status: state.serverStatus });
  }
}
async function resetServerPose() {
  const button = byId("server-reset-pose");
  if (button.disabled) return;
  if (!window.confirm("Return the robot to the pose captured when this server session connected? The existing bounded reset will stop if motion appears stalled or resisted.")) return;
  button.disabled = true;
  byId("server-reset-status").textContent = "Preparing and verifying the server-start pose reset...";
  try {
    await postCommand("/api/v1/server/reset-pose", { pose_notice_acknowledged: true }, (snapshot) => Boolean(snapshot.server?.ready));
    // Admission only starts the reset; the verified/failed outcome arrives
    // through the polled policy.reset_status rendered by renderResetAction.
    byId("server-reset-status").textContent = "Reset started. Waiting for the robot to reach the start pose…";
    window.clearTimeout(state.timer); state.timer = window.setTimeout(refresh, 150);
  } catch (error) { byId("server-reset-status").textContent = `Reset rejected: ${error.message}`; }
}
const LAUNCHER_TOGGLE_IDS = ["dummy-mode", "no-cameras-mode", "debug-logs"];
async function saveLauncherToggles() {
  if (state.launcherTogglesPending || !serverIsStopped(state.serverStatus)) return;
  state.launcherTogglesPending = true;
  byId("launcher-toggles-status").textContent = "";
  for (const id of LAUNCHER_TOGGLE_IDS) byId(id).disabled = true;
  try {
    await submitPanelSave({
      key: "launcher-toggles",
      elements: LAUNCHER_TOGGLE_IDS,
      readValues: () => ({
        "dummy-mode": readControlValue(byId("dummy-mode")),
        "no-cameras-mode": readControlValue(byId("no-cameras-mode")),
        "debug-logs": readControlValue(byId("debug-logs")),
      }),
      post: (values) => postCommand("/api/v1/launcher/toggles", {
        dummy_mode: values["dummy-mode"],
        no_cameras_mode: values["no-cameras-mode"],
        debug_logs: values["debug-logs"],
      }, (snapshot) => serverIsStopped(snapshot.server?.status)),
      onFailure: (error) => {
        byId("launcher-toggles-status").textContent = `System toggles rejected: ${error.message}`;
      },
    });
  } finally {
    state.launcherTogglesPending = false;
  }
}
function openRecordingStartDialog() {
  const target = state.recordingTarget || {};
  const dialog = byId("recording-start-dialog");
  const message = byId("recording-start-message");
  const nameRow = byId("recording-new-name-row");
  const name = byId("recording-new-dataset-name");
  const existingTask = byId("recording-existing-task");
  const taskRow = byId("recording-new-task-row");
  const task = byId("recording-new-task");
  const resume = byId("recording-start-resume");
  const create = byId("recording-start-new");
  const decision = target.decision;
  existingTask.hidden = !target.task_instruction;
  existingTask.textContent = target.task_instruction
    ? `Stored task instruction (read-only): ${target.task_instruction}`
    : "";
  taskRow.hidden = false;
  task.value = target.task_suggestion || "";
  if (decision === "resume_or_new") {
    message.textContent = `A recording dataset named “${target.dataset_name}” already exists. Resume it or provide a distinct new name.`;
    nameRow.hidden = false; resume.hidden = false; create.hidden = false;
    name.value = target.suggested_new_name || `${target.dataset_name}_new`;
  } else if (decision === "new_required") {
    message.textContent = "The camera profile changed, so this dataset cannot be resumed. Provide a new dataset name.";
    nameRow.hidden = false; resume.hidden = true; create.hidden = false;
    name.value = target.suggested_new_name || `${target.dataset_name}_new`;
  } else if (decision === "new") {
    message.textContent = `No recording dataset named “${target.dataset_name}” exists. Enter its name and task instruction before the first recording.`;
    nameRow.hidden = false; resume.hidden = true; create.hidden = false;
    name.value = target.dataset_name || "";
  } else if (decision === "task_missing") {
    message.textContent = `The existing dataset “${target.dataset_name}” has no usable task metadata and cannot be resumed. Create a new dataset with a task instruction.`;
    nameRow.hidden = false; resume.hidden = true; create.hidden = false;
    name.value = target.suggested_new_name || `${target.dataset_name}_new`;
  } else {
    byId("server-action-status").textContent = "Recording setup is invalid or unavailable. Review the recording settings.";
    return;
  }
  if (typeof dialog.showModal === "function") dialog.showModal();
}
function closeRecordingStartDialog() { const dialog = byId("recording-start-dialog"); if (dialog.open) dialog.close(); }
function startRecordingWith(mode) {
  const target = state.recordingTarget || {};
  if (mode === "resume" && target.decision !== "resume_or_new") return;
  const payload = mode === "resume"
    ? { recording_mode: "resume" }
    : {
      recording_mode: "new",
      new_dataset_name: byId("recording-new-dataset-name").value.trim(),
      task_instruction: byId("recording-new-task").value.trim(),
    };
  if (mode === "new" && !payload.new_dataset_name) { byId("recording-start-message").textContent = "Enter a new dataset name."; return; }
  if (mode === "new" && !payload.task_instruction) { byId("recording-start-message").textContent = "Enter a task instruction for the new dataset."; return; }
  closeRecordingStartDialog(); sendServerCommand(payload);
}
async function continueWithoutRecording() {
  const button = byId("recording-start-no-recording");
  if (button.disabled) return;
  const pushToHub = byId("recording-push-to-hub").checked;
  const hubOwner = byId("recording-hf-owner").value.trim();
  const hubRepository = byId("recording-hf-repository").value.trim();
  const payload = {
    enabled: false,
    dataset_name: byId("recording-dataset-name").value.trim(),
    repository_id: hubOwner && hubRepository ? `${hubOwner}/${hubRepository}` : (hubOwner || hubRepository),
    push_to_hub: pushToHub,
    reset_after_recording: byId("recording-reset-after").checked
  };
  button.disabled = true;
  const recordingControls = RECORDING_IDS.map((id) => byId(id)).filter(Boolean);
  // The submitted values must equal the posted payload (enabled is forced
  // off here), otherwise the snapshot confirm check can never match.
  guard.beginSubmit(recordingControls, { ...readRecordingValues(), "recording-enabled": false }, state.revision);
  try {
    await postCommand("/api/v1/recording/config", payload, (snapshot) => serverIsStopped(snapshot.server?.status));
    // Command admission is asynchronous.  Do not issue the dependent start
    // until the supervisor snapshot confirms that recording is really off.
    await waitForSnapshot((snapshot) => (
      serverIsStopped(snapshot.server?.status)
      && snapshot.settings?.desired?.recording_config?.enabled === false
    ));
  } catch (error) {
    // Surface the rejection without starting, mirroring saveRecordingConfig.
    // The guard keeps the user's values; never re-render from the snapshot.
    guard.noteSubmitFailed(recordingControls);
    button.disabled = false;
    byId("recording-start-message").textContent = `Recording setup rejected: ${error.message}`;
    byId("recording-config-status").textContent = `Recording setup rejected: ${error.message}`;
    return;
  }
  button.disabled = false;
  byId("recording-enabled").checked = false;
  state.recordingDirty = false;
  closeRecordingStartDialog();
  sendServerCommand();
}
function cameraProfileChanged() {
  state.cameraProfileDirty = true;
  renderCameraProfile({
    resolution: byId("camera-resolution").value,
    fps: Number(byId("camera-fps").value),
    resolution_options: Array.from(byId("camera-resolution").options).map((option) => option.value),
    fps_options: Array.from(byId("camera-fps").options).map((option) => Number(option.value))
  }, state.serverStatus);
}
const CAMERA_PROFILE_IDS = ["camera-resolution", "camera-fps"];
async function saveCameraProfile() {
  const button = byId("camera-profile-apply");
  if (button.disabled) return;
  const restarting = state.serverStatus === "running";
  if (restarting && !supportsCommand("camera.profile.restart")) return;
  if (restarting && !window.confirm("Apply this camera profile and restart the server? The headset will disconnect, camera feeds will pause, and a configured recording dataset may require a new name.")) return;
  state.cameraProfilePending = true;
  renderCameraProfile({ resolution: byId("camera-resolution").value, fps: Number(byId("camera-fps").value), resolution_options: CAMERA_OPTIONS("camera-resolution"), fps_options: CAMERA_OPTIONS("camera-fps").map(Number) }, state.serverStatus);
  byId("camera-profile-status").textContent = "Saving camera profile...";
  try {
    const endpoint = restarting ? "/api/v1/cameras/profile/restart" : "/api/v1/cameras/profile";
    await submitPanelSave({
      key: "camera-profile",
      elements: CAMERA_PROFILE_IDS,
      readValues: () => ({
        "camera-resolution": readControlValue(byId("camera-resolution")),
        "camera-fps": readControlValue(byId("camera-fps")),
      }),
      post: (values) => {
        const commandPayload = restarting
          ? { resolution: values["camera-resolution"], fps: values["camera-fps"], confirmed: true }
          : { resolution: values["camera-resolution"], fps: values["camera-fps"] };
        return postCommand(endpoint, commandPayload, (snapshot) => restarting ? snapshot.server?.status === "running" : ["idle", "failed", "succeeded", "cancelled"].includes(snapshot.server?.status));
      },
      onConfirmed: () => {
        state.cameraProfileDirty = false;
        byId("camera-profile-status").textContent = restarting ? "Controlled camera restart requested." : "Camera profile saved for the next server launch.";
      },
      onExpired: () => {
        state.cameraProfileDirty = false;
        byId("camera-profile-status").textContent = "Camera profile not confirmed; showing current server value.";
      },
      onFailure: (error) => {
        byId("camera-profile-status").textContent = `Camera profile rejected: ${error.message}`;
      },
    });
  } finally {
    state.cameraProfilePending = false;
  }
}
const CAMERA_OPTIONS = (id) => Array.from(byId(id).options).map((option) => option.value);
function setCameraRoleStatus(message) {
  byId("camera-roles-status").textContent = message;
  byId("camera-assignment-status").textContent = message;
}
async function scanCameras({ fromDialog = false } = {}) {
  if (state.cameraRolesPending || (!fromDialog && byId("camera-scan").disabled)) return;
  state.cameraRolesPending = true;
  setCameraRoleStatus("Scanning Windows cameras...");
  try {
    await postCommand("/api/v1/cameras/scan", {}, (snapshot) => ["idle", "failed", "succeeded", "cancelled"].includes(snapshot.server?.status));
    state.cameraRolesDirty = false;
    window.clearTimeout(state.timer);
    state.timer = window.setTimeout(refresh, 150);
  } catch (error) {
    setCameraRoleStatus(`Camera scan failed: ${error.message}`);
  } finally {
    state.cameraRolesPending = false;
  }
}
function cameraRoleSelectElements() {
  return Array.from(document.querySelectorAll("select.camera-role-select"));
}
async function saveCameraRoles({ fromDialog = false } = {}) {
  const assignments = cameraRoleAssignments();
  if (state.cameraRolesPending || !assignments.length || (!fromDialog && byId("camera-roles-apply").disabled)) return;
  if (!cameraRoleAssignmentsValid()) {
    setCameraRoleStatus("Enable at least one camera and use each active role only once.");
    return;
  }
  state.cameraRolesPending = true;
  if (fromDialog) state.cameraAssignmentSubmitting = true;
  // Disable the dialog immediately.  Keep its DOM and the user's selected
  // values intact until the supervisor reports that the paused launch moved
  // beyond the role-assignment workflow.
  renderCameraRoles(state.cameraAssignment, state.serverStatus);
  setCameraRoleStatus("Saving camera roles...");
  // Own every role select in the guard: the poll bridges the admission/apply
  // gap, and a rejection keeps the user's selections instead of re-rendering
  // them away. Both the page list and the dialog list are submitted, since
  // they mirror the same shared selection state.
  const roleControls = cameraRoleSelectElements();
  const roleValues = {};
  for (const select of roleControls) roleValues[select.id] = select.value;
  guard.beginSubmit(roleControls, roleValues, state.revision);
  let accepted = false;
  try {
    const launchId = state.cameraAssignment.launch_id;
    const payload = launchId ? { assignments, launch_id: launchId } : { assignments };
    await postCommand("/api/v1/cameras/roles", payload, (snapshot) => ["idle", "failed", "succeeded", "cancelled", "starting", "running"].includes(snapshot.server?.status));
    accepted = true;
    if (fromDialog) {
      state.cameraAssignmentDialogActive = false;
      state.cameraAssignmentClosedLaunchId = launchId;
      state.cameraAssignmentOpenLaunchId = null;
      const dialog = byId("camera-assignment-dialog");
      if (dialog.open) dialog.close();
    }
    state.cameraRolesDirty = false;
    setCameraRoleStatus(fromDialog ? "Camera roles saved. Waiting for the server launch to continue..." : "Camera roles saved for the next launch.");
    window.clearTimeout(state.timer);
    state.timer = window.setTimeout(refresh, 150);
  } catch (error) {
    guard.noteSubmitFailed(roleControls);
    setCameraRoleStatus(`Camera roles rejected: ${error.message}`);
  } finally {
    state.cameraRolesPending = false;
    if (!accepted && fromDialog) state.cameraAssignmentSubmitting = false;
    if (!accepted) renderCameraRoles(state.cameraAssignment, state.serverStatus);
    // Latest-wins while the POST was in flight: the change handler kept the
    // newest selection in state and the guard stashed it, so fire one
    // follow-up save instead of stranding the edit.
    if (accepted && state.cameraRolesDirty) void saveCameraRoles({ fromDialog });
  }
}
async function cancelCameraAssignment() {
  if (state.cameraAssignmentCancelPending) return;
  const dialog = byId("camera-assignment-dialog");
  const launchId = state.cameraAssignment.launch_id;
  if (!cameraAssignmentWaiting() || !launchId) {
    state.cameraAssignmentDialogActive = false;
    if (dialog.open) dialog.close();
    return;
  }
  state.cameraAssignmentCancelPending = true;
  byId("camera-assignment-status").textContent = "Cancelling server launch...";
  try {
    await postCommand("/api/v1/cameras/assignment/cancel", { launch_id: launchId }, (snapshot) => !cameraAssignmentWaiting(snapshot.settings?.desired?.camera_assignment || {}));
    state.cameraAssignmentDialogActive = false;
    state.pendingAction = null;
    if (dialog.open) dialog.close();
    byId("server-action-status").textContent = "Server launch cancelled.";
    window.clearTimeout(state.timer);
    state.timer = window.setTimeout(refresh, 150);
  } catch (error) {
    byId("camera-assignment-status").textContent = `Could not cancel server launch: ${error.message}`;
  } finally {
    state.cameraAssignmentCancelPending = false;
  }
}
const TELEOP_MAPPING_IDS = ["teleop-binding-grip", "teleop-binding-trigger", "teleop-binding-face_primary", "teleop-binding-face_secondary", "teleop-binding-thumbstick_y", "teleop-binding-thumbstick_x"];
// Clutch (engage) is an ordinary action on the eligible binding rows, so
// there is no separate selector: the mapping draft is exactly the six
// binding rows below. The scheme itself is never drafted in-DOM: the editor
// is Custom-only and the main-page select stages scheme changes.
const TELEOP_AUTO_IDS = ["teleop-workspace-scale", "teleop-gripper-trigger", "teleop-motion-smoothing", "teleop-gripper-speed", "teleop-wrist-roll-speed", "teleop-natural-wrist-arc", "teleop-movement-clamps", "teleop-control-scheme", "teleop-frequency"];
const TELEOP_IDS = [...TELEOP_AUTO_IDS, ...TELEOP_MAPPING_IDS];
// B7 binding selects, in editor display order.
const CONTROL_BINDING_IDS = TELEOP_MAPPING_IDS.filter((id) => id.startsWith("teleop-binding-"));
const CONTROL_BINDING_INPUTS = CONTROL_BINDING_IDS.map((id) => id.replace("teleop-binding-", ""));
const SAFETY_CUSTOM_IDS = ["teleop-joint-custom-deg", "teleop-end-effector-custom-cm"];
// Keep the legacy declaration stable for older dashboard consumers/tests while
// including the launch-time B2 controls in the same edit-guard transaction.
TELEOP_IDS.push(...SAFETY_CUSTOM_IDS);
TELEOP_AUTO_IDS.push(...SAFETY_CUSTOM_IDS);
function readTeleopValues() {
  // K1: the shared select VALUE may be Mixed (display-only for a legacy split
  // pair). The guard tracks that display under "teleop-movement-clamps" for
  // ownership and snapshot confirmation, but the payload NEVER uses it when
  // it is Mixed: saveTeleop posts the per-field pair below (tracked pair with
  // snapshot/Medium fallbacks, never Mixed).
  const clampSelect = byId("teleop-movement-clamps");
  const clampModes = clampFieldModes(clampSelect);
  const values = {
    "teleop-workspace-scale": readControlValue(byId("teleop-workspace-scale")),
    "teleop-gripper-trigger": readControlValue(byId("teleop-gripper-trigger")),
    "teleop-motion-smoothing": readControlValue(byId("teleop-motion-smoothing")),
    "teleop-gripper-speed": readControlValue(byId("teleop-gripper-speed")),
    "teleop-wrist-roll-speed": readControlValue(byId("teleop-wrist-roll-speed")),
    "teleop-natural-wrist-arc": readControlValue(byId("teleop-natural-wrist-arc")),
    "teleop-movement-clamps": readControlValue(clampSelect),
    "teleop-movement-clamps-joint": clampModes.joint,
    "teleop-movement-clamps-ee": clampModes.ee,
    "teleop-joint-custom-deg": readControlValue(byId("teleop-joint-custom-deg")),
    "teleop-end-effector-custom-cm": readControlValue(byId("teleop-end-effector-custom-cm")),
    "teleop-frequency": readControlValue(byId("teleop-frequency")),
  };
  // Leak prevention: mapping fields ALWAYS come from the applied snapshot
  // truth (state.appliedMapping), never from the hidden draft DOM. Only the
  // explicit Apply action posts draft values (via readTeleopValuesForApply).
  const applied = state.appliedMapping || {};
  values["teleop-control-scheme"] = applied.scheme || "Standard";
  const appliedBindings = applied.bindings || {};
  // Missing/empty/corrupt applied keys must never fall back to the hidden
  // draft DOM (which can hold unapplied edits): default to the canonical
  // Standard preset value for the input, else "none".
  const standardPreset = ((state.teleopOptions || {}).control_scheme_presets || {}).Standard || {};
  for (const id of CONTROL_BINDING_IDS) {
    const input = id.replace("teleop-binding-", "");
    if (appliedBindings[input] !== undefined) {
      values[id] = appliedBindings[input];
    } else if (standardPreset[input] !== undefined) {
      values[id] = standardPreset[input];
    } else {
      values[id] = "none";
    }
  }
  return values;
}
function readTeleopValuesForApply(draftMapping) {
  const values = readTeleopValues();
  values["teleop-control-scheme"] = draftMapping.scheme;
  const staged = (draftMapping && draftMapping.bindings) || {};
  for (const id of CONTROL_BINDING_IDS) {
    const input = id.replace("teleop-binding-", "");
    if (staged[input] !== undefined) values[id] = staged[input];
  }
  return values;
}
function standardPresetBindings() {
  return ((state.teleopOptions || {}).control_scheme_presets || {}).Standard || {};
}
// Payload bindings: exactly the six editor rows. The explicit Apply path
// stages a six-key draft; plain auto-saves replay the applied snapshot truth
// so a hidden draft can never leak into an unrelated field save. Preset
// schemes ride the same six keys: there is no per-scheme special-casing.
function fullTeleopPayloadBindings(values, mappingOverride) {
  const bindings = Object.fromEntries(CONTROL_BINDING_IDS.map((id) => [id.replace("teleop-binding-", ""), values[id]]));
  if (mappingOverride && mappingOverride.bindings) {
    for (const input of CONTROL_BINDING_INPUTS) {
      if (mappingOverride.bindings[input] !== undefined) bindings[input] = mappingOverride.bindings[input];
    }
  }
  return bindings;
}
function teleopChanged() {
  state.teleopDirty = true;
  byId("teleop-status").textContent = "Unsaved teleoperation changes.";
  if (state.teleopPending) {
    // A save is in flight: arm the latest-wins follow-up instead of dropping
    // this edit (RACE C). The delegated listener already stashed the value.
    armPanelRetrigger(TELEOP_AUTO_IDS.map((id) => byId(id)));
    return;
  }
  void saveTeleop();
}
async function saveTeleop() {
  if (!state.teleopDirty || state.teleopPending) return;
  state.teleopPending = true;
  // The mapping selects live on the draft sub-page. The explicit Apply action
  // stages its validated draft in state.pendingMappingDraft, which this save
  // consumes exactly once; plain auto-saves only touch non-mapping controls
  // so a hidden draft can never leak into an unrelated field save.
  const mappingOverride = state.pendingMappingDraft || null;
  state.pendingMappingDraft = null;
  const saveElements = mappingOverride ? [...TELEOP_AUTO_IDS, ...TELEOP_MAPPING_IDS] : [...TELEOP_AUTO_IDS];
  const readForSave = mappingOverride ? () => readTeleopValuesForApply(mappingOverride) : readTeleopValues;
  for (const id of TELEOP_AUTO_IDS) { const node = byId(id); if (node) node.disabled = true; }
  byId("teleop-status").textContent = state.serverStatus === "running" ? "Applying live teleoperation settings..." : "Saving teleoperation settings...";
  try {
    await submitPanelSave({
      key: "teleop",
      elements: saveElements,
      readValues: readForSave,
      post: (values) => postCommand("/api/v1/teleop/settings", {
        workspace_scale: values["teleop-workspace-scale"],
        gripper_trigger_mode: values["teleop-gripper-trigger"],
        motion_smoothing: values["teleop-motion-smoothing"],
        gripper_speed_mode: values["teleop-gripper-speed"],
        wrist_roll_speed_mode: values["teleop-wrist-roll-speed"],
        natural_wrist_arc: values["teleop-natural-wrist-arc"],
        // K1: never post the display-only Mixed label. A unified display
        // carries the same token as both per-field modes, so it is posted
        // directly; a Mixed (or missing) display posts the tracked per-field
        // pair (dataset.jointMode/eeMode with snapshot/Medium fallbacks).
        joint_movement_clamp: values["teleop-movement-clamps"] === "Mixed" || !values["teleop-movement-clamps"] ? (values["teleop-movement-clamps-joint"] && values["teleop-movement-clamps-joint"] !== "Mixed" ? values["teleop-movement-clamps-joint"] : "Medium") : values["teleop-movement-clamps"],
        joint_movement_clamp_custom_deg: Number(values["teleop-joint-custom-deg"]),
        end_effector_movement_clamp: values["teleop-movement-clamps"] === "Mixed" || !values["teleop-movement-clamps"] ? (values["teleop-movement-clamps-ee"] && values["teleop-movement-clamps-ee"] !== "Mixed" ? values["teleop-movement-clamps-ee"] : "Medium") : values["teleop-movement-clamps"],
        // Present millimetres to the user while retaining the cm API/config key.
        end_effector_movement_clamp_custom_cm: Number(values["teleop-end-effector-custom-cm"]) / 10,
        teleop_frequency: values["teleop-frequency"],
        control_scheme: values["teleop-control-scheme"],
        control_bindings: fullTeleopPayloadBindings(values, mappingOverride),
      }, () => true),
      onConfirmed: () => {
        state.teleopDirty = false;
        byId("teleop-status").textContent = state.serverStatus === "running" ? "Teleoperation settings applied live." : "Teleoperation settings saved.";
        if (mappingOverride && state.mappingDraftActive) {
          // Atomic accept: the snapshot confirmed the exact draft payload, so
          // leave the sub-page and let renders follow applied state again.
          // The closed mapping status briefly reads "Mapping applied"
          // (Quest parity); reopening clears the flash and re-seeds verbatim.
          state.mappingDraftActive = false;
          state.mappingAppliedFlash = true;
          if (state.mappingAppliedFlashTimer) window.clearTimeout(state.mappingAppliedFlashTimer);
          state.mappingAppliedFlashTimer = window.setTimeout(() => {
            state.mappingAppliedFlashTimer = null;
            state.mappingAppliedFlash = false;
          }, 3000);
          setMappingNotice("");
          const mappingStatus = byId("teleop-control-mapping-status");
          if (mappingStatus) mappingStatus.textContent = "Mapping applied";
          const main = byId("teleop-controls-main");
          const subpage = byId("teleop-mapping-subpage");
          if (main) main.hidden = false;
          if (subpage) subpage.hidden = true;
        }
      },
      onExpired: () => {
        state.teleopDirty = false;
        byId("teleop-status").textContent = "Teleoperation settings not confirmed; showing current server value.";
        if (mappingOverride && state.mappingDraftActive) {
          const statusNode = byId("teleop-control-mapping-status");
          if (statusNode) statusNode.textContent = "Mapping not confirmed; showing current server value.";
        }
      },
      onFailure: (error) => {
        byId("teleop-status").textContent = `Teleoperation settings rejected: ${error.message}`;
        if (mappingOverride && state.mappingDraftActive) {
          const statusNode = byId("teleop-control-mapping-status");
          if (statusNode) statusNode.textContent = `Mapping rejected: ${error.message}`;
        }
      },
    });
  } finally {
    state.teleopPending = false;
  }
}
// ---- Custom bindings draft sub-page (LOCAL DRAFT, explicit Apply) ----
// Entering the sub-page copies the applied Custom {scheme, bindings} into a
// dashboard-local draft. Row edits mutate only the draft DOM: no POST, no
// snapshot mutation, no backend message until Apply validates locally and
// posts exactly once. Back discards the draft and re-renders from applied
// state. Validation is generic over the snapshot teleop_options metadata
// (compatibility, known actions, analog actions, presets):
// no compatibility table is duplicated here.
function draftBindingsFromDom() {
  const bindings = {};
  for (const input of CONTROL_BINDING_INPUTS) {
    bindings[input] = readControlValue(byId(`teleop-binding-${input}`));
  }
  return bindings;
}
// Human-readable labels for draft validation/warnings (Quest parity):
// never raw action ids in user-facing text. Input labels fall back to the
// input id (mirroring the panel helper); unknown actions fall back to the
// generic "that action" so a raw action id can never leak into a reason.
function mappingInputLabel(input) {
  const labels = (state.teleopOptions || {}).control_binding_input_labels || {};
  if (labels[input] !== undefined) return String(labels[input]);
  return String(input);
}
function mappingActionLabel(action) {
  const labels = (state.teleopOptions || {}).control_action_labels || {};
  if (action === undefined || action === null || action === "") return "that action";
  if (labels[action] !== undefined) return String(labels[action]);
  return "that action";
}
function mappingCannotUseReason(input, action) {
  return `${mappingInputLabel(input)} cannot use ${mappingActionLabel(action)}`;
}
// Blocking reason line for an invalid draft (Quest parity): the first
// reason, plus a (+N more) count when several apply.
function mappingBlockReason(reasons) {
  const list = Array.isArray(reasons) ? reasons : [];
  let value = list[0] || "invalid mapping";
  if (list.length > 1) value += ` (+${list.length - 1} more)`;
  return value;
}
function validateMappingDraftLocal(scheme, bindings) {
  const options = state.teleopOptions || {};
  const reasons = [];
  // Only Custom carries user bindings; the presets are always valid and
  // need no rules metadata.
  if (scheme !== "Custom") return { valid: true, reasons };
  // Fail closed: without the snapshot rules metadata a Custom draft cannot
  // be proven valid (an empty table would otherwise accept anything with a
  // single engage). Standard/Alternative need no metadata and stay valid.
  const compatibility = options.control_binding_compatibility || {};
  const actionList = options.control_binding_actions || [];
  if (Object.keys(compatibility).length === 0 || actionList.length === 0) {
    reasons.push("mapping rules unavailable — reconnect/refresh");
    return { valid: false, reasons };
  }
  const knownActions = new Set((options.control_binding_actions || []).map(String));
  for (const input of CONTROL_BINDING_INPUTS) {
    const action = bindings[input];
    if (action === undefined || action === null || action === "") {
      reasons.push(mappingCannotUseReason(input, action));
      continue;
    }
    if (knownActions.size && !knownActions.has(String(action))) {
      reasons.push(mappingCannotUseReason(input, action));
      continue;
    }
    const allowed = compatibility[input];
    if (Array.isArray(allowed) && !allowed.map(String).includes(String(action))) {
      reasons.push(mappingCannotUseReason(input, action));
    }
  }
  // Exactly-one-engage is the only hard rule (Quest parity): duplicate
  // holders of any other action are legal and only warn (see
  // mappingDraftWarnings); the resolver arbitrates them deterministically.
  const engageCount = CONTROL_BINDING_INPUTS.filter((input) => bindings[input] === "engage").length;
  if (engageCount === 0) {
    reasons.push("Choose one Clutch before applying");
  } else if (engageCount > 1) {
    reasons.push("Clutch is assigned to multiple controls");
  }
  return { valid: reasons.length === 0, reasons };
}
// Amber NON-BLOCKING warnings computed from the draft (Quest parity, Apply
// stays enabled): (a) any non-Clutch, non-None action held by 2+ inputs,
// and (b) a mixed analog+button pairing of the same function. Complementary
// digital pairs alone (Open+Close, Roll Left+Roll Right) never warn.
function mappingDraftWarnings(bindings) {
  const order = CONTROL_BINDING_INPUTS;
  const warnings = [];
  const byAction = {};
  for (const input of order) {
    const action = bindings[input];
    if (!action || action === "none" || action === "engage") continue;
    if (!byAction[action]) byAction[action] = [];
    byAction[action].push(input);
  }
  for (const action of Object.keys(byAction)) {
    if (byAction[action].length >= 2) {
      warnings.push(`Warning: ${mappingActionLabel(action)} is mapped to multiple controls`);
    }
  }
  const holdsAny = (actions) => {
    for (const input of order) {
      if (actions.indexOf(bindings[input]) !== -1) return true;
    }
    return false;
  };
  if (holdsAny(["gripper_analog"]) && holdsAny(["gripper_open", "gripper_close"])) {
    warnings.push("Warning: Gripper has both analog and button controls");
  }
  if (holdsAny(["wrist_roll_analog"]) && holdsAny(["wrist_roll_left", "wrist_roll_right"])) {
    warnings.push("Warning: Wrist Roll has both analog and button controls");
  }
  return warnings;
}
// One concise warning line for the amber notice row (Quest parity): joined
// when short, otherwise the first warning plus a (+N more) count.
function mappingWarningText(warnings) {
  const list = Array.isArray(warnings) ? warnings : [];
  if (!list.length) return "";
  const joined = list.join(" · ");
  if (joined.length <= 80) return joined;
  return `${list[0]} (+${list.length - 1} more)`;
}
// True when the local draft differs from the authoritative applied mapping
// (scheme or any row), i.e. there is something to Apply (Quest parity).
function mappingDraftDirty(scheme, bindings) {
  const applied = state.appliedMapping || {};
  if (scheme !== (applied.scheme || "Standard")) return true;
  const appliedBindings = applied.bindings || {};
  for (const input of CONTROL_BINDING_INPUTS) {
    if (bindings[input] !== appliedBindings[input]) return true;
  }
  return false;
}
function setMappingNotice(message) {
  state.mappingNotice = message || "";
  const node = byId("teleop-mapping-notice");
  if (node) node.textContent = state.mappingNotice;
}
// Row option lists carry the row's FULL snapshot compatibility list:
// engage is an ordinary action on the eligible rows. Rebuilding a row's
// option list BEFORE assigning a value is the root-cause fix for transfers
// wiping mappings: assigning a value that is not present in a real browser
// <select> drops it to "", and a follow-up re-read then falls back to the
// row's first option ("none").
function rowActionsFor(input) {
  const options = state.teleopOptions || {};
  const compatibility = options.control_binding_compatibility || {};
  const compatible = compatibility[input] || options.control_binding_actions || [];
  return compatible.map(String);
}
function setBindingRowOptions(input) {
  const select = byId(`teleop-binding-${input}`);
  if (!select) return;
  const options = state.teleopOptions || {};
  const actionLabels = options.control_action_labels || {};
  const list = rowActionsFor(input);
  const key = list.join("");
  if (select.dataset.optionsKey !== key) {
    select.dataset.optionsKey = key;
    select.replaceChildren();
    for (const action of list) {
      const option = document.createElement("option");
      option.value = action;
      option.textContent = String(actionLabels[action] || action);
      select.append(option);
    }
  }
}
function refreshMappingDraftUI() {
  if (!state.mappingDraftActive) return;
  // Custom-only editor: the draft scheme is always Custom (scheme selection
  // lives on the main-page Control Scheme select and never enters the draft).
  const scheme = "Custom";
  const bindings = draftBindingsFromDom();
  syncControlMappingVisibility();
  // The engage holder in display order (or null when the draft holds no
  // engage): only the holder row carries the suffix below, and no row is
  // ever locked. Cycling the holder away from engage is allowed; the draft
  // is then invalid and the local validator reports it with Apply disabled.
  const options = state.teleopOptions || {};
  const inputLabels = options.control_binding_input_labels || {};
  const holder = CONTROL_BINDING_INPUTS.find((input) => bindings[input] === "engage") || null;
  const mappingDisabled = state.teleopPending || (state.serverStatus === "running" && !supportsFeature("teleop_live"));
  for (const input of CONTROL_BINDING_INPUTS) {
    const select = byId(`teleop-binding-${input}`);
    if (!select) continue;
    setBindingRowOptions(input);
    // Re-assert the draft value after the list rebuild (strict-select
    // semantics): the draft value survives the rebuild untouched.
    if (select.value !== bindings[input]) {
      try { select.value = bindings[input]; } catch (error) { /* keep DOM */ }
    }
    const labelNode = byId(`teleop-binding-${input}-label`);
    if (labelNode) {
      const base = String(inputLabels[input] || labelNode.textContent || input).replace(/\s+—\s+Clutch$/, "");
      labelNode.textContent = input === holder ? `${base} — Clutch` : base;
    }
    select.disabled = mappingDisabled;
  }
  const draft = draftBindingsFromDom();
  const { valid, reasons } = validateMappingDraftLocal(scheme, draft);
  // Amber non-blocking warnings on the separate notice line (Apply stays
  // enabled while only warnings are present).
  setMappingNotice(mappingWarningText(mappingDraftWarnings(draft)));
  // Status model (Quest parity): quiet ("No unsaved changes") when the
  // draft matches the applied state, "Unsaved changes — Apply to save" for
  // a dirty valid draft, and the blocking reason while the draft is invalid
  // (Apply disabled). No internal ids, no scheme narration.
  const statusNode = byId("teleop-control-mapping-status");
  if (statusNode) {
    if (!valid) {
      statusNode.textContent = mappingBlockReason(reasons);
    } else if (mappingDraftDirty(scheme, draft)) {
      statusNode.textContent = "Unsaved changes — Apply to save";
    } else {
      statusNode.textContent = "No unsaved changes";
    }
  }
  const applyButton = byId("teleop-mapping-apply");
  // Apply is disabled while the open draft is invalid; mapping rows stay
  // live so the draft can be repaired. Warnings never disable Apply.
  if (applyButton) applyButton.disabled = state.teleopPending || !valid;
}
function openMappingSubpage() {
  const applied = state.appliedMapping || { scheme: "Standard", bindings: {} };
  // Custom-only editor: the edit button is enabled only while the applied
  // scheme is Custom. Refuse a non-Custom open outright so the draft can
  // never seed from a preset scheme.
  if ((applied.scheme || "Standard") !== "Custom") return;
  state.mappingDraftActive = true;
  // Reopening clears the applied flash and re-seeds verbatim from the
  // applied map (Quest parity).
  state.mappingAppliedFlash = false;
  if (state.mappingAppliedFlashTimer) {
    window.clearTimeout(state.mappingAppliedFlashTimer);
    state.mappingAppliedFlashTimer = null;
  }
  setMappingNotice("");
  // Seed the panel-local draft VERBATIM from the applied mapping (Quest
  // parity): no sanitization, no auto-repair. A legacy/invalid seed stays
  // as-is and validation reports the problem. Rebuild every row's option
  // list BEFORE assigning (strict-select semantics), so seeding a value
  // the stale lists do not offer cannot drop it.
  for (const input of CONTROL_BINDING_INPUTS) setBindingRowOptions(input);
  for (const input of CONTROL_BINDING_INPUTS) {
    const select = byId(`teleop-binding-${input}`);
    if (!select) continue;
    try { select.value = (applied.bindings || {})[input] || "none"; } catch (error) { /* keep DOM */ }
    guard.noteUserEdit(select);
  }
  const main = byId("teleop-controls-main");
  const subpage = byId("teleop-mapping-subpage");
  if (main) main.hidden = true;
  if (subpage) subpage.hidden = false;
  refreshMappingDraftUI();
}
function discardMappingDraft() {
  state.mappingDraftActive = false;
  setMappingNotice("");
  // Discard: restore every draft select from the applied snapshot truth, then
  // hand visibility back to the snapshot renderer on the next poll.
  const applied = state.appliedMapping || { scheme: "Standard", bindings: {} };
  // Rebuild every row's option list BEFORE restoring values (strict-select
  // semantics): the draft may hold values the current lists do not offer.
  for (const input of CONTROL_BINDING_INPUTS) setBindingRowOptions(input);
  for (const input of CONTROL_BINDING_INPUTS) {
    const select = byId(`teleop-binding-${input}`);
    if (!select) continue;
    try { select.value = (applied.bindings || {})[input] || ""; } catch (error) { /* keep DOM */ }
  }
  const main = byId("teleop-controls-main");
  const subpage = byId("teleop-mapping-subpage");
  if (main) main.hidden = false;
  if (subpage) subpage.hidden = true;
  const statusNode = byId("teleop-control-mapping-status");
  if (statusNode) statusNode.textContent = "";
  window.clearTimeout(state.timer);
  state.timer = window.setTimeout(refresh, 150);
}
// ---- Main-page Control Scheme select (single scheme control) ----
// The canonical scheme order is the server-provided snapshot option list
// (options.control_scheme, sourced from control_bindings.py via
// supervisor_snapshot.py and cached on state.teleopOptions). No
// dashboard-side enum is kept: an empty/missing list disables the select
// instead of inventing tokens. One change stages exactly one update through
// the existing mapping-draft machinery (state.pendingMappingDraft consumed
// once by saveTeleop): a preset scheme carries its backend canonical preset
// bindings, while Custom keeps the stored applied bindings verbatim,
// sanitized per key the same way auto-saves sanitize them. Changing the
// select never opens the editor and never touches the draft DOM.
function controlSchemeOrder() {
  const list = (state.teleopOptions || {}).control_scheme;
  if (!Array.isArray(list) || !list.length) return [];
  return list.map(String);
}
function bindingsForScheme(next) {
  const presets = (state.teleopOptions || {}).control_scheme_presets || {};
  const standard = presets.Standard || {};
  const source = next === "Custom"
    ? ((state.appliedMapping || {}).bindings || {})
    : presets[next];
  // Unknown preset scheme: stage nothing and post nothing (fail closed).
  if (!source || typeof source !== "object") return null;
  const bindings = {};
  for (const input of CONTROL_BINDING_INPUTS) {
    const value = source[input];
    if (typeof value === "string" && value !== "") bindings[input] = value;
    else if (typeof standard[input] === "string" && standard[input] !== "") bindings[input] = standard[input];
    else bindings[input] = "none";
  }
  return bindings;
}
async function onControlSchemeChange() {
  const select = byId("teleop-control-scheme");
  if (!select || select.disabled) return;
  // Changing the select never opens the editor; while the editor is open the
  // main page (and its select) is hidden behind the draft anyway.
  if (state.mappingDraftActive) return;
  // A teleop save is in flight: saveTeleop would early-return and strand the
  // staged draft for a later auto-save, so stage nothing instead of queuing
  // a divergent send behind the in-flight one (Apply-path parity). The
  // render disables the select while pending; this is the backstop.
  if (state.teleopPending) return;
  const next = String(select.value || "");
  const order = controlSchemeOrder();
  // Unknown token: stage nothing and post nothing (fail closed).
  if (!order.length || order.indexOf(next) === -1) return;
  const bindings = bindingsForScheme(next);
  if (!bindings) return;
  guard.noteUserEdit(select);
  state.teleopDirty = true;
  state.pendingMappingDraft = { scheme: next, bindings };
  // Exactly one POST through the existing teleop settings endpoint with the
  // unchanged payload keys (control_scheme + control_bindings); the
  // in-flight/snapshot-confirm path lives in saveTeleop, which consumes the
  // staged draft. Live/stopped semantics unchanged.
  await saveTeleop();
}
function onDraftBindingChange(event) {
  if (!state.mappingDraftActive) return;
  const target = event ? event.target : null;
  if (target) guard.noteUserEdit(target);
  // NON-DESTRUCTIVE editing (Quest parity): the edit sets ONLY the edited
  // row to its new value (already in the DOM select). No other row ever
  // changes: no auto-transfer, no clearing, no notice. The draft may
  // transiently hold zero or multiple Clutches; validation then shows the
  // blocking reason and disables Apply until the draft holds exactly one.
  refreshMappingDraftUI();
}
async function applyMappingDraft() {
  if (!state.mappingDraftActive) return;
  if (state.teleopPending) {
    // A teleop save is in flight: saveTeleop would early-return and strand
    // the staged draft for a later auto-save, so reject loudly with nothing
    // staged instead of queuing a divergent send behind the in-flight one.
    const statusNode = byId("teleop-control-mapping-status");
    if (statusNode) statusNode.textContent = "Save in flight — retry Apply.";
    return;
  }
  // Custom-only editor: the staged draft is always Custom with exactly the
  // six editor rows, so the single POST below always sends six keys with no
  // per-scheme special-casing.
  const scheme = "Custom";
  const bindings = draftBindingsFromDom();
  const { valid, reasons } = validateMappingDraftLocal(scheme, bindings);
  if (!valid) {
    // Invalid draft: send nothing and stay in the editor. The concise
    // blocking reason is already shown by refreshMappingDraftUI; restate it
    // here so the failed Apply cannot leave a stale line behind.
    const statusNode = byId("teleop-control-mapping-status");
    if (statusNode) statusNode.textContent = mappingBlockReason(reasons);
    const applyButton = byId("teleop-mapping-apply");
    if (applyButton) applyButton.disabled = true;
    return;
  }
  state.teleopDirty = true;
  state.pendingMappingDraft = { scheme, bindings: { ...bindings } };
  const statusNode = byId("teleop-control-mapping-status");
  if (statusNode) statusNode.textContent = state.serverStatus === "running" ? "Applying mapping…" : "Saving mapping…";
  // Exactly one POST through the existing teleop settings endpoint; the
  // in-flight/snapshot-confirm path (plus sub-page close on confirm) lives in
  // saveTeleop, which consumes the staged draft. Invalid drafts return above
  // with zero POSTs.
  await saveTeleop();
}
async function requestQuestCapture(enabled) {
  // One shared file-capture action: the single Diagnostic Capture pair on the
  // Debug-only Testing tab posts this command. Authoritative state arrives
  // via the snapshot render (renderTeleopPerformance).
  const statusNodes = [byId("diagnostic-capture-status")].filter(Boolean);
  for (const node of statusNodes) node.textContent = enabled ? "Starting motion capture…" : "Stopping motion capture…";
  try {
    await postCommand("/api/v1/teleop/capture", { enabled }, () => state.serverStatus === "running");
    for (const node of statusNodes) node.textContent = enabled ? "Motion capture requested." : "Motion capture stop requested.";
    window.clearTimeout(state.timer);
    state.timer = window.setTimeout(refresh, 150);
  } catch (error) {
    for (const node of statusNodes) node.textContent = `Motion capture rejected: ${error.message}`;
  }
}
// Server-side teleop trace actions (Debug-only Testing tab). Each button
// posts exactly once to the single trace endpoint; the snapshot render
// (renderTeleopTrace) owns the buttons and status afterwards. The Save action
// dumps the existing server rings to a `_runtime/teleop_trace_<UTC>.json`
// artifact; Download fetches that saved artifact through the allowlisted
// file endpoint. Nothing here touches headset machinery.
async function sendTeleopTrace(action) {
  const statusNode = byId("teleop-trace-status");
  if (state.teleopTracePending || state.serverStatus !== "running") return;
  state.teleopTracePending = true;
  if (statusNode) {
    statusNode.textContent = action === "start"
      ? "Starting trace…"
      : action === "stop" ? "Stopping trace…" : "Saving trace…";
  }
  try {
    await postCommand("/api/v1/teleop/trace", { action }, () => state.serverStatus === "running");
    if (statusNode) {
      statusNode.textContent = action === "start"
        ? "Trace start requested."
        : action === "stop" ? "Trace stop requested." : "Trace save requested.";
    }
    window.clearTimeout(state.timer);
    state.timer = window.setTimeout(refresh, 150);
  } catch (error) {
    if (statusNode) statusNode.textContent = `Trace rejected: ${error.message}`;
  } finally {
    state.teleopTracePending = false;
  }
}
function downloadTeleopTrace() {
  // Download only the newest saved artifact the snapshot advertised; with no
  // file there is nothing to fetch, so do nothing (the button stays
  // disabled in that state).
  const name = state.teleopTraceFile || "";
  if (!name || state.serverStatus !== "running") return;
  const link = document.createElement("a");
  link.href = `/api/v1/teleop/trace/file?name=${encodeURIComponent(name)}`;
  link.download = name;
  document.body.append(link);
  link.click();
  link.remove();
}
const RECORDING_IDS = ["recording-enabled", "recording-dataset-name", "recording-push-to-hub", "recording-reset-after", "recording-hf-owner", "recording-hf-repository"];
function readRecordingValues() {
  return {
    "recording-enabled": readControlValue(byId("recording-enabled")),
    "recording-dataset-name": readControlValue(byId("recording-dataset-name")).trim(),
    "recording-push-to-hub": readControlValue(byId("recording-push-to-hub")),
    "recording-reset-after": readControlValue(byId("recording-reset-after")),
    "recording-hf-owner": readControlValue(byId("recording-hf-owner")).trim(),
    "recording-hf-repository": readControlValue(byId("recording-hf-repository")).trim(),
  };
}
function recordingChanged() {
  const pushToHub = byId("recording-push-to-hub").checked;
  byId("recording-hub-fields").hidden = !pushToHub;
  for (const id of ["recording-hf-owner", "recording-hf-repository"]) {
    byId(id).disabled = !pushToHub || !serverIsStopped(state.serverStatus);
  }
  state.recordingDirty = true;
  byId("server-action").disabled = true;
  if (state.recordingPending) {
    // A save is in flight: arm the latest-wins follow-up instead of dropping
    // this edit (RACE C). The delegated listener already stashed the value.
    armPanelRetrigger(RECORDING_IDS.map((id) => byId(id)));
    return;
  }
  void saveRecordingConfig();
}
async function saveRecordingConfig() {
  if (!state.recordingDirty || state.recordingPending) return;
  const hubOwner = byId("recording-hf-owner").value.trim();
  const hubRepository = byId("recording-hf-repository").value.trim();
  const pushToHub = byId("recording-push-to-hub").checked;
  if (pushToHub && (!hubOwner || !hubRepository)) {
    byId("recording-config-status").textContent = "Enter both the Hugging Face ID and repository name.";
    byId("server-action").disabled = false;
    return;
  }
  if (pushToHub && (!/^[A-Za-z0-9._-]+$/.test(hubOwner) || !/^[A-Za-z0-9._-]+$/.test(hubRepository))) {
    byId("recording-config-status").textContent = "Hugging Face and repository IDs may contain letters, numbers, dots, underscores, and hyphens only.";
    byId("server-action").disabled = false;
    return;
  }
  state.recordingPending = true;
  byId("recording-config-status").textContent = "";
  for (const id of RECORDING_IDS) byId(id).disabled = true;
  try {
    await submitPanelSave({
      key: "recording",
      elements: RECORDING_IDS,
      readValues: readRecordingValues,
      post: (values) => postCommand("/api/v1/recording/config", {
        enabled: values["recording-enabled"],
        dataset_name: values["recording-dataset-name"],
        repository_id: values["recording-hf-owner"] && values["recording-hf-repository"]
          ? `${values["recording-hf-owner"]}/${values["recording-hf-repository"]}`
          : (values["recording-hf-owner"] || values["recording-hf-repository"]),
        push_to_hub: values["recording-push-to-hub"],
        reset_after_recording: values["recording-reset-after"],
      }, (snapshot) => serverIsStopped(snapshot.server?.status)),
      onConfirmed: () => {
        state.recordingDirty = false;
        byId("recording-config-status").textContent = "Recording setup is saved for the next server launch.";
      },
      onExpired: () => {
        state.recordingDirty = false;
        byId("recording-config-status").textContent = "Recording setup not confirmed; showing current server value.";
      },
      onFailure: (error) => {
        byId("recording-config-status").textContent = `Recording setup rejected: ${error.message}`;
      },
    });
  } finally { state.recordingPending = false; }
}
async function selectDataset() {
  const select = byId("dataset-library");
  const path = select.value;
  if (!path || state.datasetPending || state.validationPending || state.validationStatus === "running") return;
  state.datasetPending = true;
  guard.beginSubmit([select], { "dataset-library": path }, state.revision);
  byId("dataset-library-status").textContent = "Selecting dataset and starting quick validation...";
  try {
    await postCommand("/api/v1/datasets/select", { path }, () => true);
    window.clearTimeout(state.timer); state.timer = window.setTimeout(refresh, 150);
  } catch (error) {
    guard.noteSubmitFailed([select]);
    byId("dataset-library-status").textContent = `Dataset selection rejected: ${error.message}`;
  } finally { state.datasetPending = false; }
}
async function importDatasetPath() {
  const path = byId("dataset-manual-path").value.trim();
  if (!path || state.datasetPending) { byId("dataset-dialog-status").textContent = "Enter an existing folder path."; return; }
  state.datasetPending = true;
  byId("dataset-dialog-status").textContent = "Importing dataset...";
  try {
    await postCommand("/api/v1/datasets/import-path", { path }, () => true);
    closeDatasetDialog();
    byId("dataset-library-status").textContent = "Dataset selected; automatic validation is starting.";
    window.clearTimeout(state.timer); state.timer = window.setTimeout(refresh, 150);
  } catch (error) { byId("dataset-dialog-status").textContent = `Dataset command rejected: ${error.message}`; }
  finally { state.datasetPending = false; }
}
function openDatasetDialog() {
  resetFusionUi();
  const dialog = byId("dataset-choose-dialog");
  if (typeof dialog.showModal === "function") dialog.showModal();
}
function closeDatasetDialog() {
  const dialog = byId("dataset-choose-dialog");
  if (dialog.open) dialog.close();
}
function resetFusionUi() {
  state.fusion = { active: false, stage: "idle", sources: [], review: null, reviewKey: "", ownedOperation: "", awaitingOperation: false, operationDeadline: 0, busyNotice: false };
  const wizard = byId("fusion-wizard");
  if (wizard) wizard.hidden = true;
  setFusionNormalControls(false);
  byId("dataset-choose-title").textContent = "Choose Dataset";
  for (const id of ["dataset-filter", "dataset-sort", "dataset-library", "dataset-select", "dataset-manual-path", "dataset-import-path"]) {
    const element = byId(id);
    if (element) element.closest("label, .dataset-filter-row, .dialog-actions, h3, hr")?.removeAttribute("hidden");
  }
  byId("fusion-selection").hidden = true;
  byId("fusion-source-list").replaceChildren();
  byId("fusion-review-stage").hidden = true;
  byId("fusion-start").hidden = true;
  byId("fusion-back").hidden = true;
}
function setFusionNormalControls(hidden) {
  const filter = byId("dataset-filter").closest(".dataset-filter-row");
  if (filter) filter.hidden = hidden;
  const library = byId("dataset-library").closest("label");
  if (library) library.hidden = hidden;
  byId("dataset-select").closest(".dialog-actions").hidden = hidden;
  byId("dataset-manual-path").closest("label").hidden = hidden;
  byId("dataset-manual-path").closest("label").nextElementSibling.hidden = hidden;
  byId("dataset-import-path").closest(".dialog-actions").hidden = hidden;
  const heading = byId("dataset-manual-path").closest("label").previousElementSibling;
  if (heading?.tagName === "H3") {
    heading.hidden = hidden;
    if (heading.previousElementSibling?.tagName === "HR") heading.previousElementSibling.hidden = hidden;
  }
}
function openFusionDialog() {
  if (!supportsCommand("dataset.fusion.review") || state.datasetPending) return;
  resetFusionUi();
  state.fusion.active = true;
  state.fusion.stage = "selection";
  byId("dataset-dialog-status").textContent = "";
  byId("dataset-choose-title").textContent = "Combine datasets for training";
  setFusionNormalControls(true);
  byId("fusion-wizard").hidden = false;
  byId("fusion-name").value = "";
  byId("fusion-mode").value = "all";
  const dialog = byId("dataset-choose-dialog");
  if (typeof dialog.showModal === "function") dialog.showModal();
  renderFusionUi(null);
}
function fusionSourcesKey(sources) { return (sources || []).map((source) => String(source.path || source)).join("\u0001"); }
function fusionControllerBusy() {
  // Another tab/client may own the live operation.  This wizard reflects it
  // (Round 2: only Fuse is gated while the controller is busy; Check stays
  // retryable and the poll surfaces a visible busy line) but never adopts or
  // cancels an operation whose id this client did not submit.
  const snapshot = state.fusionSnapshot;
  return ["reviewing", "running"].includes(snapshot?.status) && snapshot?.operation_id !== state.fusion.ownedOperation;
}
function appendFusionText(parent, tag, className, value) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  node.textContent = value;
  parent.append(node);
  return node;
}
function renderFusionSummary(sources, review) {
  const summary = byId("fusion-summary");
  summary.replaceChildren();
  const cards = document.createElement("div");
  cards.className = "fusion-source-cards";
  sources.forEach((source, index) => {
    const card = document.createElement("article");
    card.className = "fusion-source-card";
    card.setAttribute("aria-label", `Fusion source ${index + 1}`);
    appendFusionText(card, "h3", "fusion-source-name", source.name || source.path || `Source ${index + 1}`);
    appendFusionText(card, "p", "fusion-source-episodes", `${Number(source.episodes || 0)} episode${Number(source.episodes || 0) === 1 ? "" : "s"}`);
    const tasks = Array.isArray(source.tasks) && source.tasks.length ? source.tasks : ["Task unavailable"];
    const taskBlock = document.createElement("div");
    taskBlock.className = "fusion-source-tasks";
    appendFusionText(taskBlock, "h4", "fusion-source-label", "Task");
    tasks.forEach((task) => appendFusionText(taskBlock, "p", "fusion-source-task", task));
    card.append(taskBlock);
    cards.append(card);
  });
  summary.append(cards);
  const facts = document.createElement("dl");
  facts.className = "fusion-summary-facts";
  const fact = (label, value) => {
    appendFusionText(facts, "dt", "", label);
    appendFusionText(facts, "dd", "", value);
  };
  fact("Total source episodes", String(sources.reduce((sum, source) => sum + Number(source.episodes || 0), 0)));
  fact("Distinct tasks", String(review?.tasks?.length || 0));
  summary.append(facts);
}
function renderFusionUi(snapshot) {
  if (!state.fusion.active) return;
  const wizard = byId("fusion-wizard");
  wizard.hidden = false;
  setFusionNormalControls(true);
  const choosing = state.fusion.stage === "selection";
  byId("dataset-filter").closest(".dataset-filter-row").hidden = !choosing;
  byId("dataset-library").closest("label").hidden = true;
  byId("fusion-source-list").hidden = !choosing;
  if (choosing) renderFusionSourceOptions();
  byId("fusion-back").hidden = ["selection", "reviewing", "running"].includes(state.fusion.stage);
  const selection = byId("fusion-selection");
  const reviewStage = byId("fusion-review-stage");
  selection.hidden = !["selection", "reviewing"].includes(state.fusion.stage);
  reviewStage.hidden = !["review", "running"].includes(state.fusion.stage);
  byId("fusion-output-settings").hidden = !["review", "running"].includes(state.fusion.stage);
  const progressWrap = byId("fusion-progress-wrap");
  progressWrap.hidden = state.fusion.stage !== "running";
  const progress = byId("fusion-progress");
  const progressStage = snapshot?.progress?.stage || "queued";
  const progressValues = { queued: 2, inspecting_sources: 15, merging: 55, validating: 85, publishing: 95 };
  progress.value = progressValues[progressStage] || 5;
  byId("fusion-progress-message").textContent = snapshot?.progress?.message || "Preparing fusion…";
  const selected = state.fusion.sources;
  const startButton = byId("fusion-start");
  startButton.hidden = !["review", "running"].includes(state.fusion.stage);
  startButton.textContent = state.fusion.stage === "running"
    ? "Fusing and validating…"
    : "Fuse and Validate";
  byId("fusion-slot-status").textContent = state.fusion.stage === "reviewing"
    ? "Checking dataset compatibility…"
    : `${selected.length} source dataset${selected.length === 1 ? "" : "s"} selected. Choose at least two.`;
  const list = byId("fusion-selected-list");
  list.replaceChildren();
  selected.forEach((source, index) => {
    const item = document.createElement("li");
    const button = document.createElement("button");
    button.type = "button"; button.className = "text-button";
    button.textContent = `${index + 1}. ${source.name || source.path} (${source.episodes || 0} episodes)`;
    button.title = "Remove this source dataset";
    button.disabled = state.fusion.stage === "reviewing";
    button.addEventListener("click", () => {
      state.fusion.sources = state.fusion.sources.filter((item) => item.path !== source.path);
      state.fusion.review = null;
      state.fusion.reviewKey = "";
      renderFusionUi(null);
    });
    item.append(button); list.append(item);
  });
  // Check stays retryable while a foreign operation runs (reviewer F2): the
  // poll restores the stage with a visible busy line instead of a silent
  // dead-end, and recovery is automatic.  Only Fuse keeps the busy gate.
  byId("fusion-review").disabled = selected.length < 2 || state.fusion.stage === "reviewing";
  const review = snapshot?.result?.compatible === true && snapshot?.operation_id === state.fusion.ownedOperation ? snapshot.result : state.fusion.review;
  if (["review"].includes(state.fusion.stage)) {
    const sources = review?.sources || selected;
    renderFusionSummary(sources, review);
    const counts = sources.map((source) => Number(source.episodes || 0));
    const included = byId("fusion-mode").value === "equalized" ? counts.map(() => Math.min(...counts)) : counts;
    byId("fusion-contribution-summary").textContent = `Includes ${included.join(" + ")} = ${included.reduce((sum, count) => sum + count, 0)} episodes. Equalized sampling is reproducible; exact choices are saved with the dataset.`;
    byId("fusion-review-status").textContent = review ? `Compatible: ${review.tasks?.length || 0} canonical task${review?.tasks?.length === 1 ? "" : "s"}. Review the contribution mode and name.` : "Compatibility checks passed.";
    // Fuse only for the exact source set that passed review: the adopted
    // reviewKey must equal the key recomputed from the CURRENT sources.
    byId("fusion-name").disabled = false; byId("fusion-mode").disabled = false;
    startButton.disabled = !review || state.fusion.reviewKey !== fusionSourcesKey(selected) || fusionControllerBusy();
  } else if (state.fusion.stage === "running") {
    byId("fusion-review-status").textContent = snapshot?.progress?.message || "Fusing and validating datasets…";
    byId("fusion-name").disabled = true; byId("fusion-mode").disabled = true; startButton.disabled = true;
  }
}
function renderFusionSourceOptions() {
  const container = byId("fusion-source-list");
  container.replaceChildren();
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
  for (const source of visible) {
    const label = document.createElement("label");
    label.className = "fusion-source-option";
    const checkbox = document.createElement("input");
    checkbox.type = "checkbox";
    checkbox.dataset.path = source.path;
    checkbox.checked = state.fusion.sources.some((item) => item.path === source.path);
    checkbox.addEventListener("change", () => {
      if (checkbox.checked) {
        if (!state.fusion.sources.some((item) => item.path === source.path)) state.fusion.sources.push(source);
      } else {
        state.fusion.sources = state.fusion.sources.filter((item) => item.path !== source.path);
      }
      state.fusion.review = null;
      state.fusion.reviewKey = "";
      renderFusionUi(null);
    });
    label.append(checkbox, document.createTextNode(`${source.category}: ${source.name} — ${Number(source.episodes || 0)} episode${Number(source.episodes || 0) === 1 ? "" : "s"}`));
    container.append(label);
  }
  if (!visible.length) container.textContent = state.datasetLibrary.length ? "No matching datasets." : "No project datasets found.";
}
async function reviewFusion() {
  if (state.fusion.sources.length < 2 || state.fusion.stage === "reviewing") { byId("dataset-dialog-status").textContent = "Choose at least two datasets."; return; }
  byId("dataset-dialog-status").textContent = "";
  const sources = state.fusion.sources.map((item) => item.path);
  // The client mints the operation id: the command queue executes handlers
  // after the admission response, so this is the only way the id the browser
  // adopts can be the id the fusion snapshot later reports.
  const operationId = crypto.randomUUID();
  state.fusion.stage = "reviewing"; state.fusion.review = null; state.fusion.reviewKey = fusionSourcesKey(sources); renderFusionUi(null);
  state.fusion.awaitingOperation = true;
  state.fusion.operationDeadline = Date.now() + FUSION_OPERATION_ADOPTION_MS;
  state.fusion.ownedOperation = operationId;
  state.fusion.busyNotice = false;
  try {
    const response = await postCommand("/api/v1/datasets/fusion/review", { sources, operation_id: operationId }, () => state.fusion.active && fusionSourcesKey(state.fusion.sources) === fusionSourcesKey(sources), operationId);
    // Re-affirm the minted id from the admission response; the two values
    // are equal by construction, and only this id may drive the wizard.
    state.fusion.ownedOperation = String(response?.operation_id || "");
    byId("fusion-review-status").textContent = "Compatibility review is running…";
    window.clearTimeout(state.timer); state.timer = window.setTimeout(refresh, 150);
  } catch (error) { state.fusion.awaitingOperation = false; state.fusion.operationDeadline = 0; state.fusion.ownedOperation = ""; state.fusion.stage = "selection"; byId("dataset-dialog-status").textContent = `Compatibility review rejected: ${error.message}`; renderFusionUi(null); }
}
async function startFusion() {
  const name = byId("fusion-name").value.trim();
  if (!name || state.fusion.stage !== "review") { byId("fusion-review-status").textContent = "Enter a valid dataset name after compatibility review."; return; }
  const safeName = /^[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?$/.test(name) && !name.includes("..");
  if (!safeName) {
    const message = "Use letters, numbers, dots, underscores, or hyphens. Spaces and folder characters are not allowed.";
    byId("fusion-review-status").textContent = message;
    byId("dataset-dialog-status").textContent = message;
    byId("fusion-name").focus();
    return;
  }
  byId("dataset-dialog-status").textContent = "";
  const sources = state.fusion.sources.map((item) => item.path);
  // Correctness at the fuse trigger: never fuse a set that was not reviewed.
  if (!state.fusion.review || state.fusion.reviewKey !== fusionSourcesKey(sources)) {
    byId("fusion-review-status").textContent = "Sources changed since the compatibility review; run Check Compatibility again.";
    return;
  }
  // Fuse stays gated on a foreign operation: unlike Check, a silently
  // rejected fuse would discard the review state the summary screen shows.
  if (fusionControllerBusy()) { byId("fusion-review-status").textContent = "Another dataset fusion operation is still running."; return; }
  const operationId = crypto.randomUUID();
  byId("dataset-dialog-status").textContent = "Fusion started. Large datasets can take a few minutes; TeLeRobot will select and validate the result automatically.";
  state.fusion.stage = "running"; renderFusionUi(null);
  state.fusion.awaitingOperation = true;
  state.fusion.operationDeadline = Date.now() + FUSION_OPERATION_ADOPTION_MS;
  state.fusion.ownedOperation = operationId;
  state.fusion.busyNotice = false;
  try {
    const response = await postCommand("/api/v1/datasets/fusion/start", { sources, name, mode: byId("fusion-mode").value, seed: 0, operation_id: operationId }, () => state.fusion.active && fusionSourcesKey(state.fusion.sources) === fusionSourcesKey(sources), operationId);
    state.fusion.ownedOperation = String(response?.operation_id || "");
    window.clearTimeout(state.timer); state.timer = window.setTimeout(refresh, 150);
  } catch (error) {
    state.fusion.awaitingOperation = false; state.fusion.operationDeadline = 0; state.fusion.ownedOperation = ""; state.fusion.stage = "review";
    renderFusionUi(null);
    const message = `Fusion rejected: ${error.message}`;
    byId("fusion-review-status").textContent = message;
    byId("dataset-dialog-status").textContent = message;
  }
}
async function cancelFusionOrClose() {
  if (!state.fusion.active) { closeDatasetDialog(); return; }
  // Only ever cancel an operation this tab started, and scope the command by
  // the minted id so the controller itself refuses to touch a foreign
  // operation even if two tabs race.
  if (["reviewing", "running"].includes(state.fusion.stage)) {
    const expected = state.fusion.ownedOperation;
    if (!expected) { resetFusionUi(); closeDatasetDialog(); return; }
    try { await postCommand("/api/v1/datasets/fusion/cancel", { operation_id: expected }, () => true); } catch (error) { byId("dataset-dialog-status").textContent = `Cancel rejected: ${error.message}`; return; }
  }
  resetFusionUi(); closeDatasetDialog();
}
window.renderDatasetFusion = (snapshot) => {
  state.fusionSnapshot = snapshot || null;
  if (!state.fusion.active) return;
  if (state.fusion.awaitingOperation) {
    // Queue admission happens before the owner loop publishes the operation
    // snapshot. Keep waiting through old or foreign terminal snapshots for a
    // short bounded window; otherwise a normal queue/poll race falsely tells
    // the user that this tab lost its operation. The deadline still recovers
    // if a genuinely foreign live operation prevented this submission.
    if (!snapshot || snapshot.operation_id !== state.fusion.ownedOperation) {
      if (Date.now() < state.fusion.operationDeadline) return;
    } else {
      state.fusion.awaitingOperation = false;
      state.fusion.operationDeadline = 0;
    }
  }
  if (!snapshot || !state.fusion.ownedOperation || snapshot.operation_id !== state.fusion.ownedOperation) {
    // Controller idle or busy with another client's operation: keep this
    // wizard usable and only reflect the busy state on Fuse.
    state.fusion.awaitingOperation = false;
    state.fusion.operationDeadline = 0;
    if (snapshot) {
      const controllerLive = ["reviewing", "running"].includes(snapshot.status);
      if (["reviewing", "running"].includes(state.fusion.stage)) {
        // The submission was queued and admitted (202) but the owner loop
        // could never commit the minted id: a foreign operation holds the
        // controller, and per B1 the guarded rejection may not clobber it,
        // so nothing carrying our id will ever appear. Restore the wizard
        // stage locally instead of stranding it mid-submission: Check
        // re-enables with the stage, Fuse stays gated by
        // fusionControllerBusy(), and the busy line below recovers once the
        // foreign operation clears.
        state.fusion.stage = state.fusion.review ? "review" : "selection";
        state.fusion.busyNotice = controllerLive;
        byId("dataset-dialog-status").textContent = controllerLive
          ? "Busy — another fusion operation is running."
          : "The fusion controller moved on without this tab's operation; try again.";
      } else if (state.fusion.busyNotice && !controllerLive) {
        // Automatic recovery: the foreign operation reached a terminal state.
        state.fusion.busyNotice = false;
        byId("dataset-dialog-status").textContent = "";
      }
    }
    renderFusionUi(snapshot);
    return;
  }
  if (snapshot.status === "reviewing") { state.fusion.stage = "reviewing"; renderFusionUi(snapshot); return; }
  if (snapshot.status === "succeeded" && snapshot.result?.compatible === true && state.fusion.stage === "reviewing") {
    if (fusionSourcesKey(state.fusion.sources) === state.fusion.reviewKey) {
      state.fusion.review = snapshot.result; state.fusion.stage = "review"; renderFusionUi(snapshot);
    } else {
      // The compatible review describes a different source set than the one
      // still selected: never swallow the adoption silently.  Back to a
      // usable stage with a visible explanation.
      state.fusion.stage = "selection";
      state.fusion.reviewKey = "";
      byId("dataset-dialog-status").textContent = "Review was for a different source set; select the sources again and check compatibility.";
      renderFusionUi(snapshot);
    }
    return;
  }
  if (snapshot.status === "running") { state.fusion.stage = "running"; renderFusionUi(snapshot); return; }
  if (snapshot.status === "succeeded" && snapshot.result?.output_path && state.fusion.stage === "running") {
    byId("dataset-dialog-status").textContent = "Fusion completed; the validated dataset is now selected.";
    resetFusionUi(); closeDatasetDialog();
    return;
  }
  if (["failed", "cancelled"].includes(snapshot?.status) && ["reviewing", "running"].includes(state.fusion.stage)) {
    state.fusion.stage = snapshot.status === "failed" && state.fusion.review ? "review" : "selection";
    // Admission conflicts land in the terminal snapshot as raw reason codes
    // (validation_active, server_must_be_stopped, …): map them through the
    // shared FRIENDLY_ERRORS table. friendlyError returns "" for anything it
    // does not know, so unexpected strings keep their raw display.
    const failureText = friendlyError(snapshot.error) || snapshot.error || `Fusion ${snapshot.status}.`;
    byId("fusion-review-status").textContent = failureText;
    byId("dataset-dialog-status").textContent = failureText;
    renderFusionUi(snapshot);
  }
};
async function toggleDeepValidation() {
  const cancel = state.validationStatus === "running" && state.validationMode === "deep";
  if (byId("deep-validation-action").disabled) return;
  if (!cancel && ["reviewing", "running"].includes(state.fusionSnapshot?.status)) {
    // The queue would accept this POST and the owner loop would reject it
    // (dataset_fusion_active) while validation stays idle: pre-check the
    // polled fusion snapshot so the refusal is honest and visible.
    byId("dataset-library-status").textContent = friendlyError("dataset_fusion_active");
    return;
  }
  state.validationPending = true;
  byId("dataset-library-status").textContent = cancel ? "Cancelling deep validation..." : "Starting deep validation...";
  try {
    await postCommand(cancel ? "/api/v1/validation/deep/cancel" : "/api/v1/validation/deep/start", {}, () => true);
    window.clearTimeout(state.timer); state.timer = window.setTimeout(refresh, 150);
  } catch (error) {
    byId("dataset-library-status").textContent = `Deep validation rejected: ${error.message}`;
  } finally { state.validationPending = false; }
}
function ensureTrainingPresetOption(value) {
  // Insert a preset <option> if it is not already present so that assigning
  // training-preset.value below never fails on a snapshot that has not yet
  // scoped the dropdown to the newly selected policy.
  const select = byId("training-preset");
  if (!value) return;
  if (!select.querySelector(`option[value="${CSS.escape(value)}"]`)) {
    const option = document.createElement("option");
    option.value = value;
    option.textContent = value;
    select.append(option);
  }
}
function trainingChanged(event) {
  if (event?.target?.id === "training-policy") {
    const selected = (state.trainingPolicyCatalog || []).find((spec) => spec.type === event.target.value);
    const currentPolicy = state.trainingPendingValues?.policy || state.trainingPolicyConfirmed || byId("training-policy").value;
    // No-op guard: a re-selection of the pending/confirmed policy is ignored.
    if (selected && selected.type === currentPolicy) return;
    if (selected?.addon_family && state.trainingPolicyEnvironments[selected.addon_family]?.status !== "installed") {
      const previous = currentPolicy || state.trainingLastSnapshot?.policy || "act";
      event.target.value = previous;
      state.trainingPolicyPending = selected.type;
      state.trainingPolicyPendingAt = Date.now();
      const dialog = byId("training-policy-install-dialog");
      byId("training-policy-install-name").textContent = selected.label;
      if (typeof dialog.showModal === "function") dialog.showModal();
      return;
    }
  }
  if (state.trainingPending) {
    // Save in flight: let the latest complete form win. This covers rapid
    // edits to interval, batch, preset, resume, and output as well as policy.
    state.trainingPendingValues = readTrainingValues();
    state.trainingPendingAt = Date.now();
    state.trainingDirty = true;
    return;
  }
  if (event?.target?.id === "training-resume" && event.target.checked && !state.trainingResumeAvailable) {
    event.target.checked = false;
    const warning = byId("training-resume-warning");
    warning.textContent = "No checkpoint is selected.";
    warning.hidden = false;
    state.trainingResumeWarning = true;
    return;
  }
  if (event?.target?.id === "training-resume") {
    state.trainingResumeWarning = false;
    byId("training-resume-warning").hidden = true;
  }
  state.trainingPendingValues = null;
  if (event?.target?.id === "training-policy") {
    const selected = (state.trainingPolicyCatalog || []).find((spec) => spec.type === event.target.value);
    if (selected) {
      byId("training-batch").value = String(selected.default_batch_size);
      ensureTrainingPresetOption(selected.reference_preset);
      byId("training-preset").value = selected.reference_preset;
    }
  }
  state.trainingDirty = true;
  void saveTrainingConfig();
}
function readTrainingValues() {
  return {
    policy: byId("training-policy").value,
    batch_size: byId("training-batch").value,
    preset: byId("training-preset").value,
    custom_steps: Number(byId("training-custom-steps").value),
    checkpoint_interval: Number(byId("training-checkpoint-interval").value),
    resume: byId("training-resume").checked,
    output_name: byId("training-output-name").value.trim()
  };
}
async function saveTrainingConfig() {
  if (!state.trainingDirty || state.trainingPending) return;
  const payload = readTrainingValues();
  state.trainingPending = true;
  state.trainingPendingAt = Date.now();
  // Keep the complete submitted configuration while the authoritative
  // snapshot catches up.  A poll can arrive after the POST but still contain
  // the previous values; retaining every field prevents that stale snapshot
  // from visibly reverting a user's selection.
  state.trainingPendingValues = { ...payload };
  byId("training-progress").textContent = "";
  try {
    await postCommand("/api/v1/training/config", payload, (snapshot) => !["running", "starting", "stopping"].includes(snapshot.training?.status));
    state.trainingPolicyConfirmed = payload.policy;
    state.trainingDirty = false;
    byId("training-progress").textContent = "";
    window.clearTimeout(state.timer); state.timer = window.setTimeout(refresh, 150);
  } catch (error) {
    // Retain the user's edit on rejection (RACE D): keep trainingDirty so the
    // next poll keeps the local values instead of reverting to the snapshot.
    // The Train button stays gated until the user adjusts and retries.
    state.trainingPendingValues = null;
    state.trainingDirty = true;
    renderTraining(state.trainingLastSnapshot || {}, {}, { status: state.validationStatus }, state.trainingPolicyEnvironments || {});
    byId("training-progress").textContent = `Training settings rejected: ${error.message}`;
  } finally {
    state.trainingPending = false;
    // Last selection wins: if a different policy was picked while this save was
    // in flight, fire one follow-up save with the latest value. Converges to
    // the final selection even after rapid changes.
    if (state.trainingPendingValues && Object.keys(payload).some((key) => String(state.trainingPendingValues[key]) !== String(payload[key]))) {
      state.trainingDirty = true;
      void saveTrainingConfig();
    }
  }
}

function closeTrainingPolicyInstallDialog() {
  const dialog = byId("training-policy-install-dialog");
  if (dialog.open) dialog.close();
  state.trainingPolicyPending = null;
  state.trainingPolicyPendingAt = 0;
}
async function installTrainingPolicy(withWeights = false) {
  const policy = state.trainingPolicyPending;
  if (!policy) return;
  const confirmButton = byId("training-policy-install-confirm");
  const confirmWeightsButton = byId("training-policy-install-confirm-weights");
  confirmButton.disabled = true;
  confirmWeightsButton.disabled = true;
  byId("training-progress").textContent = withWeights
    ? "Installing policy dependencies and pre-downloading model weights..."
    : "Installing policy dependencies...";
  try {
    await postCommand("/api/v1/policy-environments/install", { policy, download_weights: withWeights }, () => true);
    state.trainingPolicyInstallAwaiting = policy;
    closeTrainingPolicyInstallDialog();
    byId("training-progress").textContent = withWeights
      ? "Policy environment is installing (dependencies and weights); this page will update when ready."
      : "Policy dependencies are installing; this page will update when ready.";
    window.clearTimeout(state.timer); state.timer = window.setTimeout(refresh, 150);
  } catch (error) { byId("training-progress").textContent = `Policy installation rejected: ${error.message}`; }
  finally {
    confirmButton.disabled = false;
    confirmWeightsButton.disabled = false;
  }
}
async function toggleTraining() {
  const button = byId("training-action");
  if (button.disabled || state.trainingPending) return;
  const action = button.dataset.action;
  if (action === "start" && ["reviewing", "running"].includes(state.fusionSnapshot?.status)) {
    // B5 owner-loop gate mirror: a queued training.start would be rejected
    // with dataset_fusion_active while the status stays "idle"; surface that
    // from the polled fusion snapshot instead of silently latching pending.
    byId("training-progress").textContent = friendlyError("dataset_fusion_active");
    return;
  }
  const payload = action === "start" && byId("training-resume").checked
    ? { confirm_batch_change: window.confirm("Resume the selected checkpoint with these settings? If the batch size changed, the run will not be sample-for-sample identical.") }
    : {};
  if (action === "start" && byId("training-resume").checked && !payload.confirm_batch_change) return;
  state.trainingPending = true;
  // Stamp the latch so renderTraining can expire it if an owner-loop
  // rejection keeps training.status at "idle" (reviewer F3).
  state.trainingPendingAt = Date.now();
  button.disabled = true;
  button.textContent = action === "start" ? "Starting Training…" : "Stopping Training…";
  byId("training-progress").textContent = action === "start" ? "Starting training…" : "Stopping training…";
  let accepted = false;
  try {
    await postCommand(`/api/v1/training/${action}`, payload, () => true);
    accepted = true;
    if (action === "start") {
      button.dataset.action = "stop";
      button.textContent = "Stop Training";
      byId("training-progress").textContent = "Training started. Waiting for the first progress update…";
    }
    window.clearTimeout(state.timer); state.timer = window.setTimeout(refresh, 150);
  } catch (error) {
    byId("training-progress").textContent = `Training command rejected: ${error.message}`;
    button.dataset.action = action;
    button.textContent = action === "start" ? "Train Policy" : "Stop Training";
  } finally {
    // Keep the control latched until the next authoritative training snapshot
    // reports the accepted state.  Clearing it as soon as the HTTP response
    // arrived allowed a stale idle poll to make Start Training clickable again.
    if (!accepted) state.trainingPending = false;
    window.clearTimeout(state.timer); state.timer = window.setTimeout(refresh, 150);
  }
}
async function selectTrainedRun() {
  if (state.checkpointPending || !byId("trained-run").value) return;
  state.checkpointPending = true;
  try {
    await postCommand("/api/v1/checkpoints/select", { label: byId("trained-run").value }, () => true);
    window.clearTimeout(state.timer); state.timer = window.setTimeout(refresh, 150);
  } catch (error) {
    byId("policy-browser-status").textContent = `Checkpoint selection rejected: ${error.message}`;
  } finally { state.checkpointPending = false; }
}
function openCheckpointDialog() {
  const dialog = byId("checkpoint-search-dialog");
  if (typeof dialog.showModal === "function") dialog.showModal();
}
function closeCheckpointDialog() { const dialog = byId("checkpoint-search-dialog"); if (dialog.open) dialog.close(); }
async function selectCheckpointPath() {
  const path = byId("checkpoint-manual-path").value.trim();
  if (!path || state.checkpointPending) { byId("checkpoint-dialog-status").textContent = "Enter a checkpoint folder path."; return; }
  state.checkpointPending = true;
  byId("checkpoint-dialog-status").textContent = "Inspecting checkpoint...";
  try {
    await postCommand("/api/v1/checkpoints/select-path", { path }, () => true);
    closeCheckpointDialog();
    window.clearTimeout(state.timer); state.timer = window.setTimeout(refresh, 150);
  } catch (error) { byId("checkpoint-dialog-status").textContent = `Checkpoint rejected: ${error.message}`; }
  finally { state.checkpointPending = false; }
}
const POLICY_CONFIG_IDS = ["policy-task-instruction", "policy-action-smoothing"];
async function savePolicyConfig() {
  if (state.policyConfigPending || !state.policyConfigDirty) return;
  state.policyConfigPending = true;
  try {
    await submitPanelSave({
      key: "policy-config",
      elements: POLICY_CONFIG_IDS,
      readValues: () => ({
        "policy-task-instruction": readControlValue(byId("policy-task-instruction")).trim(),
        "policy-action-smoothing": readControlValue(byId("policy-action-smoothing")) || "off",
      }),
      post: (values) => postCommand("/api/v1/policy/config", {
        task_instruction: values["policy-task-instruction"],
        action_smoothing: values["policy-action-smoothing"],
      }, () => true),
      onConfirmed: () => {
        state.policyConfigDirty = false;
        byId("policy-browser-status").textContent = "Inference settings saved.";
      },
      onExpired: () => {
        state.policyConfigDirty = false;
        byId("policy-browser-status").textContent = "Inference settings not confirmed; showing current server value.";
      },
      onFailure: (error) => {
        byId("policy-browser-status").textContent = `Inference settings rejected: ${error.message}`;
      },
    });
  } finally { state.policyConfigPending = false; }
}
async function openTrainingOutput() {
  try { await postCommand("/api/v1/training/output/open", {}, () => true); }
  catch (error) { byId("training-progress").textContent = `Could not open output: ${error.message}`; }
}
async function togglePolicy() {
  const button = byId("policy-action");
  if (button.disabled || state.policyPending) return;
  const action = button.dataset.action;
  if (action === "start" && !window.confirm("The robot will first move to the dataset-derived starting pose, then begin autonomous full-arm motion. Clear the workspace and remove anything held by the gripper. Continue?")) return;
  state.policyPending = true;
  button.disabled = true;
  try {
    const payload = action === "start" ? { pose_notice_acknowledged: true } : {};
    await postCommand(`/api/v1/policy/${action}`, payload, () => true);
    byId("policy-browser-status").textContent = action === "start" ? "Starting policy..." : "Stopping policy...";
    window.clearTimeout(state.timer); state.timer = window.setTimeout(refresh, 150);
  } catch (error) {
    byId("policy-browser-status").textContent = `Policy command rejected: ${error.message}`;
  } finally { state.policyPending = false; }
}
async function moveToDatasetPose() {
  if (byId("policy-pose").disabled || state.policyPending) return;
  if (!window.confirm("The robot will slowly move all six joints, including the gripper, to the dataset-derived starting pose. Clear the workspace and remove anything held by the gripper. Continue?")) return;
  state.policyPending = true;
  try {
    await postCommand("/api/v1/policy/pose", { pose_notice_acknowledged: true }, () => true);
    byId("policy-browser-status").textContent = "Moving to dataset-derived starting pose...";
    window.clearTimeout(state.timer); state.timer = window.setTimeout(refresh, 150);
  } catch (error) {
    byId("policy-browser-status").textContent = `Dataset pose command rejected: ${error.message}`;
  } finally { state.policyPending = false; }
}
async function runHealthAction(action) {
  const statusNode = byId("health-command-status");
  statusNode.textContent = action === "refresh" ? "Checking system health..." : (action === "repair" ? "Repairing the current project link..." : "Checking and rebuilding local certificates...");
  for (const id of ["health-refresh", "health-repair", "health-certificates"]) byId(id).disabled = true;
  try {
    await postCommand(`/api/v1/health/${action}`, {}, () => true);
    statusNode.textContent = action === "refresh" ? "System check complete." : "Maintenance finished. See Last maintenance in the status list for the result.";
    window.clearTimeout(state.timer); state.timer = window.setTimeout(refresh, 250);
  } catch (error) { statusNode.textContent = `Health command rejected: ${error.message}`; }
}
async function importCalibration(file) {
  if (!file || state.calibrationPending || !serverIsStopped(state.serverStatus)) return;
  const statusNode = byId("calibration-status");
  if (file.size < 1 || file.size > 4096) { statusNode.textContent = "Calibration JSON must be between 1 byte and 4 KB."; return; }
  let content;
  try {
    content = JSON.parse(await file.text());
    if (!content || typeof content !== "object" || Array.isArray(content)) throw new Error("expected a JSON object");
  } catch (error) { statusNode.textContent = `Calibration file is invalid: ${error.message}`; return; }
  state.calibrationPending = true;
  statusNode.textContent = "Importing calibration...";
  renderCalibration({}, state.serverStatus);
  try {
    await postCommand("/api/v1/calibration/import", { filename: file.name, content }, (snapshot) => serverIsStopped(snapshot.server?.status));
    statusNode.textContent = "Calibration imported. WSL was restarted.";
    window.clearTimeout(state.timer); state.timer = window.setTimeout(refresh, 150);
  } catch (error) { statusNode.textContent = `Calibration import rejected: ${error.message}`; }
  finally { state.calibrationPending = false; byId("calibration-file").value = ""; }
}
async function exportCalibration() {
  if (state.calibrationPending) return;
  const statusNode = byId("calibration-status");
  state.calibrationPending = true;
  statusNode.textContent = "Preparing calibration download...";
  renderCalibration({}, state.serverStatus);
  try {
    const exported = await getJson("/api/v1/calibration/export");
    const blob = new Blob([JSON.stringify(exported.content, null, 4) + "\n"], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url; link.download = exported.filename || "telerobot_calibration.json";
    document.body.append(link); link.click(); link.remove(); URL.revokeObjectURL(url);
    statusNode.textContent = `Calibration exported as ${link.download}.`;
  } catch (error) { statusNode.textContent = `Calibration export failed: ${error.message}`; }
  finally { state.calibrationPending = false; }
}
async function deleteCalibration() {
  if (state.calibrationPending || !serverIsStopped(state.serverStatus)) return;
  if (!window.confirm("Delete the saved robot calibration? The next robot launch will require calibration again.")) return;
  state.calibrationPending = true;
  byId("calibration-status").textContent = "Deleting calibration...";
  renderCalibration({}, state.serverStatus);
  try {
    await postCommand("/api/v1/calibration/delete", { confirmed: true }, (snapshot) => serverIsStopped(snapshot.server?.status));
    byId("calibration-status").textContent = "Calibration deleted. The next robot launch will recalibrate.";
    window.clearTimeout(state.timer); state.timer = window.setTimeout(refresh, 150);
  } catch (error) { byId("calibration-status").textContent = `Calibration deletion rejected: ${error.message}`; }
  finally { state.calibrationPending = false; }
}
async function copyRemoteLink() {
  try {
    const payload = await getJson("/api/v1/remote-link");
    await navigator.clipboard.writeText(payload.url);
    setConnectionStatus("Dashboard link copied. Open it on another device on this network.");
  } catch (error) {
    setConnectionStatus(`Could not copy the dashboard link: ${error.message}`, "warning");
  }
}
async function loadConnectionGuide() {
  if (state.connectionLinksLoaded) return;
  state.connectionLinksLoaded = true;
  const statusNode = byId("connection-guide-status");
  const entries = [
    ["remote-link", "dashboard-url", "dashboard-copy-address", "dashboard-go-page", "dashboard-qr", "/api/v1/qr/dashboard.svg"],
    ["webxr-link", "webxr-url", "webxr-copy-address", "webxr-go-page", "webxr-qr", "/api/v1/qr/webxr.svg"]
  ];
  for (const [read, textId, buttonId, goId, imageId, qrPath] of entries) {
    if (!supportsRead(read)) continue;
    try {
      const payload = await getJson(`/api/v1/${read}`);
      byId(textId).textContent = payload.url;
      byId(buttonId).dataset.url = payload.url;
      byId(buttonId).disabled = false;
      byId(goId).dataset.url = payload.url;
      byId(goId).disabled = false;
      const image = byId(imageId);
      image.addEventListener("error", () => {
        image.hidden = true;
        statusNode.textContent = "QR codes need the latest installation files. Use Copy Dashboard/Copy WebXR, or run Repair Installation once.";
      }, { once: true });
      image.src = qrPath;
      image.hidden = false;
    } catch (error) {
      byId(textId).textContent = "Address unavailable";
      statusNode.textContent = `Connection address unavailable: ${error.message}`;
    }
  }
}
async function copyWebXrLink() {
  try {
    const payload = await getJson("/api/v1/webxr-link");
    await navigator.clipboard.writeText(payload.url);
    setConnectionStatus("WebXR link copied. Open it on the headset on this network.");
  } catch (error) {
    setConnectionStatus(`Could not copy the WebXR link: ${error.message}`, "warning");
  }
}
function goToConnectionPage(buttonId) {
  const url = byId(buttonId).dataset.url;
  if (url) window.open(url, "_blank", "noopener,noreferrer");
}
async function runLauncherAction(action) {
  const restarting = action === "restart";
  const message = restarting
    ? "Restart TeLeRobot? Connected browser pages will briefly disconnect and reconnect."
    : "Exit TeLeRobot completely? This stops the server, cameras, recording, training, and autonomous policy for every connected device. Closing this tab alone only disconnects this device.";
  if (!window.confirm(message)) return;
  if (!restarting) {
    state.shutdownRequested = true;
    window.clearTimeout(state.timer);
    for (const control of document.querySelectorAll("button, input, select")) control.disabled = true;
    byId("exit-program").textContent = "Shutting Down...";
    setConnectionStatus("Shutting down TeLeRobot for every connected device…", "stopping");
  }
  try {
    await postCommand(`/api/v1/launcher/${action}`, {}, () => true);
    setConnectionStatus(restarting ? "Restarting TeLeRobot…" : "TeLeRobot is shutting down. You may close this tab.", "stopping");
    if (!restarting) document.title = "TeLeRobot — Shutting Down";
  } catch (error) {
    state.shutdownRequested = false;
    setConnectionStatus(`TeLeRobot could not complete the command: ${error.message}`, "warning");
    window.clearTimeout(state.timer); state.timer = window.setTimeout(refresh, 150);
  }
}
async function refresh() {
  if (state.shutdownRequested) return;
  const generation = ++state.refreshGeneration;
  const current = () => !state.shutdownRequested && generation === state.refreshGeneration;
  try {
    const snapshot = await getJson("/api/v1/snapshot");
    if (!current()) return;
    renderSnapshot(snapshot);
    await loadConnectionGuide();
    if (!current()) return;
    const logs = await getJson(`/api/v1/logs?after=${encodeURIComponent(state.cursor)}&limit=100`);
    if (!current()) return;
    renderLogs(logs);
    const aiLogs = await getJson(`/api/v1/logs/ai?after=${encodeURIComponent(state.aiCursor)}&limit=100`);
    if (!current()) return;
    renderLogs(aiLogs, "ai");
    setConnectionStatus("", "connected");
    state.retryMs = POLL_MS;
  } catch (error) {
    if (!current()) return;
    setConnectionStatus("TeLeRobot is temporarily unavailable. Reconnecting…", "reconnecting");
    status("supervisor", "unavailable");
    const button = byId("server-action"); button.disabled = true; button.textContent = "TeLeRobot Unavailable";
    for (const id of ["camera-resolution", "camera-fps", "camera-profile-apply", "camera-scan", "camera-roles-apply", "teleop-workspace-scale", "teleop-gripper-trigger", "teleop-motion-smoothing", "teleop-gripper-speed", "teleop-wrist-roll-speed", "teleop-natural-wrist-arc", "teleop-movement-clamps", "teleop-joint-custom-deg", "teleop-end-effector-custom-cm", "teleop-frequency", "teleop-control-scheme", "teleop-binding-grip", "teleop-binding-trigger", "teleop-binding-face_primary", "teleop-binding-face_secondary", "teleop-binding-thumbstick_y", "teleop-binding-thumbstick_x", "diagnostic-capture-start", "diagnostic-capture-stop", "teleop-trace-start", "teleop-trace-stop", "teleop-trace-save", "teleop-trace-download", "recording-enabled", "recording-dataset-name", "recording-push-to-hub", "recording-reset-after", "recording-hf-owner", "recording-hf-repository", "dataset-library", "dataset-choose-open", "dataset-select", "dataset-manual-path", "dataset-import-path", "deep-validation-action", "dataset-more-info", "training-policy", "training-batch", "training-preset", "training-resume", "training-output-name", "training-action", "training-output-open", "trained-run", "checkpoint-search-open", "policy-task-instruction", "policy-action-smoothing", "policy-action", "policy-pose", "server-reset-pose", "calibration-import", "calibration-export", "calibration-delete"]) byId(id).disabled = true;
    state.retryMs = Math.min(state.retryMs * 2, MAX_BACKOFF_MS);
  } finally {
    window.clearTimeout(state.timer);
    if (current()) state.timer = window.setTimeout(refresh, state.retryMs);
  }
}
byId("server-action").addEventListener("click", () => {
  if (byId("server-action").dataset.action === "start" && state.recordingTarget.enabled && byId("recording-enabled").checked) openRecordingStartDialog();
  else sendServerCommand();
});
byId("server-reset-pose").addEventListener("click", resetServerPose);
byId("diagnostic-capture-start").addEventListener("click", () => { void requestQuestCapture(true); });
byId("diagnostic-capture-stop").addEventListener("click", () => { void requestQuestCapture(false); });
byId("teleop-trace-start").addEventListener("click", () => {
  if (byId("teleop-trace-start").disabled) return;
  void sendTeleopTrace("start");
});
byId("teleop-trace-stop").addEventListener("click", () => {
  if (byId("teleop-trace-stop").disabled) return;
  void sendTeleopTrace("stop");
});
byId("teleop-trace-save").addEventListener("click", () => {
  if (byId("teleop-trace-save").disabled) return;
  void sendTeleopTrace("save");
});
byId("teleop-trace-download").addEventListener("click", () => {
  if (byId("teleop-trace-download").disabled) return;
  downloadTeleopTrace();
});
byId("recording-start-cancel").addEventListener("click", closeRecordingStartDialog);
byId("recording-start-resume").addEventListener("click", () => startRecordingWith("resume"));
byId("recording-start-new").addEventListener("click", () => startRecordingWith("new"));
byId("recording-start-no-recording").addEventListener("click", () => { void continueWithoutRecording(); });
for (const id of ["dummy-mode", "no-cameras-mode", "debug-logs"]) byId(id).addEventListener("change", saveLauncherToggles);
byId("camera-resolution").addEventListener("change", cameraProfileChanged);
byId("camera-fps").addEventListener("change", cameraProfileChanged);
byId("camera-profile-apply").addEventListener("click", saveCameraProfile);
byId("camera-scan").addEventListener("click", scanCameras);
byId("camera-roles-apply").addEventListener("click", saveCameraRoles);
byId("camera-assignment-rescan").addEventListener("click", () => scanCameras({ fromDialog: true }));
byId("camera-assignment-continue").addEventListener("click", () => saveCameraRoles({ fromDialog: true }));
byId("camera-assignment-cancel").addEventListener("click", () => { void cancelCameraAssignment(); });
byId("camera-assignment-dialog").addEventListener("cancel", (event) => { event.preventDefault(); void cancelCameraAssignment(); });
// Keep one delegated listener for the whole teleoperation panel.  The
// document-level input/change ownership listener above still runs first, so
// the edit guard records the user's value before the panel save is admitted.
// Mapping draft controls are routed to the local draft (no auto-save); only
// TELEOP_AUTO_IDS enter the auto-save transaction, so a hidden draft can
// never leak into an unrelated field save. Scoping by the panel prevents
// unrelated controls from entering the transaction.
const teleopPanel = document.querySelector("#control-panel > details.panel");
document.addEventListener("change", (event) => {
  const target = event.target;
  if (!event.isTrusted || !target || typeof target.id !== "string") return;
  if (!teleopPanel || !teleopPanel.contains(target)) return;
  // Mapping draft controls never auto-save: they mutate only the local draft.
  // (Custom-only editor: the six binding rows are the entire draft.)
  if (TELEOP_MAPPING_IDS.includes(target.id)) {
    if (!state.mappingDraftActive) return;
    onDraftBindingChange(event);
    return;
  }
  if (!TELEOP_AUTO_IDS.includes(target.id)) return;
  // The two shared selects stage their own saves: the clamp select resolves
  // BOTH backend fields from the single pick, and the scheme select stages
  // its preset bindings through the mapping-draft machinery.
  if (target.id === "teleop-movement-clamps") {
    onClampSelectChange();
    return;
  }
  if (target.id === "teleop-control-scheme") {
    void onControlSchemeChange();
    return;
  }
  teleopChanged(event);
}, false);
byId("teleop-mapping-open").addEventListener("click", openMappingSubpage);
byId("teleop-mapping-back").addEventListener("click", discardMappingDraft);
byId("teleop-mapping-apply").addEventListener("click", () => { void applyMappingDraft(); });
for (const id of ["recording-enabled", "recording-dataset-name", "recording-push-to-hub", "recording-reset-after", "recording-hf-owner", "recording-hf-repository"]) byId(id).addEventListener("change", recordingChanged);
byId("dataset-choose-open").addEventListener("click", openDatasetDialog);
byId("dataset-fusion-open").addEventListener("click", openFusionDialog);
byId("dataset-choose-cancel").addEventListener("click", cancelFusionOrClose);
byId("dataset-choose-dialog").addEventListener("cancel", (event) => {
  if (state.fusion.active) { event.preventDefault(); void cancelFusionOrClose(); }
});
byId("fusion-review").addEventListener("click", () => { void reviewFusion(); });
byId("fusion-start").addEventListener("click", () => { void startFusion(); });
byId("fusion-mode").addEventListener("change", () => renderFusionUi(null));
byId("fusion-back").addEventListener("click", () => {
  state.fusion.stage = "selection";
  state.fusion.review = null;
  state.fusion.reviewKey = "";
  renderFusionUi(null);
});
byId("dataset-select").addEventListener("click", () => { closeDatasetDialog(); void selectDataset(); });
byId("dataset-import-path").addEventListener("click", importDatasetPath);
byId("dataset-library").addEventListener("change", () => {
  byId("dataset-select").disabled = !byId("dataset-library").value;
  if (state.fusion.active) renderFusionUi(null);
});
function refreshDatasetBrowser() {
  renderDatasetOptions();
  // Fusion uses its own click-to-toggle source list. Keep that list in sync
  // with filtering and sorting without rebuilding the underlying selection.
  if (state.fusion.active) renderFusionUi(null);
}
byId("dataset-filter").addEventListener("input", refreshDatasetBrowser);
byId("dataset-sort").addEventListener("change", refreshDatasetBrowser);
byId("deep-validation-action").addEventListener("click", toggleDeepValidation);
byId("dataset-more-info").addEventListener("click", () => {
  state.validationDetailsOpen = !state.validationDetailsOpen;
  const details = byId("dataset-validation-details");
  details.hidden = !state.validationDetailsOpen;
  byId("dataset-more-info").textContent = state.validationDetailsOpen ? "Hide More Info" : "Show More Info";
});
for (const id of ["training-policy", "training-batch", "training-preset", "training-checkpoint-interval", "training-resume", "training-output-name", "training-custom-steps"]) byId(id).addEventListener("change", trainingChanged);
// These controls are edited as text/number fields.  Keep the active field
// local while snapshots poll in; selects continue to use normal pending
// reconciliation in renderTraining.
for (const id of ["training-checkpoint-interval", "training-output-name", "training-custom-steps"]) {
  byId(id).addEventListener("input", (event) => {
    // Keep an in-progress edit local while the user types. The normal change
    // event commits it once the control loses focus.
    state.trainingEditingField = event.target.id;
    state.trainingDirty = true;
  });
  byId(id).addEventListener("blur", (event) => {
    state.trainingEditingField = null;
    if (state.trainingDirty && !state.trainingPending) trainingChanged(event);
  });
}
byId("training-action").addEventListener("click", toggleTraining);
byId("training-output-open").addEventListener("click", openTrainingOutput);
byId("training-policy-install-cancel").addEventListener("click", closeTrainingPolicyInstallDialog);
byId("training-policy-install-confirm").addEventListener("click", () => { void installTrainingPolicy(false); });
byId("training-policy-install-confirm-weights").addEventListener("click", () => { void installTrainingPolicy(true); });
byId("training-policy-install-dialog").addEventListener("cancel", (event) => { event.preventDefault(); closeTrainingPolicyInstallDialog(); });
byId("trained-run").addEventListener("change", selectTrainedRun);
byId("checkpoint-search-open").addEventListener("click", openCheckpointDialog);
byId("checkpoint-search-cancel").addEventListener("click", closeCheckpointDialog);
byId("checkpoint-select-path").addEventListener("click", selectCheckpointPath);
byId("policy-task-instruction").addEventListener("input", () => {
  state.policyConfigEditing = true;
  state.policyConfigDirty = true;
});
byId("policy-task-instruction").addEventListener("blur", () => {
  state.policyConfigEditing = false;
  void savePolicyConfig();
});
byId("policy-action-smoothing").addEventListener("change", () => {
  state.policyConfigDirty = true;
  void savePolicyConfig();
});
byId("policy-action").addEventListener("click", togglePolicy);
byId("policy-pose").addEventListener("click", moveToDatasetPose);
byId("health-refresh").addEventListener("click", () => runHealthAction("refresh"));
byId("health-repair").addEventListener("click", () => runHealthAction("repair"));
byId("health-certificates").addEventListener("click", () => runHealthAction("certificates"));
byId("calibration-import").addEventListener("click", () => byId("calibration-file").click());
byId("calibration-file").addEventListener("change", () => importCalibration(byId("calibration-file").files[0]));
byId("calibration-export").addEventListener("click", exportCalibration);
byId("calibration-delete").addEventListener("click", deleteCalibration);
byId("dashboard-copy-address").addEventListener("click", copyRemoteLink);
byId("webxr-copy-address").addEventListener("click", copyWebXrLink);
byId("dashboard-go-page").addEventListener("click", () => goToConnectionPage("dashboard-go-page"));
byId("webxr-go-page").addEventListener("click", () => goToConnectionPage("webxr-go-page"));
byId("restart-program").addEventListener("click", () => runLauncherAction("restart"));
byId("exit-program").addEventListener("click", () => runLauncherAction("exit"));
// Dashboard tabs (Control Center, Training & AI, Debug-only Testing). The
// Testing tab is hidden unless Debug Mode is on; its visibility is driven by
// the snapshot render (renderTestingTabVisibility in dashboard_view.js). This
// local helper mirrors that module's activateTab semantics exactly but stays
// local so startup never depends on a newly-added named export (see the
// stale-asset note at the top of this file).
const DASHBOARD_TABS = [["control-tab", "control-panel"], ["training-tab", "training-panel"], ["testing-tab", "testing-panel"]];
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
for (const [tabId, panelId] of DASHBOARD_TABS) {
  byId(tabId).addEventListener("click", () => {
    // A hidden tab (Testing while Debug Mode is off) is never reachable.
    if (byId(tabId).hidden) return;
    activateTab(tabId, panelId);
  });
}
for (const [buttonId, bodyId] of [["logs-toggle", "logs-body"], ["ai-logs-toggle", "ai-logs-body"]]) {
  byId(buttonId).addEventListener("click", () => {
    const body = byId(bodyId);
    body.hidden = !body.hidden;
    byId(buttonId).textContent = body.hidden ? "Show Activity Log" : "Hide Activity Log";
  });
}
refresh();
