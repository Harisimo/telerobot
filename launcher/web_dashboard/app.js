(() => {
  "use strict";
  const POLL_MS = 2500;
  const MAX_BACKOFF_MS = 30000;
  const MAX_VISIBLE_LOGS = 250;
  const state = { instanceId: null, revision: -1, cursor: 0, aiCursor: 0, logs: [], aiLogs: [], logTelemetry: "", aiLogTelemetry: "", retryMs: POLL_MS, timer: null, serverClockOffsetMs: 0, capabilities: null, connectionLinksLoaded: false, pendingAction: null, pendingStartErrorCode: null, serverStartBlocked: false, serverStatus: "unknown", serverLastErrorCode: null, validationStatus: "unknown", validationMode: "", recordingTarget: {}, launcherTogglesPending: false, cameraProfileDirty: false, cameraProfilePending: false, cameraRolesDirty: false, cameraRolesPending: false, cameraRoleSelections: {}, cameraRoleSelectionKey: "", cameraAssignment: {}, cameraAssignmentDialogActive: false, cameraAssignmentOpenLaunchId: null, cameraAssignmentClosedLaunchId: null, cameraAssignmentSubmitting: false, cameraAssignmentCancelPending: false, teleopDirty: false, teleopPending: false, recordingDirty: false, recordingPending: false, datasetPending: false, validationPending: false, trainingDirty: false, trainingPending: false, checkpointPending: false, policyPending: false, calibrationPending: false, shutdownRequested: false };
  const byId = (id) => document.getElementById(id);
  const text = (value) => value === null || value === undefined || value === "" ? "—" : String(value);
  const FRIENDLY_ERRORS = Object.freeze({
    camera_assignment_active: "Finish or cancel camera role setup first.",
    dataset_not_found: "The selected dataset folder could not be found.",
    invalid_dataset_name: "Use a simple dataset name without folders or special path characters.",
    recording_active: "Stop and save or discard the current recording first.",
    server_must_be_running: "Start the server before using this action.",
    server_must_be_stopped: "Stop the server before using this action.",
    server_transition_active: "Wait for the current server operation to finish.",
    stale_revision: "The dashboard state changed. Please try the action again.",
    validation_active: "Wait for the current dataset validation to finish."
  });
  function setConnectionStatus(message, status = "connected") {
    const node = byId("connection-status");
    node.textContent = message;
    node.dataset.state = status;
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
    setCapabilityVisibility("copy-remote-link", supportsRead("remote-link"));
    setCapabilityVisibility("copy-webxr-link", supportsRead("webxr-link"));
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
    const profileRow = byId("camera-profile-apply").closest(".camera-profile-row");
    if (profileRow) profileRow.hidden = !(supportsCommand("camera.profile") || supportsCommand("camera.profile.restart"));
    setCapabilityPanel("camera-scan", supportsCommand("camera.scan") && supportsCommand("camera.roles"));
    setCapabilityPanel("teleop-workspace-scale", supportsCommand("teleop.settings"));
    setCapabilityPanel("recording-enabled", supportsCommand("recording.config"));
    const datasetVisible = supportsCommand("dataset.select") || supportsCommand("dataset.import_path") || supportsCommand("validation.deep.start") || supportsCommand("validation.deep.cancel");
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
  function setReadiness(id, label, value, readiness = "idle") {
    const node = byId(id);
    node.textContent = `${label}: ${value}`;
    node.dataset.state = readiness;
  }
  function renderConnectionReadiness(snapshot, desired) {
    const server = snapshot.server || {};
    const startup = snapshot.startup || {};
    const robot = snapshot.robot || {};
    const cameras = snapshot.cameras || [];
    const toggles = desired.launcher_toggles || {};
    const live = server.status === "running" || server.ready;
    const working = ["starting", "stopping"].includes(server.status);
    const failed = server.status === "failed";
    setReadiness("dashboard-readiness", "Dashboard", "Connected", "ready");
    const backendText = server.ready ? "Ready" : (working ? (startup.message || `${server.status}…`) : (failed ? "Needs attention" : "Stopped"));
    setReadiness("backend-readiness", "Robot server", backendText, server.ready ? "ready" : (working ? "working" : (failed ? "attention" : "idle")));
    setReadiness("webxr-readiness", "WebXR", server.ready ? "Ready" : (working ? "Starting…" : "Starts with server"), server.ready ? "ready" : (working ? "working" : "idle"));
    const cameraText = toggles.no_cameras_mode ? "Disabled" : (cameras.length ? `${cameras.length} connected` : (live || working ? "Connecting…" : "Stopped"));
    setReadiness("camera-readiness", "Cameras", cameraText, cameras.length ? "ready" : (live || working ? "working" : "idle"));
    const robotReady = Boolean(server.ready && !toggles.dummy_mode);
    const robotText = toggles.dummy_mode ? "Test mode" : (robotReady ? "Connected" : (working ? "Connecting…" : (robot.status === "failed" ? "Needs attention" : "Stopped")));
    setReadiness("robot-readiness", "Robot", robotText, robotReady ? "ready" : (working ? "working" : (robot.status === "failed" ? "attention" : "idle")));
  }
  function renderRuntimeTelemetry(telemetry, recording, cameras, server) {
    const target = Number(telemetry.control_target_hz) || 30;
    const active = Boolean(telemetry.session_active || server.ready || server.status === "running");
    const session = byId("quality-session-state");
    session.textContent = active ? "Live session" : "Server stopped";
    session.dataset.state = active ? "ready" : "idle";
    byId("quality-control-rate").textContent = `${target} Hz fixed target`;

    const rates = { ...(telemetry.camera_distinct_fps || {}) };
    for (const camera of cameras || []) {
      const role = String(camera.role || camera.name || "").toLowerCase().replaceAll(" ", "_");
      const fps = Number(camera.capture_fps);
      if (role && Number.isFinite(fps) && rates[role] === undefined) rates[role] = fps;
    }
    const showRate = (id, role) => {
      const node = byId(id);
      const fps = Number(rates[role]);
      node.textContent = Number.isFinite(fps) ? `${fps.toFixed(1)} distinct FPS` : "Waiting for motion…";
      node.dataset.state = Number.isFinite(fps) ? (fps >= 29 ? "ready" : "working") : "idle";
    };
    showRate("quality-workspace-fps", "workspace");
    showRate("quality-wrist-fps", "right_wrist");

    const recordingState = telemetry.recording_status || recording.status || "disabled";
    const recordingLabels = { disabled: "Disabled", configured: "Ready", recording: "Recording now", finalized: "Episode saved", failed: "Recording failed" };
    const recordingNode = byId("quality-recording-state");
    recordingNode.textContent = recordingLabels[recordingState] || String(recordingState);
    recordingNode.dataset.state = recordingState === "recording" || recordingState === "failed" ? "attention" : (recordingState === "finalized" ? "ready" : "idle");
    byId("quality-saved-episodes").textContent = String(Number(telemetry.saved_episodes) || 0);

    const savedRates = telemetry.last_saved_camera_fps || {};
    const savedParts = [];
    if (Number.isFinite(Number(savedRates.right_wrist))) savedParts.push(`Wrist ${Number(savedRates.right_wrist).toFixed(1)} FPS`);
    if (Number.isFinite(Number(savedRates.workspace))) savedParts.push(`Workspace ${Number(savedRates.workspace).toFixed(1)} FPS`);
    const last = byId("quality-last-cadence");
    last.textContent = savedParts.length ? savedParts.join(" · ") : "No episode cadence yet";
    const numericRates = Object.values(savedRates).map(Number).filter(Number.isFinite);
    const minimum = numericRates.length ? Math.min(...numericRates) : null;
    last.dataset.state = minimum === null ? "idle" : (minimum >= 29 ? "ready" : (minimum >= 24 ? "working" : "attention"));
  }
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
    applyCapabilities(desired.capabilities);
    state.cameraAssignment = desired.camera_assignment || {};
    renderConnectionReadiness(snapshot, desired);
    state.serverStartBlocked = interlocks.some((item) => (item.blocked_commands || []).includes("server.start"));
    const server = snapshot.server || {}; state.serverStatus = server.status || "unknown"; state.serverLastErrorCode = server.last_error_code || null; operation("server", { status: server.status, rows: [["Ready", server.ready], ["Started", formatTime(server.started_at)], ["Stopped", formatTime(server.stopped_at)], ["Last exit", server.last_exit_code], ["Last error", server.last_error_code], ["Restart pending", server.restart_pending]] }); renderServerAction(server); renderStartupProgress(snapshot.startup || {}, server);
    const robot = snapshot.robot || {}; operation("robot", { status: robot.status, rows: [["Operation", robot.active_operation], ["Backend session", robot.backend_session_id]] }); renderResetAction(server, robot);
    const recording = snapshot.recording || {}; operation("recording", { status: recording.status, rows: [["Dataset", recording.dataset_id], ["Episode", recording.episode_index]] });
    const dataset = snapshot.dataset || {}; operation("dataset", { status: dataset.status, rows: [["Identity", dataset.identity || dataset.name], ["Exists", dataset.exists], ["Fresh target", dataset.fresh_target_required]] });
    const validation = snapshot.validation || {}; state.validationStatus = validation.status || "unknown"; state.validationMode = validation.mode || ""; operation("validation", { status: validation.status, rows: [["Mode", validation.mode], ["Progress", progressText(validation.progress)], ["Summary", validation.summary]] });
    const training = snapshot.training || {}; operation("training", { status: training.status, rows: [["Run", training.run_id], ["Policy", training.policy_type], ["Progress", progressText(training.progress)]] });
    const checkpoint = snapshot.checkpoint || {}; operation("checkpoint", { status: checkpoint.status, rows: [["Selection", checkpoint.selection], ["Dataset", checkpoint.associated_dataset_id], ["Compatibility", checkpoint.compatibility]] });
    const policy = snapshot.policy || {}; operation("policy", { status: policy.status, rows: [["Phase", policy.phase], ["Sequence", policy.sequence], ["Stop reason", policy.stop_reason]] });
    renderLauncherToggles(desired.launcher_toggles || {}, server.status);
    renderCameraProfile(desired.camera_profile || {}, server.status);
    renderCameraRoles(desired.camera_assignment || {}, server.status);
    renderTeleop(desired, desired.teleop_options || {});
    state.recordingTarget = desired.recording_target || {};
    renderRuntimeTelemetry(desired.runtime_telemetry || {}, recording, snapshot.cameras || [], server);
    renderRecordingConfig(desired.recording_config || {}, server.status);
    renderDatasetLibrary(desired.dataset_library || [], dataset, validation, server.status);
    renderTraining(desired.training_config || {}, training, validation);
    renderPolicy(desired.trained_runs || {}, checkpoint, policy, server, dataset);
    renderHealth(desired.system_health || {}, server.status);
    renderCalibration(desired.calibration || {}, server.status);
    renderCameras(snapshot.cameras || []); renderInterlocks(interlocks);
  }
  function renderLauncherToggles(toggles, serverStatus) {
    const stopped = serverIsStopped(serverStatus);
    const fields = [["dummy-mode", "dummy_mode"], ["no-cameras-mode", "no_cameras_mode"], ["debug-logs", "debug_logs"]];
    for (const [id, key] of fields) {
      const input = byId(id);
      if (!state.launcherTogglesPending) input.checked = Boolean(toggles[key]);
      input.disabled = !stopped || state.launcherTogglesPending;
    }
    if (!state.launcherTogglesPending) byId("launcher-toggles-status").textContent = stopped ? "" : "Stop the server before changing system toggles.";
  }
  function setOptions(select, values) {
    const normalized = (values || []).map(String);
    if (Array.from(select.options).map((option) => option.value).join("\0") === normalized.join("\0")) return;
    select.replaceChildren();
    for (const value of normalized) { const option = document.createElement("option"); option.value = value; option.textContent = value; select.append(option); }
  }
  function renderCameraProfile(profile, serverStatus) {
    const resolution = byId("camera-resolution");
    const fps = byId("camera-fps");
    const apply = byId("camera-profile-apply");
    setOptions(resolution, profile.resolution_options);
    setOptions(fps, profile.fps_options);
    if (!state.cameraProfileDirty && !state.cameraProfilePending) {
      resolution.value = profile.resolution || "";
      fps.value = profile.fps === undefined ? "" : String(profile.fps);
    }
    const serverStopped = ["idle", "failed", "succeeded", "cancelled"].includes(serverStatus);
    const serverRunning = serverStatus === "running";
    const restartSupported = supportsCommand("camera.profile.restart");
    const stable = serverStopped || (serverRunning && restartSupported);
    resolution.disabled = !stable || state.cameraProfilePending;
    fps.disabled = !stable || state.cameraProfilePending;
    apply.disabled = !stable || !state.cameraProfileDirty || state.cameraProfilePending;
    apply.textContent = serverRunning && restartSupported ? "Apply & Restart Server" : "Apply Camera Profile";
    byId("camera-profile-summary").textContent = profile.resolution && profile.fps ? `Selected: ${profile.resolution} @ ${profile.fps} FPS` : "Camera profile unavailable";
    if (!state.cameraProfileDirty && !state.cameraProfilePending) byId("camera-profile-status").textContent = serverRunning ? (restartSupported ? "Select a new profile to perform a controlled restart." : "Stop the server before changing the camera profile.") : "Changes apply on the next server launch.";
  }
  function renderCameraRoles(assignment, serverStatus) {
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
    const candidateKey = candidates.map((item) => item.key).join("\0");
    if (state.cameraRoleSelectionKey !== candidateKey) {
      state.cameraRoleSelectionKey = candidateKey;
      state.cameraRoleSelections = Object.fromEntries(candidates.map((camera) => [camera.key, camera.role || "disabled"]));
      state.cameraRolesDirty = false;
    } else if (!state.cameraRolesDirty && !state.cameraRolesPending && !state.cameraAssignmentSubmitting) {
      for (const camera of candidates) state.cameraRoleSelections[camera.key] = camera.role || "disabled";
    }
    renderCameraRoleCards(byId("camera-role-list"), assignment, stopped, scanning);
    save.hidden = candidates.length === 0;
    save.disabled = !stopped || !state.cameraRolesDirty || state.cameraRolesPending || state.cameraAssignmentSubmitting || scanning || !cameraRoleAssignmentsValid();
    if (!stopped) byId("camera-roles-status").textContent = "Stop the server before scanning or changing camera roles.";
    else if (assignment.scan_status === "required") byId("camera-roles-status").textContent = "Assign and save camera roles before launching the server. Scan Cameras to capture identification previews.";
    else if (assignment.scan_status === "failed") byId("camera-roles-status").textContent = "No Windows cameras were found.";
    else if (!state.cameraRolesDirty && !state.cameraRolesPending) byId("camera-roles-status").textContent = candidates.length ? "Camera roles are ready." : "Scan to identify connected cameras.";
    renderCameraAssignmentDialog(assignment, stopped, scanning);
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
      // This updates the buttons and the matching card in the other view,
      // without replacing this select while its native menu is in use.
      renderCameraRoles(state.cameraAssignment, state.serverStatus);
    });
    card.append(name, identity, preview, select);
    return card;
  }
  function updateCameraRoleCard(card, camera, roleOptions, stopped, scanning) {
    card.dataset.cameraKey = camera.key;
    card.querySelector(".camera-role-name").textContent = camera.name || camera.busid || "Camera";
    card.querySelector(".camera-role-identity").textContent = camera.busid || "Windows camera";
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
    setOptions(select, roleOptions);
    const selected = state.cameraRoleSelections[camera.key] || "disabled";
    // Polling must never overwrite an open/focused native dropdown. Its
    // change handler has already kept the shared selection state current.
    if (select.value !== selected && document.activeElement !== select) select.value = selected;
    const disabled = !stopped || state.cameraRolesPending || state.cameraAssignmentSubmitting || scanning;
    if (select.disabled !== disabled) select.disabled = disabled;
  }
  function renderCameraRoleCards(list, assignment, stopped, scanning) {
    const existing = new Map(Array.from(list.children).map((card) => [card.dataset.cameraKey, card]));
    const retained = new Set();
    let previous = null;
    for (const camera of assignment.candidates || []) {
      let card = existing.get(camera.key);
      if (!card) card = createCameraRoleCard(camera);
      updateCameraRoleCard(card, camera, assignment.role_options, stopped, scanning);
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
  function renderCameraAssignmentDialog(assignment, stopped, scanning) {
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
    if (workflow === "scanning" || scanning) message.textContent = "Scanning Windows cameras and capturing identification previews…";
    else if (workflow === "failed" || assignment.scan_status === "failed") message.textContent = "No camera preview was found. Check the camera connections, then scan again.";
    else if (candidates.length) message.textContent = "Choose a role for each connected camera, then continue the server launch.";
    else message.textContent = "Waiting for camera previews…";
    renderCameraRoleCards(byId("camera-assignment-role-list"), assignment, stopped, scanning);
    const canContinue = stopped && !scanning && !state.cameraRolesPending && !state.cameraAssignmentSubmitting && candidates.length > 0 && cameraRoleAssignmentsValid();
    byId("camera-assignment-continue").disabled = !canContinue;
    byId("camera-assignment-rescan").disabled = !stopped || scanning || state.cameraRolesPending || state.cameraAssignmentSubmitting;
    byId("camera-assignment-cancel").disabled = state.cameraAssignmentCancelPending || state.cameraAssignmentSubmitting;
    if (state.cameraAssignmentSubmitting) byId("camera-assignment-status").textContent = "Camera roles saved. Waiting for the server launch to continue...";
    else if (!state.cameraRolesPending && !state.cameraAssignmentCancelPending) byId("camera-assignment-status").textContent = canContinue ? "Roles are ready. Continue to launch the server." : (candidates.length ? "Enable at least one camera and use each active role only once." : "");
    if (!dialog.open && typeof dialog.showModal === "function") dialog.showModal();
  }
  function renderTeleop(settings, options) {
    const fields = [
      ["teleop-workspace-scale", "workspace_scale"],
      ["teleop-gripper-trigger", "gripper_trigger_mode"],
      ["teleop-motion-smoothing", "motion_smoothing"],
      ["teleop-gripper-speed", "gripper_speed_mode"]
    ];
    for (const [id, key] of fields) {
      const select = byId(id);
      setOptions(select, options[key]);
      if (!state.teleopDirty && !state.teleopPending) select.value = settings[key] || "";
      select.disabled = state.teleopPending || (state.serverStatus === "running" && !supportsFeature("teleop_live"));
    }
    if (!state.teleopDirty && !state.teleopPending) byId("teleop-status").textContent = state.serverStatus === "running" ? (supportsFeature("teleop_live") ? "Changes are applied live." : "Stop the server before changing teleoperation settings.") : "Settings will be used on the next server launch.";
  }
  function serverIsStopped(status) { return ["idle", "failed", "succeeded", "cancelled"].includes(status); }
  function renderRecordingConfig(config, serverStatus) {
    const stopped = serverIsStopped(serverStatus);
    const fields = ["recording-enabled", "recording-dataset-name", "recording-repository-id", "recording-push-to-hub"];
    if (!state.recordingDirty && !state.recordingPending) {
      byId("recording-enabled").checked = Boolean(config.enabled);
      byId("recording-dataset-name").value = config.dataset_name || "";
      byId("recording-repository-id").value = config.repository_id || "";
      byId("recording-push-to-hub").checked = Boolean(config.push_to_hub);
    }
    for (const id of fields) byId(id).disabled = !stopped || state.recordingPending;
    if (!state.recordingDirty && !state.recordingPending) byId("recording-config-status").textContent = stopped ? "Recording setup is saved for the next server launch." : "Stop the server before changing recording setup.";
  }
  function renderDatasetLibrary(library, dataset, validation, serverStatus) {
    const select = byId("dataset-library");
    const path = byId("dataset-path");
    const libraryKey = library.map((item) => `${item.path}\u0000${item.category}\u0000${item.name}`).join("\u0001");
    if (select.dataset.libraryKey !== libraryKey) {
      const previous = select.value;
      select.replaceChildren(); select.dataset.libraryKey = libraryKey;
      const placeholder = document.createElement("option"); placeholder.value = ""; placeholder.textContent = library.length ? "Choose a project dataset" : "No project datasets found"; select.append(placeholder);
      for (const item of library) { const option = document.createElement("option"); option.value = item.path; option.textContent = `${item.category}: ${item.name}`; select.append(option); }
      if (library.some((item) => item.path === previous)) select.value = previous;
    }
    if (!state.datasetPending && dataset.path && library.some((item) => item.path === dataset.path)) select.value = dataset.path;
    path.value = dataset.path || "";
    const validationActive = validation.status === "running" || state.validationPending;
    select.disabled = !library.length || validationActive || state.datasetPending;
    byId("dataset-choose-open").disabled = !library.length || validationActive || state.datasetPending;
    byId("dataset-select").disabled = !select.value || validationActive || state.datasetPending;
    byId("dataset-manual-path").disabled = validationActive || state.datasetPending;
    byId("dataset-import-path").disabled = validationActive || state.datasetPending;
    const deep = byId("deep-validation-action");
    const deepActive = validation.status === "running" && validation.mode === "deep";
    deep.disabled = state.validationPending || (!deepActive && (!dataset.path || validation.status === "running"));
    deep.textContent = deepActive ? "Cancel Deep Validation" : "Run Deep Validation";
    if (validationActive) byId("dataset-library-status").textContent = deepActive ? "Deep validation is running." : "Quick validation is running.";
    else if (dataset.path) byId("dataset-library-status").textContent = "Dataset selection is validated automatically.";
    else byId("dataset-library-status").textContent = "Choose a project dataset to validate it.";
    const presentation = validation.summary || {};
    const lines = Array.isArray(presentation.lines) ? presentation.lines : [];
    byId("dataset-summary").textContent = lines.length ? lines.join("\n") : "None selected";
    byId("dataset-status").textContent = presentation.status_text || "Dataset Status: Not selected";
  }
  function renderTraining(config, training, validation) {
    const running = ["running", "starting", "stopping"].includes(training.status);
    const fields = [["training-policy", config.policy_options], ["training-batch", config.batch_size_options], ["training-preset", config.preset_options]];
    for (const [id, values] of fields) setOptions(byId(id), values);
    if (!state.trainingDirty && !state.trainingPending) {
      byId("training-policy").value = config.policy || "";
      byId("training-batch").value = String(config.batch_size || "");
      byId("training-preset").value = config.preset || "";
      byId("training-resume").checked = Boolean(config.resume);
      byId("training-output-name").value = config.output_name || "";
    }
    for (const id of ["training-policy", "training-batch", "training-preset", "training-resume", "training-output-name"]) byId(id).disabled = running || state.trainingPending;
    const action = byId("training-action");
    action.dataset.action = running ? "stop" : "start";
    action.textContent = training.status === "stopping" ? "Stopping Training..." : (running ? "Stop Training" : "Train Policy");
    action.disabled = state.trainingPending || (!running && (validation.status !== "succeeded" || state.trainingDirty));
    byId("training-output-open").disabled = running || !config.output_available;
    byId("training-progress").textContent = running || (training.progress && Number(training.progress.total) > 0) ? progressText(training.progress) : "";
  }
  function renderPolicy(runs, checkpoint, policy, server, dataset) {
    const select = byId("trained-run");
    const choices = runs.choices || [];
    const active = ["starting", "running", "stopping"].includes(policy.status);
    setOptions(select, choices.map((item) => item.label));
    if (!state.checkpointPending && choices.some((item) => item.label === runs.selected)) select.value = runs.selected;
    select.disabled = !choices.length || state.checkpointPending || active;
    byId("checkpoint-search-open").disabled = state.checkpointPending || active;
    byId("checkpoint-presentation").textContent = runs.checkpoint_details || "Checkpoint Status: Not selected";
    const action = byId("policy-action");
    action.dataset.action = active ? "stop" : "start";
    action.textContent = policy.status === "starting" ? "Stop Policy Startup" : (policy.status === "stopping" ? "Stopping Policy..." : (active ? "Stop Autonomous Policy" : "Start Autonomous Policy"));
    action.disabled = state.policyPending || (active ? policy.status === "stopping" || !policy.stop_available : checkpoint.status !== "succeeded" || dataset.status !== "succeeded");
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
  function isLiveTelemetry(line) { return /^(?:⏱\s*)?Loop\s+\d+\s*\|.*\bloop\s+fps:\s*/i.test(line); }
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
      else state[linesKey].push(line);
      state[cursorKey] = Math.max(state[cursorKey], Number(entry.cursor) || 0);
    }
    state[linesKey] = state[linesKey].slice(-MAX_VISIBLE_LOGS);
    replaceLogText(byId(ai ? "ai-log-output" : "log-output"), visibleLogText(state[linesKey]));
    if (!ai) {
      setTextIfChanged(byId("live-telemetry"), state.logTelemetry || "Live telemetry: waiting for server");
      setTextIfChanged(byId("logs-status"), payload.resync_required ? "Log history was truncated; resynchronized." : `${state.logs.length} visible lines`);
    }
  }
  async function getJson(path) { const response = await fetch(path, { cache: "no-store", credentials: "same-origin" }); if (!response.ok) throw new Error(`Request failed (${response.status})`); return response.json(); }
  async function postCommand(path, payload, stillApplicable) {
    for (let attempt = 0; attempt < 2; attempt += 1) {
      const issued = new Date(Date.now() + state.serverClockOffsetMs);
      const envelope = {
        command_id: crypto.randomUUID(),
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
    const hasNewStartError = server.last_error_code && server.last_error_code !== state.pendingStartErrorCode;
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
  function renderResetAction(server, robot) {
    const button = byId("server-reset-pose");
    button.disabled = !server.ready || Boolean(robot.active_operation) || state.policyPending;
    button.textContent = robot.active_operation === "reset" ? "Returning to Start Pose…" : "Return to Start Pose";
  }
  async function sendServerCommand(payload = {}) {
    const button = byId("server-action");
    const action = button.dataset.action;
    if (!["start", "stop"].includes(action) || button.disabled) return;
    state.pendingAction = action;
    if (action === "start") {
      state.pendingStartErrorCode = state.serverLastErrorCode;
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
      byId("server-reset-status").textContent = "Reset accepted. Progress is shown in the Activity Log.";
      window.clearTimeout(state.timer); state.timer = window.setTimeout(refresh, 150);
    } catch (error) { byId("server-reset-status").textContent = `Reset rejected: ${error.message}`; }
  }
  async function saveLauncherToggles() {
    if (state.launcherTogglesPending || !serverIsStopped(state.serverStatus)) return;
    const payload = {
      dummy_mode: byId("dummy-mode").checked,
      no_cameras_mode: byId("no-cameras-mode").checked,
      debug_logs: byId("debug-logs").checked
    };
    state.launcherTogglesPending = true;
    byId("launcher-toggles-status").textContent = "Saving system toggles...";
    renderLauncherToggles(payload, state.serverStatus);
    try {
      await postCommand("/api/v1/launcher/toggles", payload, (snapshot) => serverIsStopped(snapshot.server?.status));
      byId("launcher-toggles-status").textContent = "System toggles saved.";
      window.clearTimeout(state.timer); state.timer = window.setTimeout(refresh, 150);
    } catch (error) {
      byId("launcher-toggles-status").textContent = `System toggles rejected: ${error.message}`;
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
    const resume = byId("recording-start-resume");
    const create = byId("recording-start-new");
    const decision = target.decision;
    if (decision === "resume_or_new") {
      message.textContent = `A recording dataset named “${target.dataset_name}” already exists. Resume it or provide a distinct new name.`;
      nameRow.hidden = false; resume.hidden = false; create.hidden = false;
      name.value = target.suggested_new_name || `${target.dataset_name}_new`;
    } else if (decision === "new_required") {
      message.textContent = "The camera profile changed, so this dataset cannot be resumed. Provide a new dataset name.";
      nameRow.hidden = false; resume.hidden = true; create.hidden = false;
      name.value = target.suggested_new_name || `${target.dataset_name}_new`;
    } else if (decision === "new") {
      sendServerCommand({ recording_mode: "new", new_dataset_name: target.dataset_name });
      return;
    } else {
      byId("server-action-status").textContent = "Recording setup is invalid or unavailable. Review the recording settings.";
      return;
    }
    if (typeof dialog.showModal === "function") dialog.showModal();
  }
  function closeRecordingStartDialog() { const dialog = byId("recording-start-dialog"); if (dialog.open) dialog.close(); }
  function startRecordingWith(mode) {
    const target = state.recordingTarget || {};
    const payload = mode === "resume"
      ? { recording_mode: "resume" }
      : { recording_mode: "new", new_dataset_name: byId("recording-new-dataset-name").value.trim() };
    if (mode === "new" && !payload.new_dataset_name) { byId("recording-start-message").textContent = "Enter a new dataset name."; return; }
    closeRecordingStartDialog(); sendServerCommand(payload);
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
  async function saveCameraProfile() {
    const button = byId("camera-profile-apply");
    if (button.disabled) return;
    const payload = { resolution: byId("camera-resolution").value, fps: Number(byId("camera-fps").value) };
    const restarting = state.serverStatus === "running";
    if (restarting && !supportsCommand("camera.profile.restart")) return;
    if (restarting && !window.confirm("Apply this camera profile and restart the server? The headset will disconnect, camera feeds will pause, and a configured recording dataset may require a new name.")) return;
    state.cameraProfilePending = true;
    renderCameraProfile({ ...payload, resolution_options: CAMERA_OPTIONS("camera-resolution"), fps_options: CAMERA_OPTIONS("camera-fps").map(Number) }, state.serverStatus);
    byId("camera-profile-status").textContent = "Saving camera profile...";
    try {
      const endpoint = restarting ? "/api/v1/cameras/profile/restart" : "/api/v1/cameras/profile";
      const commandPayload = restarting ? { ...payload, confirmed: true } : payload;
      await postCommand(endpoint, commandPayload, (snapshot) => restarting ? snapshot.server?.status === "running" : ["idle", "failed", "succeeded", "cancelled"].includes(snapshot.server?.status));
      state.cameraProfileDirty = false;
      byId("camera-profile-status").textContent = restarting ? "Controlled camera restart requested." : "Camera profile saved for the next server launch.";
      window.clearTimeout(state.timer);
      state.timer = window.setTimeout(refresh, 150);
    } catch (error) {
      byId("camera-profile-status").textContent = `Camera profile rejected: ${error.message}`;
    } finally {
      state.cameraProfilePending = false;
      renderCameraProfile({
        ...payload,
        resolution_options: CAMERA_OPTIONS("camera-resolution"),
        fps_options: CAMERA_OPTIONS("camera-fps").map(Number)
      }, state.serverStatus);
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
    let accepted = false;
    try {
      const launchId = state.cameraAssignment.launch_id;
      await postCommand("/api/v1/cameras/roles", launchId ? { assignments, launch_id: launchId } : { assignments }, (snapshot) => ["idle", "failed", "succeeded", "cancelled", "starting", "running"].includes(snapshot.server?.status));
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
      setCameraRoleStatus(`Camera roles rejected: ${error.message}`);
    } finally {
      state.cameraRolesPending = false;
      if (!accepted && fromDialog) state.cameraAssignmentSubmitting = false;
      if (!accepted) renderCameraRoles(state.cameraAssignment, state.serverStatus);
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
  function teleopChanged() {
    if (state.teleopPending) return;
    state.teleopDirty = true;
    byId("teleop-status").textContent = "Unsaved teleoperation changes.";
    void saveTeleop();
  }
  async function saveTeleop() {
    if (!state.teleopDirty || state.teleopPending) return;
    const payload = {
      workspace_scale: byId("teleop-workspace-scale").value,
      gripper_trigger_mode: byId("teleop-gripper-trigger").value,
      motion_smoothing: byId("teleop-motion-smoothing").value,
      gripper_speed_mode: byId("teleop-gripper-speed").value
    };
    state.teleopPending = true;
    for (const id of ["teleop-workspace-scale", "teleop-gripper-trigger", "teleop-motion-smoothing", "teleop-gripper-speed"]) byId(id).disabled = true;
    byId("teleop-status").textContent = state.serverStatus === "running" ? "Applying live teleoperation settings..." : "Saving teleoperation settings...";
    try {
      await postCommand("/api/v1/teleop/settings", payload, () => true);
      state.teleopDirty = false;
      byId("teleop-status").textContent = state.serverStatus === "running" ? "Teleoperation settings applied live." : "Teleoperation settings saved.";
      window.clearTimeout(state.timer);
      state.timer = window.setTimeout(refresh, 150);
    } catch (error) {
      byId("teleop-status").textContent = `Teleoperation settings rejected: ${error.message}`;
    } finally {
      state.teleopPending = false;
    }
  }
  function recordingChanged() {
    if (state.recordingPending) return;
    state.recordingDirty = true;
    byId("server-action").disabled = true;
    byId("recording-config-status").textContent = "Unsaved recording setup.";
    void saveRecordingConfig();
  }
  async function saveRecordingConfig() {
    if (!state.recordingDirty || state.recordingPending) return;
    const payload = {
      enabled: byId("recording-enabled").checked,
      dataset_name: byId("recording-dataset-name").value.trim(),
      repository_id: byId("recording-repository-id").value.trim(),
      push_to_hub: byId("recording-push-to-hub").checked
    };
    state.recordingPending = true;
    for (const id of ["recording-enabled", "recording-dataset-name", "recording-repository-id", "recording-push-to-hub"]) byId(id).disabled = true;
    byId("recording-config-status").textContent = "Saving recording setup...";
    try {
      await postCommand("/api/v1/recording/config", payload, (snapshot) => serverIsStopped(snapshot.server?.status));
      state.recordingDirty = false;
      byId("recording-config-status").textContent = "Recording setup saved for the next server launch.";
      window.clearTimeout(state.timer); state.timer = window.setTimeout(refresh, 150);
    } catch (error) {
      byId("recording-config-status").textContent = `Recording setup rejected: ${error.message}`;
    } finally { state.recordingPending = false; }
  }
  async function selectDataset() {
    const path = byId("dataset-library").value;
    if (!path || state.datasetPending || state.validationPending || state.validationStatus === "running") return;
    state.datasetPending = true;
    byId("dataset-library-status").textContent = "Selecting dataset and starting quick validation...";
    try {
      await postCommand("/api/v1/datasets/select", { path }, () => true);
      window.clearTimeout(state.timer); state.timer = window.setTimeout(refresh, 150);
    } catch (error) {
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
    const dialog = byId("dataset-choose-dialog");
    if (typeof dialog.showModal === "function") dialog.showModal();
  }
  function closeDatasetDialog() {
    const dialog = byId("dataset-choose-dialog");
    if (dialog.open) dialog.close();
  }
  async function toggleDeepValidation() {
    const cancel = state.validationStatus === "running" && state.validationMode === "deep";
    if (byId("deep-validation-action").disabled) return;
    state.validationPending = true;
    byId("dataset-library-status").textContent = cancel ? "Cancelling deep validation..." : "Starting deep validation...";
    try {
      await postCommand(cancel ? "/api/v1/validation/deep/cancel" : "/api/v1/validation/deep/start", {}, () => true);
      window.clearTimeout(state.timer); state.timer = window.setTimeout(refresh, 150);
    } catch (error) {
      byId("dataset-library-status").textContent = `Deep validation rejected: ${error.message}`;
    } finally { state.validationPending = false; }
  }
  function trainingChanged() {
    if (state.trainingPending) return;
    state.trainingDirty = true;
    byId("training-progress").textContent = "Saving training settings...";
    void saveTrainingConfig();
  }
  async function saveTrainingConfig() {
    if (!state.trainingDirty || state.trainingPending) return;
    const payload = {
      policy: byId("training-policy").value,
      batch_size: byId("training-batch").value,
      preset: byId("training-preset").value,
      resume: byId("training-resume").checked,
      output_name: byId("training-output-name").value.trim()
    };
    state.trainingPending = true;
    try {
      await postCommand("/api/v1/training/config", payload, (snapshot) => !["running", "starting", "stopping"].includes(snapshot.training?.status));
      state.trainingDirty = false;
      byId("training-progress").textContent = "";
      window.clearTimeout(state.timer); state.timer = window.setTimeout(refresh, 150);
    } catch (error) {
      byId("training-progress").textContent = `Training settings rejected: ${error.message}`;
    } finally { state.trainingPending = false; }
  }
  async function toggleTraining() {
    const button = byId("training-action");
    if (button.disabled || state.trainingPending) return;
    const action = button.dataset.action;
    const payload = action === "start" && byId("training-resume").checked
      ? { confirm_batch_change: window.confirm("Resume the selected checkpoint with these settings? If the batch size changed, the run will not be sample-for-sample identical.") }
      : {};
    if (action === "start" && byId("training-resume").checked && !payload.confirm_batch_change) return;
    state.trainingPending = true;
    try {
      await postCommand(`/api/v1/training/${action}`, payload, () => true);
      window.clearTimeout(state.timer); state.timer = window.setTimeout(refresh, 150);
    } catch (error) {
      byId("training-progress").textContent = `Training command rejected: ${error.message}`;
    } finally { state.trainingPending = false; }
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
      ["remote-link", "dashboard-url", "dashboard-open", "dashboard-qr", "/api/v1/qr/dashboard.svg"],
      ["webxr-link", "webxr-url", "webxr-open", "webxr-qr", "/api/v1/qr/webxr.svg"]
    ];
    for (const [read, textId, linkId, imageId, qrPath] of entries) {
      if (!supportsRead(read)) continue;
      try {
        const payload = await getJson(`/api/v1/${read}`);
        byId(textId).textContent = payload.url;
        byId(linkId).href = payload.url;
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
    try {
      const snapshot = await getJson("/api/v1/snapshot");
      if (state.shutdownRequested) return;
      renderSnapshot(snapshot);
      await loadConnectionGuide();
      renderLogs(await getJson(`/api/v1/logs?after=${encodeURIComponent(state.cursor)}&limit=100`));
      renderLogs(await getJson(`/api/v1/logs/ai?after=${encodeURIComponent(state.aiCursor)}&limit=100`), "ai");
      setConnectionStatus("Connected — controls are ready", "connected");
      state.retryMs = POLL_MS;
    } catch (error) {
      if (state.shutdownRequested) return;
      setConnectionStatus("TeLeRobot is temporarily unavailable. Reconnecting…", "reconnecting");
      status("supervisor", "unavailable");
      const button = byId("server-action"); button.disabled = true; button.textContent = "TeLeRobot Unavailable";
      for (const id of ["camera-resolution", "camera-fps", "camera-profile-apply", "camera-scan", "camera-roles-apply", "teleop-workspace-scale", "teleop-gripper-trigger", "teleop-motion-smoothing", "teleop-gripper-speed", "recording-enabled", "recording-dataset-name", "recording-repository-id", "recording-push-to-hub", "dataset-library", "dataset-choose-open", "dataset-select", "dataset-manual-path", "dataset-import-path", "deep-validation-action", "training-policy", "training-batch", "training-preset", "training-resume", "training-output-name", "training-action", "training-output-open", "trained-run", "checkpoint-search-open", "policy-action", "policy-pose", "server-reset-pose", "calibration-import", "calibration-export", "calibration-delete"]) byId(id).disabled = true;
      state.retryMs = Math.min(state.retryMs * 2, MAX_BACKOFF_MS);
    } finally {
      window.clearTimeout(state.timer);
      if (!state.shutdownRequested) state.timer = window.setTimeout(refresh, state.retryMs);
    }
  }
  byId("server-action").addEventListener("click", () => {
    if (byId("server-action").dataset.action === "start" && state.recordingTarget.enabled) openRecordingStartDialog();
    else sendServerCommand();
  });
  byId("server-reset-pose").addEventListener("click", resetServerPose);
  byId("recording-start-cancel").addEventListener("click", closeRecordingStartDialog);
  byId("recording-start-resume").addEventListener("click", () => startRecordingWith("resume"));
  byId("recording-start-new").addEventListener("click", () => startRecordingWith("new"));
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
  for (const id of ["teleop-workspace-scale", "teleop-gripper-trigger", "teleop-motion-smoothing", "teleop-gripper-speed"]) byId(id).addEventListener("change", teleopChanged);
  for (const id of ["recording-enabled", "recording-dataset-name", "recording-repository-id", "recording-push-to-hub"]) byId(id).addEventListener("change", recordingChanged);
  byId("dataset-choose-open").addEventListener("click", openDatasetDialog);
  byId("dataset-choose-cancel").addEventListener("click", closeDatasetDialog);
  byId("dataset-select").addEventListener("click", () => { closeDatasetDialog(); void selectDataset(); });
  byId("dataset-import-path").addEventListener("click", importDatasetPath);
  byId("dataset-library").addEventListener("change", () => { byId("dataset-select").disabled = !byId("dataset-library").value; });
  byId("deep-validation-action").addEventListener("click", toggleDeepValidation);
  for (const id of ["training-policy", "training-batch", "training-preset", "training-resume", "training-output-name"]) byId(id).addEventListener("change", trainingChanged);
  byId("training-action").addEventListener("click", toggleTraining);
  byId("training-output-open").addEventListener("click", openTrainingOutput);
  byId("trained-run").addEventListener("change", selectTrainedRun);
  byId("checkpoint-search-open").addEventListener("click", openCheckpointDialog);
  byId("checkpoint-search-cancel").addEventListener("click", closeCheckpointDialog);
  byId("checkpoint-select-path").addEventListener("click", selectCheckpointPath);
  byId("policy-action").addEventListener("click", togglePolicy);
  byId("policy-pose").addEventListener("click", moveToDatasetPose);
  byId("health-refresh").addEventListener("click", () => runHealthAction("refresh"));
  byId("health-repair").addEventListener("click", () => runHealthAction("repair"));
  byId("health-certificates").addEventListener("click", () => runHealthAction("certificates"));
  byId("calibration-import").addEventListener("click", () => byId("calibration-file").click());
  byId("calibration-file").addEventListener("change", () => importCalibration(byId("calibration-file").files[0]));
  byId("calibration-export").addEventListener("click", exportCalibration);
  byId("calibration-delete").addEventListener("click", deleteCalibration);
  byId("copy-remote-link").addEventListener("click", copyRemoteLink);
  byId("copy-webxr-link").addEventListener("click", copyWebXrLink);
  byId("restart-program").addEventListener("click", () => runLauncherAction("restart"));
  byId("exit-program").addEventListener("click", () => runLauncherAction("exit"));
  for (const [tabId, panelId] of [["control-tab", "control-panel"], ["training-tab", "training-panel"]]) {
    byId(tabId).addEventListener("click", () => {
      for (const [otherTab, otherPanel] of [["control-tab", "control-panel"], ["training-tab", "training-panel"]]) {
        const active = otherTab === tabId;
        byId(otherTab).classList.toggle("active", active);
        byId(otherTab).setAttribute("aria-selected", String(active));
        byId(otherPanel).hidden = !active;
      }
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
})();
