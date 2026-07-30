(() => {
  "use strict";
  const POLL_MS = 2500;
  const MAX_BACKOFF_MS = 30000;
  const MAX_VISIBLE_LOGS = 250;
  const state = { instanceId: null, revision: -1, cursor: 0, logs: [], retryMs: POLL_MS, timer: null, pendingAction: null, serverStartBlocked: false, serverStatus: "unknown", cameraProfileDirty: false, cameraProfilePending: false };
  const byId = (id) => document.getElementById(id);
  const text = (value) => value === null || value === undefined || value === "" ? "—" : String(value);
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
  function renderSnapshot(snapshot) {
    const isNewInstance = state.instanceId && state.instanceId !== snapshot.supervisor_instance_id;
    if (isNewInstance || (state.instanceId === snapshot.supervisor_instance_id && snapshot.revision < state.revision)) { state.cursor = 0; state.logs = []; byId("log-output").textContent = ""; }
    state.instanceId = snapshot.supervisor_instance_id; state.revision = snapshot.revision;
    byId("instance-id").textContent = text(snapshot.supervisor_instance_id); byId("revision").textContent = text(snapshot.revision); byId("generated-at").textContent = formatTime(snapshot.generated_at);
    operation("supervisor", { status: "running", rows: [["Schema", snapshot.schema_version], ["Snapshot", formatTime(snapshot.generated_at)]] });
    const interlocks = snapshot.interlocks || [];
    state.serverStartBlocked = interlocks.some((item) => (item.blocked_commands || []).includes("server.start"));
    const server = snapshot.server || {}; state.serverStatus = server.status || "unknown"; operation("server", { status: server.status, rows: [["Ready", server.ready], ["Started", formatTime(server.started_at)], ["Stopped", formatTime(server.stopped_at)], ["Last exit", server.last_exit_code], ["Last error", server.last_error_code], ["Restart pending", server.restart_pending]] }); renderServerAction(server.status);
    const robot = snapshot.robot || {}; operation("robot", { status: robot.status, rows: [["Operation", robot.active_operation], ["Backend session", robot.backend_session_id]] });
    const recording = snapshot.recording || {}; operation("recording", { status: recording.status, rows: [["Dataset", recording.dataset_id], ["Episode", recording.episode_index]] });
    const dataset = snapshot.dataset || {}; operation("dataset", { status: dataset.status, rows: [["Identity", dataset.identity || dataset.name], ["Exists", dataset.exists], ["Fresh target", dataset.fresh_target_required]] });
    const validation = snapshot.validation || {}; operation("validation", { status: validation.status, rows: [["Mode", validation.mode], ["Progress", progressText(validation.progress)], ["Summary", validation.summary]] });
    const training = snapshot.training || {}; operation("training", { status: training.status, rows: [["Run", training.run_id], ["Policy", training.policy_type], ["Progress", progressText(training.progress)]] });
    const checkpoint = snapshot.checkpoint || {}; operation("checkpoint", { status: checkpoint.status, rows: [["Selection", checkpoint.selection], ["Dataset", checkpoint.associated_dataset_id], ["Compatibility", checkpoint.compatibility]] });
    const policy = snapshot.policy || {}; operation("policy", { status: policy.status, rows: [["Phase", policy.phase], ["Sequence", policy.sequence], ["Stop reason", policy.stop_reason]] });
    renderCameraProfile(snapshot.settings?.desired?.camera_profile || {}, server.status);
    renderCameras(snapshot.cameras || []); renderInterlocks(interlocks);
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
    resolution.disabled = !serverStopped || state.cameraProfilePending;
    fps.disabled = !serverStopped || state.cameraProfilePending;
    apply.disabled = !serverStopped || !state.cameraProfileDirty || state.cameraProfilePending;
    byId("camera-profile-summary").textContent = profile.resolution && profile.fps ? `Selected: ${profile.resolution} @ ${profile.fps} FPS` : "Camera profile unavailable";
    if (!serverStopped && !state.cameraProfilePending) byId("camera-profile-status").textContent = "Stop the server before changing the camera profile.";
    else if (!state.cameraProfileDirty && !state.cameraProfilePending) byId("camera-profile-status").textContent = "Changes apply on the next server launch.";
  }
  function renderCameras(cameras) { const body = byId("camera-list"); body.replaceChildren(); byId("cameras-status").hidden = cameras.length > 0; for (const camera of cameras) { const row = document.createElement("tr"); const profile = camera.active || camera.desired || {}; [camera.role || camera.name, camera.process_status || camera.status, camera.health_status, `${text(profile.width)} × ${text(profile.height)} @ ${text(profile.fps)}`, camera.capture_fps].forEach((value) => { const cell = document.createElement("td"); cell.textContent = text(value); row.append(cell); }); body.append(row); } }
  function renderInterlocks(interlocks) { const list = byId("interlock-list"); list.replaceChildren(); byId("interlocks-status").hidden = interlocks.length > 0; for (const item of interlocks) { const row = document.createElement("li"); row.textContent = `${text(item.severity)}: ${text(item.reason)} (${text(item.code)})`; list.append(row); } }
  function renderLogs(payload) { if (payload.resync_required || payload.truncated) { state.logs = []; state.cursor = 0; } for (const entry of payload.entries || []) { state.logs.push(text(entry.line)); state.cursor = Math.max(state.cursor, Number(entry.cursor) || 0); } state.logs = state.logs.slice(-MAX_VISIBLE_LOGS); byId("log-output").textContent = state.logs.join("\n"); byId("logs-status").textContent = payload.resync_required ? "Log history was truncated; resynchronized." : `${state.logs.length} visible lines`; }
  async function getJson(path) { const response = await fetch(path, { cache: "no-store", credentials: "same-origin" }); if (!response.ok) throw new Error(`Request failed (${response.status})`); return response.json(); }
  async function postCommand(path, payload, stillApplicable) {
    for (let attempt = 0; attempt < 2; attempt += 1) {
      const issued = new Date();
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
      if (!response.ok) throw new Error(result.error?.message || result.message || reasonCode || `Request failed (${response.status})`);
      return result;
    }
    throw new Error("Command could not be applied.");
  }
  function renderServerAction(serverStatus) {
    const button = byId("server-action");
    const running = serverStatus === "running";
    if (
      (state.pendingAction === "start" && ["starting", "running"].includes(serverStatus)) ||
      (state.pendingAction === "stop" && ["stopping", "idle"].includes(serverStatus))
    ) state.pendingAction = null;
    const available = running || (["idle", "failed", "succeeded", "cancelled"].includes(serverStatus) && !state.serverStartBlocked);
    button.disabled = !available || state.pendingAction !== null;
    button.dataset.action = running ? "stop" : "start";
    button.textContent = state.pendingAction ? "Command pending..." : (available ? (running ? "Stop Server" : "Start Server") : "Server unavailable");
  }
  async function sendServerCommand() {
    const button = byId("server-action");
    const action = button.dataset.action;
    if (!["start", "stop"].includes(action) || button.disabled) return;
    state.pendingAction = action;
    button.disabled = true;
    byId("server-action-status").textContent = `${action === "start" ? "Starting" : "Stopping"} server...`;
    try {
      await postCommand(`/api/v1/server/${action}`, {}, (snapshot) => {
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
      button.disabled = false;
    }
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
    state.cameraProfilePending = true;
    renderCameraProfile({ ...payload, resolution_options: CAMERA_OPTIONS("camera-resolution"), fps_options: CAMERA_OPTIONS("camera-fps").map(Number) }, state.serverStatus);
    byId("camera-profile-status").textContent = "Saving camera profile...";
    try {
      await postCommand("/api/v1/cameras/profile", payload, (snapshot) => ["idle", "failed", "succeeded", "cancelled"].includes(snapshot.server?.status));
      state.cameraProfileDirty = false;
      byId("camera-profile-status").textContent = "Camera profile saved for the next server launch.";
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
  async function refresh() { try { const snapshot = await getJson("/api/v1/snapshot"); renderSnapshot(snapshot); const logs = await getJson(`/api/v1/logs?after=${encodeURIComponent(state.cursor)}&limit=100`); renderLogs(logs); byId("connection-status").textContent = "Connected — monitoring and controls available"; state.retryMs = POLL_MS; } catch (error) { byId("connection-status").textContent = `Supervisor unavailable; retrying. ${error.message}`; status("supervisor", "unavailable"); const button = byId("server-action"); button.disabled = true; button.textContent = "Supervisor unavailable"; byId("camera-resolution").disabled = true; byId("camera-fps").disabled = true; byId("camera-profile-apply").disabled = true; state.retryMs = Math.min(state.retryMs * 2, MAX_BACKOFF_MS); } finally { window.clearTimeout(state.timer); state.timer = window.setTimeout(refresh, state.retryMs); } }
  byId("server-action").addEventListener("click", sendServerCommand);
  byId("camera-resolution").addEventListener("change", cameraProfileChanged);
  byId("camera-fps").addEventListener("change", cameraProfileChanged);
  byId("camera-profile-apply").addEventListener("click", saveCameraProfile);
  refresh();
})();
