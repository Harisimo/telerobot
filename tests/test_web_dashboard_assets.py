from pathlib import Path
import unittest


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DASHBOARD = PROJECT_ROOT / "launcher" / "web_dashboard"
SCRIPT_FILES = ("dashboard_core.js", "dashboard_view.js", "app.js", "edit_guard.js")


def _dashboard_script() -> str:
    return "\n".join(
        (DASHBOARD / name).read_text(encoding="utf-8") for name in SCRIPT_FILES
    )


class WebDashboardAssetTests(unittest.TestCase):
    def test_fusion_dialog_element_ids_are_unique(self):
        from html.parser import HTMLParser
        identifiers = []
        class Parser(HTMLParser):
            def handle_starttag(self, tag, attrs):
                identifiers.extend(value for name, value in attrs if name == "id")
        html = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        Parser().feed(html[html.index('<dialog id="dataset-choose-dialog"'):].split('</dialog>', 1)[0])
        self.assertEqual(len(identifiers), len(set(identifiers)))

    def test_dataset_and_fusion_actions_have_responsive_layout_contract(self):
        index = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        styles = (DASHBOARD / "styles.css").read_text(encoding="utf-8")
        path_index = index.index('<div class="dataset-path-row">')
        action_index = index.index('<div class="button-row dataset-actions">', path_index)
        path_end = index.index('</div>', path_index)
        self.assertGreater(action_index, path_end)
        self.assertIn('class="dialog-actions fusion-actions dataset-dialog-footer"', index)
        self.assertIn('.fusion-actions button { flex: 0 0 auto; width: auto; }', styles)
        self.assertIn('.dialog-actions.fusion-actions { display: flex;', styles)
        self.assertIn('.dialog-actions.fusion-actions button { width: auto; }', styles)

    def test_fusion_reuses_explorer_and_reconciles_operation_identity(self):
        script = _dashboard_script()
        index = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        for control in ("dataset-fusion-open", "fusion-back", "fusion-mode"):
            self.assertIn(f'id="{control}"', index)
        self.assertIn('snapshot.operation_id !== state.fusion.ownedOperation', script)
        self.assertIn('snapshot.result?.output_path', script)
        self.assertIn('snapshot.result?.compatible === true', script)
        self.assertIn('byId("fusion-source-list").hidden = !choosing', script)
        self.assertIn('checkbox.type = "checkbox"', script)

    def test_fusion_review_key_resets_with_sources_and_fuse_requires_a_fresh_match(self):
        # U1: every path that mutates the chosen sources must also drop the
        # stale reviewKey, and the fuse trigger re-checks the key computed
        # from the CURRENT sources so an unreviewed set can never be fused.
        script = _dashboard_script()
        self.assertIn("function renderFusionSourceOptions()", script)
        self.assertIn('checkbox.type = "checkbox";', script)
        self.assertIn('checkbox.checked = state.fusion.sources.some', script)
        self.assertIn('state.fusion.reviewKey = "";', script)
        self.assertIn('state.fusion.sources = state.fusion.sources.filter', script)
        self.assertIn(
            'state.fusion.reviewKey !== fusionSourcesKey(sources)',
            script,
        )
        self.assertIn(
            'state.fusion.reviewKey !== fusionSourcesKey(selected)',
            script,
        )

    def test_fusion_wizard_only_transitions_for_its_own_operation_id(self):
        # U2 (round 2 corrected): the client MINTS one operation id per
        # submission (crypto.randomUUID) and threads it both as the command id
        # -- so the host's queue-admission response the browser reads carries it
        # -- and inside the payload, so the fusion controller uses it as the
        # snapshot identity. Stage transitions, the fuse trigger, and Cancel all
        # key off that owned id, so a foreign in-flight operation can never
        # hijack the tab. FIX 2 (review round 2): a foreign op now gates only
        # Fuse; Check stays retryable and the poll restores the stage with a
        # visible busy line and auto-recovers, so a rejected Check is never a
        # silent dead-end and a mismatched review adoption is surfaced.
        script = _dashboard_script()
        # Client-minted id threaded end to end on the submission side.
        self.assertIn("const operationId = crypto.randomUUID();", script)
        self.assertIn("operation_id: operationId", script)
        self.assertIn("command_id: operationId || crypto.randomUUID()", script)
        self.assertIn('state.fusion.ownedOperation = String(response?.operation_id || "");', script)
        self.assertIn(
            'if (!snapshot || !state.fusion.ownedOperation || snapshot.operation_id !== state.fusion.ownedOperation) {',
            script,
        )
        self.assertIn(
            '["reviewing", "running"].includes(state.fusion.stage)',
            script,
        )
        self.assertNotIn(
            '["reviewing", "running"].includes(state.fusion.stage) || ["reviewing", "running"].includes(snapshot?.status)',
            script,
        )
        self.assertIn("snapshot?.operation_id !== state.fusion.ownedOperation", script)
        self.assertIn("const snapshot = state.fusionSnapshot;", script)
        # FIX 2(a): Check stays retryable while a foreign op runs -- the busy
        # gate is removed from the review button, and the foreign branch
        # recovers the stage with a visible busy line and auto-clears.
        self.assertIn(
            'byId("fusion-review").disabled = selected.length < 2 || state.fusion.stage === "reviewing";',
            script,
        )
        self.assertIn('state.fusion.stage = state.fusion.review ? "review" : "selection";', script)
        self.assertIn("another fusion operation is running", script)
        self.assertIn("state.fusion.busyNotice && !controllerLive", script)
        # FIX 2(b): a compatible review for a different source set is surfaced,
        # never swallowed by a silent return.
        self.assertIn("Review was for a different source set", script)
        # Fuse keeps the busy gate and Cancel is scoped by the owned id.
        self.assertIn(
            'startButton.disabled = !review || state.fusion.reviewKey !== fusionSourcesKey(selected) || fusionControllerBusy();',
            script,
        )
        self.assertIn(
            'postCommand("/api/v1/datasets/fusion/cancel", { operation_id: expected }',
            script,
        )

    def test_fusion_waits_for_owner_snapshot_after_queue_admission(self):
        script = _dashboard_script()
        self.assertIn("const FUSION_OPERATION_ADOPTION_MS = 8000;", script)
        self.assertIn(
            "state.fusion.operationDeadline = Date.now() + FUSION_OPERATION_ADOPTION_MS;",
            script,
        )
        self.assertIn(
            "snapshot.operation_id !== state.fusion.ownedOperation",
            script,
        )
        self.assertIn(
            "if (Date.now() < state.fusion.operationDeadline) return;",
            script,
        )
        self.assertIn("state.fusion.operationDeadline = 0;", script)

    def test_fusion_name_errors_are_visible_before_and_after_submission(self):
        script = _dashboard_script()
        self.assertIn(
            'const safeName = /^[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?$/.test(name) && !name.includes("..");',
            script,
        )
        self.assertIn("Spaces and folder characters are not allowed.", script)
        self.assertIn('byId("fusion-name").focus();', script)
        self.assertIn('byId("dataset-dialog-status").textContent = message;', script)
        self.assertLess(
            script.index('renderFusionUi(null);\n    const message = `Fusion rejected:'),
            script.index('byId("fusion-review-status").textContent = message;', script.index('renderFusionUi(null);\n    const message = `Fusion rejected:')),
        )

    def test_fusion_start_has_immediate_visible_progress(self):
        script = _dashboard_script()
        index = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        self.assertIn('startButton.textContent = state.fusion.stage === "running"', script)
        self.assertIn('"Fusing and validating…"', script)
        self.assertIn(
            "Fusion started. Large datasets can take a few minutes; TeLeRobot will select and validate the result automatically.",
            script,
        )
        self.assertIn('id="fusion-progress"', index)
        self.assertIn('progressValues = { queued: 2, inspecting_sources: 15, merging: 55, validating: 85, publishing: 95 }', script)

    def test_fusion_terminal_failures_map_known_reason_codes_to_friendly_text(self):
        # NIT (review round 3): conflict rejections land in the terminal fusion
        # snapshot as raw reason codes (validation_active,
        # server_must_be_stopped). The wizard now renders them through the
        # shared friendlyError/FRIENDLY_ERRORS table, and because friendlyError
        # returns "" for unknown codes the raw string still falls back through
        # unchanged — unexpected failures are never hidden.
        script = _dashboard_script()
        self.assertIn(
            "const failureText = friendlyError(snapshot.error) || snapshot.error",
            script,
        )
        self.assertIn('byId("fusion-review-status").textContent = failureText;', script)
        self.assertIn('byId("dataset-dialog-status").textContent = failureText;', script)
        # The codes a polled rejection can carry must exist in the table.
        for reason_code in ("validation_active", "server_must_be_stopped"):
            self.assertIn(f'{reason_code}: "', script)

    def test_training_and_deep_validation_reflect_an_active_fusion(self):
        # FIX 3 (reviewer F3): while a fusion owns the shared volumes the queue
        # would 202-admit a training / deep-validation start and the owner loop
        # would reject it with dataset_fusion_active while the status stays
        # "idle", latching the controls until a reload. The view now derives a
        # fusionBusy signal from the polled fusion snapshot, gates the *start*
        # actions on it (never a live cancel), mirrors the honest refusal on the
        # submit path, and expires the training pending latch on a bounded
        # window instead of a new timer.
        script = _dashboard_script()
        # The fusion-busy signal is derived from the polled desired.dataset_fusion
        # and threaded into both the library and training renderers.
        self.assertIn(
            'const fusionBusy = ["reviewing", "running"].includes((desired.dataset_fusion || {}).status);',
            script,
        )
        self.assertIn(
            "renderDatasetLibrary(desired.dataset_library || [], dataset, validation, server.status, fusionBusy, snapshot.revision)",
            script,
        )
        self.assertIn(
            "renderTraining(desired.training_config || {}, training, validation, desired.policy_addons || {}, fusionBusy)",
            script,
        )
        # Deep-validation start is gated while a live deep validation stays
        # cancellable; the Train start is gated only when not already running.
        self.assertIn("const deepStartBlocked = fusionBusy && !deepActive;", script)
        self.assertIn("const trainStartBlockedByFusion = fusionBusy && !running;", script)
        # The submit path pre-checks the polled snapshot so the refusal is
        # honest instead of a silently no-op 202.
        self.assertIn(
            '["reviewing", "running"].includes(state.fusionSnapshot?.status)',
            script,
        )
        # The training pending latch is stamped and expires on the existing
        # bounded 20s render-poll pattern (no new timer).
        self.assertIn("state.trainingPendingAt = Date.now();", script)
        self.assertIn("Date.now() - state.trainingPendingAt > 20000", script)

    def test_dashboard_assets_are_present_and_locally_linked(self):
        index = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        self.assertIn('href="styles.css"', index)
        self.assertIn('type="module" src="app.js"', index)
        for name in ("styles.css", *SCRIPT_FILES):
            self.assertTrue((DASHBOARD / name).is_file())

    def test_dashboard_modules_do_not_use_legacy_octal_escapes(self):
        # JavaScript modules always run in strict mode. Escapes such as \1 are
        # syntax errors in browsers and prevent the first dashboard refresh.
        self.assertNotRegex(_dashboard_script(), r"(?<!\\)\\[0-7]")

    def test_dashboard_public_policy_fields_do_not_trigger_secret_filtering(self):
        script = _dashboard_script()
        self.assertIn("policy_addons", script)
        self.assertIn("addon_family", script)
        self.assertNotIn("policy_environments", script)
        self.assertNotIn("environment_family", script)

    def test_dashboard_has_consistent_product_copy_and_responsive_accessibility(self):
        index = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        script = _dashboard_script()
        styles = (DASHBOARD / "styles.css").read_text(encoding="utf-8")
        self.assertIn("TeLeRobot Control Center", index)
        self.assertIn("Activity Log", index)
        self.assertIn("FRIENDLY_ERRORS", script)
        self.assertIn("setConnectionStatus", script)
        self.assertIn(":focus-visible", styles)
        self.assertIn("prefers-reduced-motion", styles)
        self.assertIn("max-width: 430px", styles)

    def test_resume_checkbox_is_backend_gated_by_dataset_checkpoint_availability(self):
        script = _dashboard_script()
        self.assertIn("!config.resume_available", script)
        self.assertIn(": false;", script)
        index = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="training-checkpoint-interval"', index)
        self.assertIn('checkpoint_interval:', script)
        self.assertIn("trainingResumeWarning", script)

    def test_training_config_pending_state_preserves_interval_and_other_fields(self):
        script = _dashboard_script()
        self.assertIn("state.trainingPendingValues = { ...payload }", script)
        self.assertIn('valueFor("checkpoint_interval"', script)
        self.assertIn('valueFor("output_name"', script)
        self.assertIn("Object.keys(pending).every", script)
        self.assertIn("state.trainingPendingValues = readTrainingValues()", script)
        self.assertIn("Object.keys(payload).some", script)
        self.assertIn('state.trainingEditingField = event.target.id', script)
        self.assertIn("function setTrainingInputValue(id, value)", script)
        self.assertIn('setTrainingInputValue("training-output-name"', script)
        self.assertIn('for (const id of ["training-checkpoint-interval", "training-output-name", "training-custom-steps"])', script)

    def test_deep_validation_text_refresh_preserves_active_selection(self):
        script = _dashboard_script()
        self.assertIn("const setText = (target, value)", script)
        self.assertIn('setText(byId("dataset-summary")', script)
        self.assertIn('setText(byId("dataset-validation-status")', script)

    def test_dataset_filtering_and_inference_controls_are_capability_driven(self):
        index = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        script = _dashboard_script()
        for control_id in (
            "dataset-filter", "dataset-sort", "policy-task-instruction",
            "policy-action-smoothing", "policy-advanced", "ai-live-telemetry",
        ):
            self.assertIn(f'id="{control_id}"', index)
        self.assertIn("renderDatasetOptions", script)
        self.assertIn("config.requires_task", script)
        self.assertIn("config.action_smoothing_options", script)
        self.assertIn('postCommand("/api/v1/policy/config"', script)
        self.assertNotIn("Inference Device", index)
        self.assertNotIn("Precision", index)

    def test_policy_start_requires_the_backend_and_a_valid_checkpoint(self):
        script = _dashboard_script()
        self.assertIn('!server.ready || checkpoint.status !== "valid"', script)
        self.assertNotIn('checkpoint.status !== "succeeded"', script)

    def test_policy_evaluation_panel_is_semantic_full_width_grid_item(self):
        index = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        styles = (DASHBOARD / "styles.css").read_text(encoding="utf-8")
        self.assertIn('class="panel policy-evaluation-panel"', index)
        self.assertIn(".policy-evaluation-panel { grid-column: 1 / -1; }", styles)
        self.assertNotIn("nth-child", styles)

    def test_dashboard_uses_plain_lan_access_without_browser_storage(self):
        script = _dashboard_script()
        for forbidden in ("innerHTML", "localStorage", "sessionStorage", "http://", "https://"):
            self.assertNotIn(forbidden, script)
        self.assertNotIn("X-Telerobot-Supervisor-Token", script)
        self.assertNotIn("/api/v1/session", script)
        self.assertNotIn("#token", script)
        self.assertIn("/api/v1/snapshot", script)
        self.assertIn("/api/v1/webxr-link", script)
        self.assertIn("serverClockOffsetMs", script)
        self.assertIn("Date.parse(snapshot.server_time)", script)
        self.assertIn("Date.now() + state.serverClockOffsetMs", script)
        self.assertIn("/api/v1/logs", script)
        self.assertIn("/api/v1/server/", script)
        self.assertIn("/api/v1/cameras/profile", script)
        self.assertIn("/api/v1/cameras/scan", script)
        self.assertIn("/api/v1/cameras/roles", script)
        self.assertIn("/api/v1/teleop/settings", script)
        self.assertIn("/api/v1/recording/config", script)
        self.assertIn("/api/v1/datasets/select", script)
        self.assertIn("/api/v1/validation/deep/", script)
        self.assertIn("/api/v1/policy/", script)
        self.assertIn("pose_notice_acknowledged", script)
        self.assertIn('method: "POST"', script)

    def test_dashboard_uses_launcher_tabs_without_supervisor_cards(self):
        index = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        self.assertIn(">Control Center<", index)
        self.assertIn(">Training &amp; AI<", index)
        # The Debug-only Testing tab rides the same tablist: hidden until
        # Debug Mode is on, with its panel hidden alongside it.
        self.assertIn(">Testing<", index)
        self.assertRegex(
            index, r'<button[^>]*id="testing-tab"[^>]*role="tab"'
        )
        self.assertRegex(
            index, r'<button[^>]*id="testing-tab"[^>]*\bhidden\b'
        )
        self.assertRegex(
            index, r'<section[^>]*id="testing-panel"[^>]*\bhidden\b'
        )
        self.assertIn('aria-controls="testing-panel"', index)
        self.assertIn('aria-labelledby="testing-tab"', index)
        self.assertIn(">Startup Options<", index)
        self.assertIn(">Dataset Recording<", index)
        self.assertIn(">Dataset Selection &amp; Validation<", index)
        self.assertNotIn('aria-label="Snapshot details"', index)
        self.assertNotIn('aria-label="Supervisor status"', index)
        self.assertIn('aria-live="polite"', index)
        self.assertIn('role="status"', index)

    def test_dashboard_has_bounded_logs_and_stale_instance_handling(self):
        script = _dashboard_script()
        self.assertIn("MAX_VISIBLE_LOGS", script)
        self.assertIn("MAX_VISIBLE_LOGS = 2000", script)
        self.assertIn("supervisor_instance_id", script)
        self.assertIn("snapshot.revision < state.revision", script)

    def test_dashboard_drops_late_refresh_responses(self):
        script = _dashboard_script()
        self.assertIn("refreshGeneration", script)
        self.assertIn("generation === state.refreshGeneration", script)
        self.assertIn("const logs = await getJson", script)
        self.assertIn("if (!current()) return;", script)

    def test_dashboard_log_rendering_avoids_rewrites_and_coalesces_live_telemetry(self):
        script = _dashboard_script()
        # Polling an unchanged API response must leave the <pre> alone, so a
        # user can select and copy older output without the poll clearing it.
        self.assertIn("function replaceLogText", script)
        self.assertIn("if (currentText === nextText) return false", script)
        self.assertIn("textNode.appendData", script)
        self.assertIn("logSelectionOffsets", script)
        self.assertIn("wasAtBottom", script)
        # The rapidly updated loop/camera FPS line occupies one live slot;
        # ordinary camera lifecycle lines remain part of the history.
        self.assertIn("function isLiveTelemetry", script)
        # The client-side classifier must match current ``robot:`` telemetry
        # suffix and the legacy ``loop fps:`` suffix, exactly like the server's
        # live-telemetry recognizer in ``launcher/log_filters.py``. ``⏱ Recording
        # loop`` lines keep the lowercase-only "loop" after the anchor and stay
        # normal history entries.
        self.assertIn(r"loop\s+fps:|actual:|robot:", script)
        from launcher.log_filters import _LIVE_TELEMETRY_LINE

        self.assertIn(r"loop\s+fps:|actual:|robot:", _LIVE_TELEMETRY_LINE.pattern)
        self.assertIn("telemetryKey", script)
        self.assertIn("visibleLogText", script)
        self.assertIn('byId("live-telemetry")', script)
        index = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="live-telemetry"', index)
        self.assertNotIn("visibleLogText(state[linesKey], state[telemetryKey])", script)
        self.assertNotIn('byId(ai ? "ai-log-output" : "log-output").textContent = state[linesKey].join("\\n")', script)

    def test_exit_is_explicit_and_tab_close_is_non_destructive(self):
        index = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        script = _dashboard_script()
        self.assertIn(">Exit TeLeRobot<", index)
        self.assertIn("Closing this tab disconnects only this device", index)
        self.assertIn("shutdownRequested", script)
        self.assertIn("for every connected device", script)
        self.assertNotIn("beforeunload", script)
        self.assertNotIn("pagehide", script)

    def test_dashboard_can_copy_the_public_webxr_link(self):
        index = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        script = _dashboard_script()
        self.assertIn('id="webxr-copy-address"', index)
        self.assertIn('id="dashboard-copy-address"', index)
        self.assertIn('id="webxr-go-page"', index)
        self.assertIn('id="dashboard-go-page"', index)
        self.assertNotIn('id="copy-webxr-link"', index)
        self.assertNotIn('id="copy-remote-link"', index)
        self.assertNotIn("Open WebXR", index)
        self.assertNotIn("Open dashboard", index)
        self.assertIn("copyWebXrLink", script)
        self.assertIn("goToConnectionPage", script)
        self.assertIn("/api/v1/webxr-link", script)

    def test_dashboard_has_local_qr_handoff_without_redundant_connection_help(self):
        index = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        script = _dashboard_script()
        styles = (DASHBOARD / "styles.css").read_text(encoding="utf-8")
        for element_id in (
            "dashboard-connect-card", "dashboard-qr", "dashboard-url",
            "dashboard-copy-address", "dashboard-go-page",
            "webxr-connect-card", "webxr-qr", "webxr-url",
            "webxr-copy-address", "webxr-go-page",
            "connection-guide-status", "health-refresh", "health-repair",
            "health-certificates",
        ):
            self.assertIn(f'id="{element_id}"', index)
        self.assertIn("/api/v1/qr/dashboard.svg", script)
        self.assertIn("/api/v1/qr/webxr.svg", script)
        self.assertNotIn("Dashboard: Connected", index)
        self.assertNotIn("renderConnectionReadiness", script)
        self.assertNotIn('class="connection-help"', index)
        self.assertNotIn("Keep the laptop and headset on the same non-guest Wi-Fi.", index)
        self.assertIn(">System Health and Repair<", index)
        self.assertIn("Check setup, certificates, calibration, WSL, firewall, and USB here.", index)
        self.assertIn(".qr-grid", styles)

    def test_health_repair_wording_matches_its_bounded_operation(self):
        index = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        script = _dashboard_script()
        self.assertIn("Repair Project Link", index)
        self.assertIn("run Setup_TeLeRobot.bat for missing Windows packages", index)
        self.assertIn("See Last maintenance in the status list", script)

    def test_dashboard_keeps_runtime_quality_in_logs_instead_of_duplicate_panels(self):
        index = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        script = _dashboard_script()
        styles = (DASHBOARD / "styles.css").read_text(encoding="utf-8")
        self.assertNotIn("Live Session Quality", index)
        self.assertNotIn("Dashboard: Connected", index)
        self.assertNotIn("renderRuntimeTelemetry", script)
        self.assertNotIn(".quality-grid", styles)
        self.assertIn('id="live-telemetry"', index)
        self.assertIn('setConnectionStatus("", "connected")', script)

    def test_dashboard_clears_live_telemetry_when_the_server_stops(self):
        script = _dashboard_script()
        # The previous session's last sample must not survive into the idle
        # view: the running/stopping -> stopped transition resets the slot.
        self.assertIn("const previousServerStatus = state.serverStatus", script)
        self.assertIn(
            'if (["running", "stopping"].includes(previousServerStatus) '
            "&& serverIsStopped(state.serverStatus)) state.logTelemetry = \"\";",
            script,
        )
        self.assertIn(
            'setTextIfChanged(byId("live-telemetry"), state.logTelemetry || '
            '"Live telemetry: waiting for server");',
            script,
        )

    def test_dashboard_recovers_once_from_a_stale_command_revision(self):
        script = _dashboard_script()
        self.assertIn('reasonCode === "stale_revision"', script)
        self.assertIn("attempt < 2", script)
        self.assertIn('getJson("/api/v1/snapshot")', script)
        self.assertIn("stillApplicable", script)

    def test_start_button_ignores_an_intervening_idle_snapshot_but_recovers_from_failure(self):
        script = _dashboard_script()
        self.assertIn("const hasNewStartError", script)
        self.assertNotIn("START_TRANSITION_TIMEOUT_MS", script)
        self.assertNotIn("startTimedOut", script)
        self.assertIn("state.pendingStartErrorCode = state.serverLastErrorCode", script)
        self.assertIn("state.pendingStartRevision = state.revision", script)
        self.assertIn("state.revision > state.pendingStartRevision", script)
        self.assertIn('serverStatus === "failed" || hasNewStartError', script)
        self.assertIn('state.pendingAction === "start" && serverStatus === "running"', script)
        self.assertIn('state.pendingAction === "stop" && serverStatus === "idle"', script)
        self.assertNotIn('state.pendingAction === "start" && !["starting", "running"].includes(serverStatus)', script)
        self.assertIn('"Start Server"', script)
        self.assertIn('button.textContent = action === "start" ? "Starting Server…"', script)
        self.assertIn("const starting = serverStatus === \"starting\"", script)
        self.assertIn("const stoppingOrLive = running || starting || stopping", script)
        self.assertIn("function renderStartupProgress", script)
        self.assertIn("You can stop safely at any time", script)
        self.assertIn("press Start Server to retry", script)
        self.assertIn('button.dataset.action = stoppingOrLive ? "stop" : "start"', script)

    def test_control_center_has_only_launcher_owned_system_toggle_controls(self):
        index = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        script = _dashboard_script()
        for control in ("dummy-mode", "no-cameras-mode", "debug-logs"):
            self.assertIn(f'id="{control}"', index)
        self.assertIn("/api/v1/launcher/toggles", script)
        self.assertRegex(
            index,
            r'<label class="check"><input id="debug-logs"[^>]*> Debug Mode</label>',
        )

    def test_dashboard_formats_structured_progress_and_connection_loss(self):
        script = _dashboard_script()
        self.assertIn("progressText(training.progress)", script)
        self.assertNotIn("[object Object]", script)
        self.assertIn('status("supervisor", "unavailable")', script)
        self.assertIn('setConnectionStatus("", "connected")', script)
        self.assertIn("TeLeRobot is temporarily unavailable. Reconnecting…", script)
        for lifecycle_field in (
            "server.started_at",
            "server.stopped_at",
            "server.last_exit_code",
            "server.last_error_code",
        ):
            self.assertIn(lifecycle_field, script)

    def test_dashboard_exposes_stopped_server_camera_profile_controls(self):
        index = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        script = _dashboard_script()
        for element_id in (
            "camera-resolution",
            "camera-fps",
            "camera-profile-apply",
            "camera-profile-status",
        ):
            self.assertIn(f'id="{element_id}"', index)
        self.assertIn("serverStopped", script)
        self.assertIn("state.cameraProfileDirty", script)

    def test_dashboard_feature_gates_headless_unsupported_controls(self):
        script = _dashboard_script()
        self.assertIn("function applyCapabilities", script)
        self.assertIn("desired.capabilities", script)
        self.assertIn('supportsCommand("launcher.exit")', script)
        self.assertIn('supportsCommand("launcher.restart")', script)
        self.assertIn('supportsCommand("server.reset_pose")', script)
        self.assertIn('supportsCommand("training.start")', script)
        self.assertIn('supportsCommand("policy.start")', script)
        self.assertIn('supportsCommand("calibration.import")', script)
        self.assertIn('supportsCommand("health.refresh")', script)
        self.assertIn('supportsRead("webxr-link")', script)
        self.assertIn("state.capabilities = null", script)
        self.assertIn("Stop TeLeRobot from the laptop", script)

    def test_headless_profile_and_teleop_controls_do_not_claim_live_support(self):
        script = _dashboard_script()
        self.assertIn('supportsCommand("camera.profile.restart")', script)
        self.assertIn('supportsFeature("teleop_live")', script)
        self.assertIn("Stop the server before changing the camera profile", script)
        self.assertIn("Stop the server before changing teleoperation settings", script)

    def test_dashboard_exposes_camera_roles_and_live_teleop_controls(self):
        index = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        script = _dashboard_script()
        for element_id in (
            "camera-scan",
            "camera-role-list",
            "camera-roles-apply",
            "teleop-workspace-scale",
            "teleop-gripper-trigger",
            "teleop-motion-smoothing",
            "teleop-gripper-speed",
            "teleop-frequency",
        ):
            self.assertIn(f'id="{element_id}"', index)
        self.assertIn("Target Robot Control Frequency (Hz):", index)
        self.assertNotIn("Keep this at the configured target (30 Hz)", index)
        self.assertNotIn("Other frequencies can make arm motion or recording cadence unstable", index)
        styles = (DASHBOARD / "styles.css").read_text(encoding="utf-8")
        self.assertIn(".settings-stack .warning-hint { grid-column: 1 / -1; }", styles)
        self.assertEqual(
            index.count("Distinct FPS may fall in low light, so use even room lighting when recording."),
            1,
        )
        camera_profile_pos = index.index('id="camera-profile-status"')
        low_light_pos = index.index("Distinct FPS may fall in low light")
        camera_roles_pos = index.index("Camera Roles")
        self.assertGreater(low_light_pos, camera_profile_pos)
        self.assertLess(low_light_pos, camera_roles_pos)
        self.assertIn("renderCameraRoles", script)
        self.assertIn("renderTeleop", script)
        self.assertIn("window.confirm", script)

    def test_dashboard_guides_an_automatic_camera_assignment_before_launch(self):
        index = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        script = _dashboard_script()
        for element_id in (
            "camera-assignment-dialog",
            "camera-assignment-role-list",
            "camera-assignment-continue",
            "camera-assignment-rescan",
            "camera-assignment-cancel",
        ):
            self.assertIn(f'id="{element_id}"', index)
        self.assertNotIn('id="robot-serial-select"', index)
        self.assertIn("cameraAssignmentWaiting", script)
        self.assertIn("resume_pending", script)
        self.assertIn("workflow_state", script)
        self.assertIn("launch_id", script)
        self.assertIn("/api/v1/cameras/assignment/cancel", script)
        self.assertNotIn("robot-serial-select", script)
        self.assertNotIn("payload.serial_key", script)
        self.assertIn("The robot arm is detected automatically", script)

    def test_camera_assignment_polling_preserves_active_role_controls(self):
        script = _dashboard_script()
        # Camera-role cards are reconciled by identity instead of being
        # recreated on every dashboard snapshot, which keeps native selects
        # open while the user is choosing a role.
        self.assertIn("function createCameraRoleCard", script)
        self.assertIn("function updateCameraRoleCard", script)
        self.assertIn("const existing = new Map", script)
        self.assertNotIn('list.replaceChildren();\n    for (const camera of assignment.candidates || [])', script)

    def test_checkbox_polls_do_not_overwrite_the_first_click(self):
        script = _dashboard_script()
        # Toggles and recording share one edit guard: a stale snapshot that
        # arrives after admission but before the owner applies the command
        # must not revert the click. Training keeps its bespoke pendingValues
        # bridge, so only the two generalized maps are gone.
        self.assertIn("trainingPendingValues", script)
        self.assertNotIn("launcherTogglesPendingValues", script)
        self.assertNotIn("recordingPendingValues", script)
        self.assertIn("createEditGuard", script)
        self.assertIn("submitPanelSave", script)
        self.assertIn("guard.beginSubmit", script)
        self.assertIn("guard.noteSubmitFailed", script)
        self.assertIn('for (const id of LAUNCHER_TOGGLE_IDS) byId(id).disabled = true', script)
        self.assertNotIn('renderLauncherToggles(payload, state.serverStatus)', script)
        self.assertNotIn('renderRecordingConfig(state.recordingLastSnapshot', script)

    def test_panel_edits_share_one_edit_guard_with_revision_confirm(self):
        script = _dashboard_script()
        # ONE delegated listener marks ownership at input time, so typing in
        # a number/text field is owned before the next poll (RACE A).
        self.assertIn("event.isTrusted", script)
        self.assertIn('target.matches("input, select, textarea")', script)
        self.assertIn("guard.noteUserEdit(target)", script)
        # Every protected panel renders through the guard instead of juggling
        # ad-hoc dirty/pending flags for its values.
        self.assertIn("function collectGuardConfirmValues", script)
        self.assertIn("confirmPendingGroup", script)
        self.assertGreaterEqual(script.count("applyServerControl("), 12)
        for pinned in (
            "applyServerControl(input, Boolean(toggles[key]), revision)",
            'applyServerControl(select, settings[key] || "", revision)',
            'applyServerControl(task, config.task_instruction || "", revision)',
            'applyServerControl(select, dataset.path || "", revision)',
        ):
            self.assertIn(pinned, script)
        # Confirmation requires a strictly newer snapshot revision plus a
        # value match against the latest user intent (RACE B).
        self.assertIn("snapshotRevision > group.submitRevision", script)
        self.assertIn("latestUserValue", script)
        # Rejected saves keep the edit: dirty again, never re-rendered away.
        self.assertIn("guard.noteSubmitFailed(controls)", script)
        self.assertIn("armPanelRetrigger", script)

    def test_camera_assignment_continue_closes_after_command_acceptance(self):
        script = _dashboard_script()
        self.assertIn("cameraAssignmentSubmitting", script)
        self.assertIn("if (fromDialog) state.cameraAssignmentSubmitting = true", script)
        self.assertIn("Waiting for the server launch to continue", script)
        # The accepted command closes the modal immediately so native camera
        # startup retries do not trap the user behind an obsolete prompt.
        self.assertIn("state.cameraAssignmentDialogActive && !waiting", script)
        self.assertIn("state.cameraAssignmentClosedLaunchId = launchId", script)
        self.assertIn('const dialog = byId("camera-assignment-dialog")', script)

    def test_camera_assignment_ignores_late_scanning_snapshots_after_resume(self):
        script = _dashboard_script()
        self.assertIn("cameraAssignmentOpenLaunchId", script)
        self.assertIn("cameraAssignmentClosedLaunchId", script)
        self.assertIn("snapshot.revision < state.revision) return", script)
        self.assertIn("launchId !== state.cameraAssignmentClosedLaunchId", script)

    def test_dashboard_refreshes_the_existing_tab_after_program_restart(self):
        script = _dashboard_script()
        self.assertIn("if (isNewInstance)", script)
        self.assertIn("window.location.reload()", script)

    def test_dashboard_exposes_browser_calibration_maintenance(self):
        index = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        script = _dashboard_script()
        for element_id in (
            "calibration-file",
            "calibration-import",
            "calibration-export",
            "calibration-delete",
            "calibration-status",
        ):
            self.assertIn(f'id="{element_id}"', index)
        self.assertIn("/api/v1/calibration/import", script)
        self.assertIn("/api/v1/calibration/export", script)
        self.assertIn("/api/v1/calibration/delete", script)
        self.assertIn("new Blob", script)
        self.assertIn("file.text()", script)

    def test_dashboard_exposes_recording_setup_and_dataset_validation_controls(self):
        index = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        script = _dashboard_script()
        for element_id in (
            "recording-enabled",
            "recording-dataset-name",
            "recording-task-status",
            "recording-push-to-hub",
            "recording-hub-fields",
            "recording-hf-owner",
            "recording-hf-repository",
            "recording-existing-task",
            "recording-new-task",
            "recording-start-no-recording",
            "dataset-library",
            "dataset-select",
            "deep-validation-action",
            "dataset-more-info",
            "dataset-validation-details",
        ):
            self.assertIn(f'id="{element_id}"', index)
        self.assertIn("renderRecordingConfig", script)
        self.assertIn("Push to Hugging Face when recording stops (Optional)", index)
        self.assertIn("renderDatasetLibrary", script)
        self.assertIn('id="dataset-path"', index)
        self.assertIn('id="dataset-choose-open"', index)
        self.assertIn('id="dataset-choose-dialog"', index)
        self.assertIn('id="dataset-summary"', index)
        self.assertIn('id="dataset-more-info"', index)
        self.assertIn('id="dataset-validation-details"', index)
        self.assertIn('id="dataset-validation-status"', index)
        self.assertIn('addEventListener("click", openDatasetDialog)', script)
        self.assertIn("validation.summary", script)
        self.assertIn("details_lines", script)
        self.assertIn("validationDetailsOpen", script)
        self.assertIn("Enable Dataset Recording", index)
        self.assertIn('id="recording-reset-after"', index)
        self.assertIn("Reset arm after episode", index)
        self.assertIn("task_instruction", script)
        self.assertIn("Stored task instruction (read-only)", script)
        # The confirmation checkbox was removed from the recording-start dialog;
        # the dialog instead offers an explicit "Continue Without Recording"
        # action that saves the recording config with recording disabled and
        # then starts the server with the plain (no recording decision) path.
        self.assertNotIn("I confirm this task instruction", index)
        self.assertNotIn("recording-task-confirm", index)
        self.assertNotIn("recording-task-confirm", script)
        self.assertIn('id="recording-start-no-recording"', index)
        self.assertIn("Continue Without Recording", index)
        self.assertIn('byId("recording-start-no-recording").addEventListener("click"', script)
        start = script.index("async function continueWithoutRecording() {")
        handler = script[start:script.index("\n}", start)]
        self.assertIn("enabled: false", handler)
        self.assertIn(
            'await postCommand("/api/v1/recording/config", payload, '
            "(snapshot) => serverIsStopped(snapshot.server?.status));",
            handler,
        )
        self.assertIn("await waitForSnapshot((snapshot) => (", handler)
        self.assertIn(
            "snapshot.settings?.desired?.recording_config?.enabled === false",
            handler,
        )
        self.assertLess(
            handler.index("/api/v1/recording/config"),
            handler.index("await waitForSnapshot"),
        )
        self.assertLess(
            handler.index("await waitForSnapshot"),
            handler.index("sendServerCommand()"),
        )
        self.assertIn("sendServerCommand()", handler)
        self.assertIn('id="training-policy-details"', index)
        self.assertIn("policy_catalog", script)
        self.assertIn("default_batch_size", script)

    def test_all_dashboard_element_ids_are_unique(self):
        from html.parser import HTMLParser
        identifiers = []
        class Parser(HTMLParser):
            def handle_starttag(self, tag, attrs):
                identifiers.extend(value for name, value in attrs if name == "id")
        Parser().feed((DASHBOARD / "index.html").read_text(encoding="utf-8"))
        self.assertEqual(len(identifiers), len(set(identifiers)))

    def test_fusion_and_validation_details_use_structured_renderers(self):
        index = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        script = _dashboard_script()
        self.assertIn('id="fusion-summary" class="fusion-summary"', index)
        self.assertIn('id="dataset-validation-details" class="dataset-details"', index)
        self.assertIn("function renderFusionSummary(sources, review)", script)
        self.assertIn("fusion-source-card", script)
        self.assertIn("function renderValidationDetails(node, model)", script)
        self.assertIn("validation-pose-grid", script)
        self.assertIn("validation-camera-row", script)
        self.assertIn('document.createElement("ol")', script)
        self.assertIn("validation-task-list", script)
        self.assertIn("presentation.details_model", script)
        self.assertNotIn('byId("fusion-summary").textContent = sources.map', script)

    def test_validation_details_keep_useful_camera_metrics_without_status_rows(self):
        index = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        styles = (DASHBOARD / "styles.css").read_text(encoding="utf-8")
        script = _dashboard_script()
        self.assertIn("Decoded distinct FPS", script)
        self.assertIn("post-encoding", script)
        self.assertIn("Exact adjacent duplicates", script)
        self.assertIn("Camera average", script)
        self.assertIn("Average exact adjacent duplicates", script)
        self.assertNotIn('{ label: "Status", value: camera.status }', script)
        self.assertNotIn('label: "Source freshness"', script)
        self.assertNotIn('label: "Camera evidence status"', script)
        self.assertIn("font-family: inherit; font-size: 13px; line-height: 1.4", styles)
        self.assertIn('id="dataset-validation-details" class="dataset-details"', index)

    def test_fusion_provenance_renders_counts_without_repeating_tasks(self):
        script = _dashboard_script()
        styles = (DASHBOARD / "styles.css").read_text(encoding="utf-8")
        self.assertIn("function fusionSourceEpisodeCount(source)", script)
        self.assertIn('"included_episodes", "contributed_episodes", "selected_episodes"', script)
        self.assertIn("validation-fusion-source-count", script)
        self.assertNotIn("(source.tasks || []).forEach((task)", script)
        self.assertIn("display: block; margin-top: 4px", styles)

    def test_dashboard_exposes_advanced_control_paths(self):
        index = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        script = _dashboard_script()
        for element_id in (
            "server-reset-pose",
            "dataset-manual-path",
            "dataset-import-path",
            "checkpoint-search-open",
            "checkpoint-manual-path",
            "checkpoint-select-path",
        ):
            self.assertIn(f'id="{element_id}"', index)
        self.assertIn("/api/v1/server/reset-pose", script)
        self.assertIn("/api/v1/datasets/import-path", script)
        self.assertIn("/api/v1/checkpoints/select-path", script)

    def test_training_policy_dropdown_uses_install_on_demand_contract(self):
        index = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        script = _dashboard_script()
        self.assertIn('id="training-policy-install-dialog"', index)
        self.assertNotIn('id="policy-environments"', index)
        self.assertIn("(Not installed)", script)
        self.assertIn("policy-environments/install", script)
        self.assertIn("trainingPolicyPending", script)
        self.assertIn("trainingPolicyInstallAwaiting", script)
        self.assertIn("spec.type", script)

    def test_training_policy_install_dialog_offers_weights_choice_and_sends_flag(self):
        index = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        styles = (DASHBOARD / "styles.css").read_text(encoding="utf-8")
        script = _dashboard_script()
        # Two positive actions plus Cancel; the old single "Install" text is gone.
        self.assertIn('id="training-policy-install-confirm"', index)
        self.assertIn('id="training-policy-install-confirm-weights"', index)
        self.assertIn("Install dependencies only", index)
        self.assertIn("Install dependencies + weights", index)
        self.assertIn('class="dialog-actions policy-install-actions"', index)
        self.assertIn(".policy-install-actions { display: grid; grid-template-columns: 1fr;", styles)
        self.assertIn(".policy-install-actions button { width: 100%; min-height: 44px;", styles)
        self.assertNotIn("Model weights are not downloaded by this action", index)
        # Copy explains weights are multi-gigabyte and optional, with a lazy fallback.
        self.assertIn("multi-gigabyte", index)
        self.assertIn("shared Hugging Face cache", index)
        self.assertIn("--policy.path", index)
        # Both buttons wire to installTrainingPolicy with the right flag.
        self.assertIn(
            'byId("training-policy-install-confirm").addEventListener("click", () => { void installTrainingPolicy(false); });',
            script,
        )
        self.assertIn(
            'byId("training-policy-install-confirm-weights").addEventListener("click", () => { void installTrainingPolicy(true); });',
            script,
        )
        self.assertIn("download_weights: withWeights", script)

    def test_training_policy_install_dialog_cancels_cleanly(self):
        index = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        script = _dashboard_script()
        self.assertIn('id="training-policy-install-dialog"', index)
        # ESC (cancel) must wire to the same cleanup that the cancel button uses,
        # otherwise trainingPolicyPending stays set until the 20s stale guard fires.
        self.assertIn(
            'addEventListener("cancel", (event) => { event.preventDefault(); closeTrainingPolicyInstallDialog(); })',
            script,
        )

    def test_training_preset_dropdown_scopes_to_general_presets_plus_policy_reference(self):
        script = _dashboard_script()
        # The dashboard scopes the preset dropdown to the general presets plus
        # the reference preset of the currently selected policy, and keeps any
        # legacy stored preset so the selection is never rendered blank.
        self.assertIn("currentPolicyType", script)
        self.assertIn("appendPreset(currentSpec.reference_preset)", script)
        self.assertIn("appendPreset(config.preset)", script)
        self.assertIn("referencePresets = new Set", script)
        self.assertIn("filter((item) => !referencePresets.has(item.value))", script)
        self.assertIn("if (currentSpec?.reference_preset) appendPreset(currentSpec.reference_preset);", script)
        self.assertIn("const renderedPreset = config.preset && presetValues.has(config.preset)", script)
        self.assertIn(": (currentSpec?.reference_preset || \"\");", script)
        # The reference option must be inserted before training-preset.value is
        # assigned, so the assignment cannot fail on a not-yet-scoped snapshot.
        self.assertIn("ensureTrainingPresetOption(selected.reference_preset)", script)
        self.assertIn('querySelector(`option[value="${CSS.escape(value)}"]`)', script)

    def test_training_changed_lets_latest_selection_win_while_pending(self):
        script = _dashboard_script()
        # The old code swallowed a second policy pick while a save was in flight.
        self.assertNotIn("if (state.trainingPending) return;", script)
        # During an in-flight save the complete form is rewritten to the newest
        # values, and one follow-up save reconciles any changed field.
        self.assertIn("state.trainingPendingValues = readTrainingValues();", script)
        self.assertIn("Object.keys(payload).some", script)
        self.assertIn('for (const id of ["training-checkpoint-interval", "training-output-name", "training-custom-steps"])', script)
        self.assertIn('byId(id).addEventListener("input"', script)
        self.assertIn('byId(id).addEventListener("blur"', script)

    def test_training_and_inference_state_rules_are_latched_and_vla_only(self):
        script = _dashboard_script()
        self.assertIn("if (!accepted) state.trainingPending = false", script)
        self.assertIn("state.trainingPending && (running", script)
        self.assertIn('taskRow.hidden = !config.requires_task', script)
        self.assertIn('byId("training-custom-steps-row").hidden = !custom', script)

    def test_all_training_editable_fields_are_protected_while_polling(self):
        script = _dashboard_script()
        self.assertIn('for (const id of ["training-checkpoint-interval", "training-output-name", "training-custom-steps"])', script)
        self.assertIn("function setTrainingInputValue(id, value)", script)
        self.assertIn("state.trainingEditingField !== id", script)
        for field in (
            "training-checkpoint-interval",
            "training-output-name",
            "training-custom-steps",
        ):
            self.assertIn(f'setTrainingInputValue("{field}"', script)

    def test_hidden_attribute_is_enforced_against_display_rules(self):
        # The stylesheet sets display on bare element selectors (e.g. label),
        # which outrank the UA [hidden] rule and would keep hidden rows visible.
        styles = (DASHBOARD / "styles.css").read_text(encoding="utf-8")
        self.assertRegex(styles, r"\[hidden\]\s*\{\s*display\s*:\s*none\s*!important\s*;?\s*\}")

    def test_conditional_rows_are_hidden_by_default_in_markup(self):
        index = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        self.assertRegex(
            index,
            r'<label\s+id="training-custom-steps-row"[^>]*\bhidden\b[^>]*>',
        )
        self.assertRegex(
            index,
            r'<label\s+id="policy-task-row"[^>]*\bhidden\b[^>]*>',
        )

    def test_policy_task_row_visibility_uses_inference_config_from_snapshot(self):
        # requires_task is authored server-side from the checkpoint's policy
        # type and surfaced as desired.inference_config; the view must bind the
        # task row visibility to that config, never the training catalog.
        script = _dashboard_script()
        self.assertRegex(
            script,
            r'renderPolicy\([^)]*desired\.inference_config',
        )
        self.assertIn("taskRow.hidden = !config.requires_task", script)

    def test_e23_status_and_clamp_rows_wrap_without_hiding_or_overlap(self):
        # E2.3 (Parts 5+6, layout/rendering only): long unbroken capture paths
        # in .status-line/.hint and long Custom clamp labels must wrap in place
        # instead of colliding with neighboring controls. Nothing is hidden or
        # truncated: the exact rule pins overflow-wrap with no display,
        # visibility, or text-overflow change, and the render harness in
        # test_gh_diagnostic_capture_ui pins the full path text.
        styles = (DASHBOARD / "styles.css").read_text(encoding="utf-8")
        self.assertIn(
            ".status-line, .hint, .settings-stack label, .settings-stack .clamp-mode-label { overflow-wrap: anywhere; }",
            styles,
        )
        self.assertIn(
            ".settings-stack { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); column-gap: 14px; row-gap: 4px; }",
            styles,
        )
        # Clamp rows are full-width wrapping flex rows: each clamp (button +
        # its Custom row) spans the settings grid and wraps instead of
        # squeezing or overlapping at any viewport width.
        self.assertIn(
            ".clamp-setting { grid-column: 1 / -1; display: flex; flex-wrap: wrap;",
            styles,
        )
        self.assertIn("min-width: 0; max-width: 100%;", styles)
        self.assertIn(
            "@media (max-width: 600px) { .settings-stack { grid-template-columns: 1fr; } }",
            styles,
        )
        # The Custom width contract stays responsive with the clamp lane
        # (pins live in test_b1_joint_clamp and the Part 16 suite below):
        # the narrow-width squeeze is resolved by flex-wrap plus the
        # single-column collapse above, not by hiding.
        self.assertIn(".clamp-custom-row { flex: 1 1 240px; min-width: 0; max-width: 100%;", styles)
        self.assertIn(".clamp-custom-row input { width: min(200px, 100%); max-width: 100%; min-width: 0; }", styles)

    def test_part16_clamp_layout_contract_at_normal_and_narrow_widths(self):
        # Part 16 (structural — no desktop layout engine exists in this
        # repo, so these assertions pin the stylesheet contract plus DOM
        # behavior instead of pixel hit-testing):
        # normal width (two-column settings grid) and narrow width
        # (single-column collapse) share one contract: full-width clamp
        # rows that wrap, never clip, and keep both Custom rows renderable
        # at once with values intact (the DOM half lives in
        # tests/test_clamp_cycle_buttons.py).
        styles = (DASHBOARD / "styles.css").read_text(encoding="utf-8")
        self.assertIn(".clamp-setting { grid-column: 1 / -1;", styles)
        self.assertIn("display: flex; flex-wrap: wrap;", styles)
        self.assertIn(
            ".clamp-setting > label, .clamp-setting > .clamp-mode-label { min-width: 0; max-width: 100%; flex: 1 1 240px; }",
            styles,
        )
        # Select era: the shared clamp <select> lives in .clamp-mode-label,
        # which spans the full clamp lane; the removed .clamp-cycle-button
        # touch-target floor must not come back.
        self.assertIn(
            ".clamp-mode-label { flex: 1 1 100%; }",
            styles,
        )
        self.assertNotIn(".clamp-cycle-button", styles)
        self.assertIn(
            "@media (max-width: 600px) { .settings-stack { grid-template-columns: 1fr; } }",
            styles,
        )
        # Both Custom rows share the same lane rules, so Joint=Custom and
        # EE=Custom render simultaneously without competing for space.
        self.assertEqual(styles.count(".clamp-custom-row {"), 1)
        self.assertIn("width: min(260px, 100%);", styles)

    def test_part16_clamp_rows_never_clip_or_use_fixed_offsets(self):
        # Clamp custom rows must not hide, truncate, or absolutely position
        # their content, and must not be pinned with fixed pixel offsets:
        # the only pixel floor is the cycle-button touch target, which is
        # capped by max-width:100% inside a wrapping flex row.
        styles = (DASHBOARD / "styles.css").read_text(encoding="utf-8")
        clamp_rules = "\n".join(
            line
            for line in styles.splitlines()
            if "clamp" in line.lower()
        )
        self.assertNotIn("overflow: hidden", clamp_rules)
        self.assertNotIn("overflow:hidden", clamp_rules)
        self.assertNotIn("text-overflow", clamp_rules)
        self.assertNotIn("position: absolute", clamp_rules)
        self.assertNotIn("position:absolute", clamp_rules)
        for forbidden in ("margin-left:", "margin-right:", "left:", "top:"):
            self.assertNotIn(forbidden, clamp_rules)
