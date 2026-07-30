(() => {
  "use strict";
  const POLL_MS = 2500;
  const MAX_BACKOFF_MS = 30000;
  const MAX_VISIBLE_LOGS = 250;
  const state = { instanceId: null, revision: -1, cursor: 0, logs: [], retryMs: POLL_MS, timer: null, pendingAction: null, serverStartBlocked: false };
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
    const server = snapshot.server || {}; operation("server", { status: server.status, rows: [["Ready", server.ready], ["Started", formatTime(server.started_at)], ["Stopped", formatTime(server.stopped_at)], ["Last exit", server.last_exit_code], ["Last error", server.last_error_code], ["Restart pending", server.restart_pending]] }); renderServerAction(server.status);
    const robot = snapshot.robot || {}; operation("robot", { status: robot.status, rows: [["Operation", robot.active_operation], ["Backend session", robot.backend_session_id]] });
    const recording = snapshot.recording || {}; operation("recording", { status: recording.status, rows: [["Dataset", recording.dataset_id], ["Episode", recording.episode_index]] });
    const dataset = snapshot.dataset || {}; operation("dataset", { status: dataset.status, rows: [["Identity", dataset.identity || dataset.name], ["Exists", dataset.exists], ["Fresh target", dataset.fresh_target_required]] });
    const validation = snapshot.validation || {}; operation("validation", { status: validation.status, rows: [["Mode", validation.mode], ["Progress", progressText(validation.progress)], ["Summary", validation.summary]] });
    const training = snapshot.training || {}; operation("training", { status: training.status, rows: [["Run", training.run_id], ["Policy", training.policy_type], ["Progress", progressText(training.progress)]] });
    const checkpoint = snapshot.checkpoint || {}; operation("checkpoint", { status: checkpoint.status, rows: [["Selection", checkpoint.selection], ["Dataset", checkpoint.associated_dataset_id], ["Compatibility", checkpoint.compatibility]] });
    const policy = snapshot.policy || {}; operation("policy", { status: policy.status, rows: [["Phase", policy.phase], ["Sequence", policy.sequence], ["Stop reason", policy.stop_reason]] });
    renderCameras(snapshot.cameras || []); renderInterlocks(interlocks);
  }
  function renderCameras(cameras) { const body = byId("camera-list"); body.replaceChildren(); byId("cameras-status").hidden = cameras.length > 0; for (const camera of cameras) { const row = document.createElement("tr"); const profile = camera.active || camera.desired || {}; [camera.role || camera.name, camera.process_status || camera.status, camera.health_status, `${text(profile.width)} × ${text(profile.height)} @ ${text(profile.fps)}`, camera.capture_fps].forEach((value) => { const cell = document.createElement("td"); cell.textContent = text(value); row.append(cell); }); body.append(row); } }
  function renderInterlocks(interlocks) { const list = byId("interlock-list"); list.replaceChildren(); byId("interlocks-status").hidden = interlocks.length > 0; for (const item of interlocks) { const row = document.createElement("li"); row.textContent = `${text(item.severity)}: ${text(item.reason)} (${text(item.code)})`; list.append(row); } }
  function renderLogs(payload) { if (payload.resync_required || payload.truncated) { state.logs = []; state.cursor = 0; } for (const entry of payload.entries || []) { state.logs.push(text(entry.line)); state.cursor = Math.max(state.cursor, Number(entry.cursor) || 0); } state.logs = state.logs.slice(-MAX_VISIBLE_LOGS); byId("log-output").textContent = state.logs.join("\n"); byId("logs-status").textContent = payload.resync_required ? "Log history was truncated; resynchronized." : `${state.logs.length} visible lines`; }
  async function getJson(path) { const response = await fetch(path, { cache: "no-store", credentials: "same-origin" }); if (!response.ok) throw new Error(`Request failed (${response.status})`); return response.json(); }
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
      let accepted = false;
      for (let attempt = 0; attempt < 2 && !accepted; attempt += 1) {
        const issued = new Date();
        const envelope = {
          command_id: crypto.randomUUID(),
          expected_revision: state.revision,
          issued_at: issued.toISOString(),
          expires_at: new Date(issued.valueOf() + 20000).toISOString(),
          payload: {}
        };
        const response = await fetch(`/api/v1/server/${action}`, {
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
          const serverStatus = snapshot.server?.status;
          const stillApplicable = action === "stop"
            ? ["starting", "running"].includes(serverStatus)
            : ["idle", "failed", "succeeded", "cancelled"].includes(serverStatus) && !state.serverStartBlocked;
          if (!stillApplicable) throw new Error("Server state changed; command was not sent.");
          continue;
        }
        if (!response.ok) throw new Error(result.error?.message || result.message || reasonCode || `Request failed (${response.status})`);
        accepted = true;
      }
      byId("server-action-status").textContent = "Command accepted.";
      window.clearTimeout(state.timer);
      state.timer = window.setTimeout(refresh, 150);
    } catch (error) {
      state.pendingAction = null;
      byId("server-action-status").textContent = `Command rejected: ${error.message}`;
      button.disabled = false;
    }
  }
  async function refresh() { try { const snapshot = await getJson("/api/v1/snapshot"); renderSnapshot(snapshot); const logs = await getJson(`/api/v1/logs?after=${encodeURIComponent(state.cursor)}&limit=100`); renderLogs(logs); byId("connection-status").textContent = "Connected — monitoring and server control available"; state.retryMs = POLL_MS; } catch (error) { byId("connection-status").textContent = `Supervisor unavailable; retrying. ${error.message}`; status("supervisor", "unavailable"); const button = byId("server-action"); button.disabled = true; button.textContent = "Supervisor unavailable"; state.retryMs = Math.min(state.retryMs * 2, MAX_BACKOFF_MS); } finally { window.clearTimeout(state.timer); state.timer = window.setTimeout(refresh, state.retryMs); } }
  byId("server-action").addEventListener("click", sendServerCommand);
  refresh();
})();
