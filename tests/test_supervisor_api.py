import json
import re
import shutil
import sys
import tempfile
import threading
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen


PROJECT_ROOT = Path(__file__).resolve().parents[1]

from launcher.supervisor_api import (  # noqa: E402
    MAX_COMMAND_BODY_BYTES,
    MAX_LOG_LIMIT,
    FilteredLogBuffer,
    SupervisorAPIServer,
)
from launcher.supervisor_api import _LoopbackHTTPServer  # noqa: E402
from launcher.supervisor_state import SupervisorStateStore  # noqa: E402
from launcher.dashboard_assets import DASHBOARD_ASSET_MANIFEST  # noqa: E402


class SupervisorAPITests(unittest.TestCase):
    def test_management_listener_does_not_reuse_an_occupied_address(self):
        self.assertFalse(_LoopbackHTTPServer.allow_reuse_address)

    def test_start_rejects_unmanifested_transitive_module_before_binding(self):
        with tempfile.TemporaryDirectory(prefix="dashboard-assets-") as raw:
            asset_dir = Path(raw)
            source_dir = PROJECT_ROOT / "launcher" / "web_dashboard"
            for name in DASHBOARD_ASSET_MANIFEST:
                shutil.copy2(source_dir / name, asset_dir / name)
            (asset_dir / "app.js").write_text(
                'import "./missing.js";\n', encoding="utf-8"
            )
            api = SupervisorAPIServer(
                self.store,
                command_token="test-supervisor-token",
                command_dispatch=lambda _action, _envelope: {"status": "accepted"},
                asset_dir=asset_dir,
            )
            with self.assertRaisesRegex(ValueError, "not in the asset manifest"):
                api.start()
            self.assertEqual(api.address, ("127.0.0.1", 0))

    def setUp(self):
        self.now = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
        self.store = SupervisorStateStore(
            instance_id="test-instance",
            clock=lambda: self.now,
        )
        self.logs = FilteredLogBuffer(capacity=3)
        self.dispatched = []

        def dispatch(action, envelope):
            self.dispatched.append((action, envelope))
            return {"status": "accepted", "operation_id": f"{action}-operation"}

        self.api = SupervisorAPIServer(
            self.store,
            log_buffer=self.logs,
            command_token="test-supervisor-token",
            command_dispatch=dispatch,
            clock=lambda: self.now,
        )
        host, port = self.api.start()
        self.base = f"http://{host}:{port}"

    def tearDown(self):
        self.api.stop()

    def get(self, path):
        request = Request(
            self.base + path,
            headers={"X-Telerobot-Supervisor-Token": "test-supervisor-token"},
        )
        with urlopen(request, timeout=3) as response:
            return response, json.loads(response.read())

    def error(self, path, *, method="GET", token=None):
        headers = (
            {"X-Telerobot-Supervisor-Token": token}
            if token is not None
            else {}
        )
        with self.assertRaises(HTTPError) as caught:
            urlopen(Request(self.base + path, method=method, headers=headers), timeout=3)
        response = caught.exception
        return response, json.loads(response.read())

    def envelope(self, **changes):
        envelope = {
            "command_id": str(uuid.uuid4()),
            "expected_revision": self.store.revision,
            "issued_at": self.now.isoformat().replace("+00:00", "Z"),
            "expires_at": (self.now + timedelta(seconds=20))
            .isoformat()
            .replace("+00:00", "Z"),
            "payload": {},
        }
        envelope.update(changes)
        return envelope

    def post(self, path, envelope, *, token="test-supervisor-token", content_type="application/json"):
        request = Request(
            self.base + path,
            data=json.dumps(envelope, separators=(",", ":")).encode(),
            method="POST",
            headers={
                "Content-Type": content_type,
                "X-Telerobot-Supervisor-Token": token,
            },
        )
        try:
            with urlopen(request, timeout=3) as response:
                return response, json.loads(response.read())
        except HTTPError as response:
            return response, json.loads(response.read())

    def test_health_snapshot_and_no_store_headers(self):
        health_response, health = self.get("/healthz")
        snapshot_response, snapshot = self.get("/api/v1/snapshot")

        self.assertEqual(health, {"status": "ok"})
        self.assertEqual(snapshot["supervisor_instance_id"], "test-instance")
        self.assertEqual(snapshot["server_time"], "2026-01-02T03:04:05Z")
        self.assertEqual(snapshot_response.headers["Cache-Control"], "no-store")
        self.assertEqual(health_response.headers["Cache-Control"], "no-store")

    def test_only_snapshot_reads_mark_dashboard_activity(self):
        activity = []
        api = SupervisorAPIServer(
            self.store,
            command_token="test-supervisor-token",
            command_dispatch=lambda _action, _envelope: {"status": "accepted"},
            request_activity=lambda: activity.append("snapshot"),
        )
        host, port = api.start()
        base = f"http://{host}:{port}"
        headers = {"X-Telerobot-Supervisor-Token": "test-supervisor-token"}
        try:
            urlopen(Request(base + "/healthz", headers=headers), timeout=3).read()
            self.assertEqual(activity, [])
            urlopen(
                Request(base + "/api/v1/snapshot", headers=headers), timeout=3
            ).read()
            self.assertEqual(activity, ["snapshot"])
        finally:
            api.stop()

    def test_snapshot_includes_live_startup_progress_without_owner_publish(self):
        startup = {"status": "starting", "stage": "physical_cameras", "message": "Starting Windows cameras"}
        api = SupervisorAPIServer(
            self.store,
            command_token="test-supervisor-token",
            command_dispatch=self.api._command_dispatch,
            startup_status_provider=lambda: startup,
        )
        host, port = api.start()
        try:
            request = Request(
                f"http://{host}:{port}/api/v1/snapshot",
                headers={"X-Telerobot-Supervisor-Token": "test-supervisor-token"},
            )
            with urlopen(request, timeout=3) as response:
                snapshot = json.loads(response.read())
            self.assertEqual(snapshot["startup"], startup)
        finally:
            api.stop()

    def test_open_lan_mode_needs_no_token_for_reads_commands_or_link(self):
        open_api = SupervisorAPIServer(
            self.store,
            command_dispatch=self.api._command_dispatch,
            authentication_required=False,
            public_base_url="https://192.168.1.10:8770",
            clock=lambda: self.now,
        )
        host, port = open_api.start()
        base = f"http://{host}:{port}"
        try:
            with urlopen(base + "/api/v1/snapshot", timeout=3) as response:
                snapshot = json.loads(response.read())
            with urlopen(base + "/api/v1/remote-link", timeout=3) as response:
                remote = json.loads(response.read())
            with urlopen(base + "/api/v1/webxr-link", timeout=3) as response:
                webxr = json.loads(response.read())
            request = Request(
                base + "/api/v1/server/start",
                data=json.dumps(self.envelope(), separators=(",", ":")).encode(),
                method="POST",
                headers={"Content-Type": "application/json"},
            )
            with urlopen(request, timeout=3) as response:
                command = json.loads(response.read())

            self.assertEqual(snapshot["supervisor_instance_id"], "test-instance")
            self.assertEqual(remote["url"], "https://192.168.1.10:8770/")
            self.assertEqual(webxr["url"], "https://192.168.1.10:8765/")
            self.assertEqual(command["status"], "accepted")
        finally:
            open_api.stop()

    def test_connection_qr_codes_are_local_and_use_the_public_urls(self):
        rendered = []
        api = SupervisorAPIServer(
            self.store,
            command_dispatch=self.api._command_dispatch,
            authentication_required=False,
            public_base_url="https://192.168.1.10:8770",
            qr_renderer=lambda value: rendered.append(value) or b"<?xml version='1.0'?><svg/>",
        )
        host, port = api.start()
        base = f"http://{host}:{port}"
        try:
            with urlopen(base + "/api/v1/qr/dashboard.svg", timeout=3) as response:
                dashboard = response.read()
                self.assertEqual(response.headers.get_content_type(), "image/svg+xml")
            with urlopen(base + "/api/v1/qr/webxr.svg", timeout=3) as response:
                webxr = response.read()
            self.assertTrue(dashboard.startswith(b"<?xml"))
            self.assertTrue(webxr.startswith(b"<?xml"))
            self.assertEqual(rendered, [
                "https://192.168.1.10:8770/",
                "https://192.168.1.10:8765/",
            ])
        finally:
            api.stop()

    def test_dashboard_assets_require_explicit_strict_session_cookie(self):
        with urlopen(self.base + "/", timeout=3) as response:
            page = response.read().decode("utf-8")
            self.assertIn("TeLeRobot Control Center", page)
            self.assertIsNone(response.headers["Set-Cookie"])
            self.assertIn(
                "default-src 'self'", response.headers["Content-Security-Policy"]
            )

        session = Request(
            self.base + "/api/v1/session",
            data=b"",
            method="POST",
            headers={"X-Telerobot-Supervisor-Token": "test-supervisor-token"},
        )
        with urlopen(session, timeout=3) as response:
            cookie = response.headers["Set-Cookie"]
            self.assertIn("telerobot_supervisor=test-supervisor-token", cookie)
            self.assertIn("HttpOnly", cookie)
            self.assertIn("SameSite=Strict", cookie)

        with urlopen(self.base + "/app.js", timeout=3) as script_response:
            script = script_response.read().decode("utf-8")
        self.assertIn("/api/v1/snapshot", script)

        # app.js is an ES module and imports this dependency at runtime.  A
        # static asset test alone can miss an allowlist omission here: the
        # browser would receive app.js, then abort the whole module graph on a
        # 404 before any polling or edit handlers run.
        with urlopen(self.base + "/edit_guard.js", timeout=3) as guard_response:
            guard_script = guard_response.read().decode("utf-8")
        self.assertIn("createEditGuard", guard_script)
        self.assertIn('Cache-Control', guard_response.headers)
        self.assertEqual(guard_response.headers["Cache-Control"], "no-store")
        self.assertIn('desktop-edit-guard-asset-v1', script)

    def test_dashboard_module_graph_dependencies_are_served_by_the_same_api(self):
        """Every local JS import in app.js must be reachable from this server.

        This is the runtime failure that static source tests missed: a missing
        imported module makes the browser abort the entire type=module graph,
        leaving the old page behavior (or a previously cached page) in place.
        """
        with urlopen(self.base + "/app.js", timeout=3) as response:
            app_script = response.read().decode("utf-8")
        imports = re.findall(r'from\s+["\'](\./[^"\']+\.js)["\']', app_script)
        self.assertGreaterEqual(len(imports), 3)
        for relative in imports:
            with self.subTest(relative=relative), urlopen(
                self.base + "/" + relative[2:], timeout=3
            ) as response:
                self.assertEqual(response.status, 200)
                self.assertGreater(len(response.read()), 0)

    def test_secure_session_cookie_and_protected_read_endpoints(self):
        secure_api = SupervisorAPIServer(
            self.store,
            command_token="secure-token",
            command_dispatch=lambda _action, _envelope: {"status": "accepted"},
            secure_cookie=True,
        )
        host, port = secure_api.start()
        base = f"http://{host}:{port}"
        try:
            for path in ("/api/v1/snapshot", "/api/v1/logs", "/api/v1/logs/ai"):
                with self.subTest(path=path), self.assertRaises(HTTPError) as caught:
                    urlopen(base + path, timeout=3)
                self.assertEqual(caught.exception.code, 401)

            session = Request(
                base + "/api/v1/session",
                data=b"",
                method="POST",
                headers={"X-Telerobot-Supervisor-Token": "secure-token"},
            )
            with urlopen(session, timeout=3) as response:
                cookie = response.headers["Set-Cookie"]
            self.assertIn("HttpOnly", cookie)
            self.assertIn("SameSite=Strict", cookie)
            self.assertIn("Secure", cookie)
        finally:
            secure_api.stop()

    def test_ai_logs_and_remote_pairing_link_are_authenticated_and_separate(self):
        ai_logs = FilteredLogBuffer()
        ai_logs.append("ai-only")
        self.logs.append("control-only")
        self.api.ai_log_buffer = ai_logs
        self.api._public_base_url = "https://192.168.1.10:8770"

        _response, control = self.get("/api/v1/logs")
        _response, ai = self.get("/api/v1/logs/ai")
        _response, remote = self.get("/api/v1/remote-link")

        self.assertEqual([entry["line"] for entry in control["entries"]], ["control-only"])
        self.assertEqual([entry["line"] for entry in ai["entries"]], ["ai-only"])
        self.assertEqual(
            remote["url"],
            "https://192.168.1.10:8770/#token=test-supervisor-token",
        )
        unauthenticated, body = self.error("/api/v1/remote-link")
        self.assertEqual(unauthenticated.code, 401)
        self.assertEqual(body["error"]["code"], "unauthorized")

    def test_recording_start_requires_an_explicit_bounded_decision_payload(self):
        invalid, body = self.post(
            "/api/v1/server/start", self.envelope(payload={"recording_mode": "new"})
        )
        self.assertEqual(invalid.code, 400)
        self.assertEqual(body["error"]["code"], "invalid_payload")

        valid, _body = self.post(
            "/api/v1/server/start",
            self.envelope(
                payload={
                    "recording_mode": "new",
                    "new_dataset_name": "run_two",
                    "task_instruction": "Pick up the cube",
                }
            ),
        )
        self.assertEqual(valid.code, 202)
        self.assertEqual(self.dispatched[-1][0], "start")

    def test_launcher_toggles_are_authenticated_and_strictly_boolean(self):
        payload = {"dummy_mode": True, "no_cameras_mode": False, "debug_logs": True}
        response, body = self.post(
            "/api/v1/launcher/toggles", self.envelope(payload=payload)
        )
        self.assertEqual(response.code, 202)
        self.assertEqual(body["status"], "accepted")
        self.assertEqual(self.dispatched[-1][0], "launcher.toggles")

    def test_training_config_accepts_and_validates_checkpoint_interval(self):
        payload = {"policy": "act", "batch_size": "8", "preset": "ACT Reference: 100,000 steps", "resume": False, "output_name": "run", "checkpoint_interval": 5000}
        response, _body = self.post("/api/v1/training/config", self.envelope(payload=payload))
        self.assertEqual(response.code, 202)
        invalid, body = self.post("/api/v1/training/config", self.envelope(payload={**payload, "checkpoint_interval": 0}))
        self.assertEqual(invalid.code, 400)
        self.assertEqual(body["error"]["code"], "invalid_payload")

        response, body = self.post(
            "/api/v1/launcher/toggles",
            self.envelope(payload={**payload, "debug_logs": "yes"}),
        )
        self.assertEqual(response.code, 400)
        self.assertEqual(body["error"]["code"], "invalid_payload")

    def test_policy_config_accepts_only_task_and_reviewed_smoothing(self):
        payload = {"task_instruction": "pick up the plush", "action_smoothing": "light"}
        response, body = self.post("/api/v1/policy/config", self.envelope(payload=payload))
        self.assertEqual(response.code, 202, body)
        self.assertEqual(self.dispatched[-1][0], "policy.config")
        invalid, body = self.post(
            "/api/v1/policy/config",
            self.envelope(payload={**payload, "action_smoothing": "invented"}),
        )
        self.assertEqual(invalid.code, 400)
        self.assertEqual(body["error"]["code"], "invalid_payload")

    def test_training_progress_is_compacted_as_one_live_log_line(self):
        logs = FilteredLogBuffer(capacity=20)
        logs.append("🚀 Training ACT started — 200 steps.")
        logs.append("⏳ Training ACT: step 100 / 200 · 50.0% · loss 8")
        logs.append("⏳ Training ACT: step 200 / 200 · 100.0% · loss 6")
        logs.append("✅ Training completed — checkpoint 000200 saved.")
        lines = [entry["line"] for entry in logs.read(after=0, limit=20)["entries"]]
        self.assertEqual(sum(line.startswith("⏳ Training") for line in lines), 1)
        self.assertEqual(lines[-1], "✅ Training completed — checkpoint 000200 saved.")

    def test_policy_environment_install_payload_accepts_download_weights_bool(self):
        # Omitted download_weights is accepted (default: dependencies only).
        response, body = self.post(
            "/api/v1/policy-environments/install",
            self.envelope(payload={"policy": "smolvla"}),
        )
        self.assertEqual(response.code, 202, body)
        self.assertEqual(body["status"], "accepted")
        self.assertEqual(self.dispatched[-1][0], "policy.environment.install")

        # Boolean download_weights is accepted.
        response, body = self.post(
            "/api/v1/policy-environments/install",
            self.envelope(payload={"policy": "smolvla", "download_weights": True}),
        )
        self.assertEqual(response.code, 202, body)
        self.assertEqual(body["status"], "accepted")
        self.assertTrue(self.dispatched[-1][1]["payload"]["download_weights"])

        # Non-bool download_weights is rejected.
        response, body = self.post(
            "/api/v1/policy-environments/install",
            self.envelope(payload={"policy": "smolvla", "download_weights": "yes"}),
        )
        self.assertEqual(response.code, 400, body)
        self.assertEqual(body["error"]["code"], "invalid_payload")

        # Extra keys are rejected.
        response, body = self.post(
            "/api/v1/policy-environments/install",
            self.envelope(payload={"policy": "smolvla", "extra": True}),
        )
        self.assertEqual(response.code, 400, body)
        self.assertEqual(body["error"]["code"], "invalid_payload")

        # Uninstall must not accept download_weights.
        response, body = self.post(
            "/api/v1/policy-environments/uninstall",
            self.envelope(payload={"policy": "smolvla", "download_weights": True}),
        )
        self.assertEqual(response.code, 400, body)
        self.assertEqual(body["error"]["code"], "invalid_payload")

    def test_camera_previews_require_authentication_and_are_bounded(self):
        preview_id = "0123456789abcdef"
        self.api._camera_preview_provider = (
            lambda requested: b"\xff\xd8preview\xff\xd9"
            if requested == preview_id
            else None
        )
        unauthenticated, body = self.error(
            f"/api/v1/cameras/previews/{preview_id}.jpg"
        )
        self.assertEqual(unauthenticated.code, 401)
        self.assertEqual(body["error"]["code"], "unauthorized")

        request = Request(
            self.base + f"/api/v1/cameras/previews/{preview_id}.jpg",
            headers={"X-Telerobot-Supervisor-Token": "test-supervisor-token"},
        )
        with urlopen(request, timeout=3) as response:
            self.assertEqual(response.headers["Content-Type"], "image/jpeg")
            self.assertEqual(response.read(), b"\xff\xd8preview\xff\xd9")

    def test_snapshot_response_is_copy_isolated(self):
        _response, first = self.get("/api/v1/snapshot")
        first["server"]["ready"] = True

        _response, second = self.get("/api/v1/snapshot")

        self.assertFalse(second["server"]["ready"])
        self.assertFalse(self.store.snapshot()["server"]["ready"])

    def test_logs_are_bounded_and_report_resync(self):
        for line in ("one", "two", "three", "four"):
            self.logs.append(line)

        _response, payload = self.get("/api/v1/logs?after=0&limit=2")

        self.assertEqual([item["cursor"] for item in payload["entries"]], [2, 3])
        self.assertTrue(payload["truncated"])
        self.assertTrue(payload["resync_required"])
        self.assertTrue(payload["has_more"])
        self.assertEqual(payload["latest_cursor"], 4)

    def test_live_loop_telemetry_is_replaced_while_event_logs_are_retained(self):
        first = self.logs.append("⏱ Loop 100 | camera: wrist reader 30.0fps | loop fps: 120.0")
        self.logs.append("Camera ready for 'workspace' on port 8766.")
        latest = self.logs.append("⏱ Loop 200 | camera: wrist reader 29.8fps | loop fps: 118.5")

        payload = self.logs.read(after=first, limit=MAX_LOG_LIMIT)

        self.assertEqual(latest, 3)
        self.assertEqual(
            [entry["line"] for entry in payload["entries"]],
            [
                "Camera ready for 'workspace' on port 8766.",
                "⏱ Loop 200 | camera: wrist reader 29.8fps | loop fps: 118.5",
            ],
        )
        self.assertEqual(payload["latest_cursor"], latest)

    def test_drop_live_telemetry_removes_only_replaceable_status_lines(self):
        logs = FilteredLogBuffer(capacity=500)
        event = logs.append("Camera ready for 'workspace' on port 8766.")
        telemetry = logs.append(
            "⏱ Loop 100 | camera: wrist reader 30.0fps | loop fps: 120.0"
        )
        history = logs.append("⏱ Recording loop 240 | robot 30.0 Hz")

        logs.drop_live_telemetry()

        fresh = logs.read(after=0, limit=MAX_LOG_LIMIT)
        self.assertEqual(
            [entry["line"] for entry in fresh["entries"]],
            [
                "Camera ready for 'workspace' on port 8766.",
                "⏱ Recording loop 240 | robot 30.0 Hz",
            ],
        )
        self.assertFalse(fresh["resync_required"])
        # A reader that had already seen the telemetry line never resurfaces
        # it and is not forced to resynchronize.
        continuing = logs.read(after=telemetry, limit=MAX_LOG_LIMIT)
        self.assertEqual(
            [entry["line"] for entry in continuing["entries"]],
            ["⏱ Recording loop 240 | robot 30.0 Hz"],
        )
        self.assertFalse(continuing["resync_required"])
        # The cursor stays monotonic: later appends keep delivering normally.
        self.assertGreater(event, 0)
        self.assertGreater(history, telemetry)
        latest = logs.append(
            "⏱ Loop 200 | camera: wrist reader 29.8fps | loop fps: 118.5"
        )
        self.assertGreater(latest, history)
        delivered = logs.read(after=history, limit=MAX_LOG_LIMIT)
        self.assertEqual(
            [entry["line"] for entry in delivered["entries"]],
            ["⏱ Loop 200 | camera: wrist reader 29.8fps | loop fps: 118.5"],
        )

    def test_log_query_defaults_and_bounds(self):
        self.logs.append("one")
        _response, payload = self.get("/api/v1/logs")
        self.assertEqual(payload["entries"][0]["line"], "one")

        for query in (
            "?after=-1",
            "?after=x",
            "?after=" + ("9" * 100),
            "?limit=0",
            f"?limit={MAX_LOG_LIMIT + 1}",
            "?limit=x",
            "?other=1",
            "?after=1&after=2",
        ):
            with self.subTest(query=query):
                response, body = self.error(
                    "/api/v1/logs" + query,
                    token="test-supervisor-token",
                )
                self.assertEqual(response.code, 400)
                self.assertIn("code", body["error"])
                self.assertNotIn("traceback", json.dumps(body).lower())

    def test_unknown_path_query_and_method_use_stable_json_errors(self):
        cases = (
            ("/missing", "GET", 404, "not_found"),
            ("/healthz?x=1", "GET", 400, "invalid_query"),
            ("/healthz", "POST", 405, "method_not_allowed"),
            ("/healthz", "BREW", 405, "method_not_allowed"),
        )
        for path, method, status, code in cases:
            with self.subTest(path=path, method=method):
                response, body = self.error(path, method=method)
                self.assertEqual(response.code, status)
                self.assertEqual(body["error"]["code"], code)
                self.assertEqual(response.headers["Cache-Control"], "no-store")

    def test_concurrent_append_keeps_unique_monotonic_cursors(self):
        logs = FilteredLogBuffer(capacity=500)
        cursors = []
        cursors_lock = threading.Lock()

        def append_batch(worker):
            local = [logs.append(f"{worker}-{index}") for index in range(40)]
            with cursors_lock:
                cursors.extend(local)

        threads = [
            threading.Thread(target=append_batch, args=(worker,)) for worker in range(5)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(sorted(cursors), list(range(1, 201)))
        payload = logs.read(after=0, limit=MAX_LOG_LIMIT)
        self.assertEqual(payload["latest_cursor"], 200)
        self.assertEqual(len(payload["entries"]), 200)

    def test_supported_bind_hosts_and_clean_repeated_start_stop(self):
        SupervisorAPIServer(self.store, host="0.0.0.0")
        for host in ("::1", "localhost"):
            with self.subTest(host=host):
                with self.assertRaises(ValueError):
                    SupervisorAPIServer(self.store, host=host)

        self.api.stop()
        first = self.api.start()
        self.api.stop()
        second = self.api.start()
        self.assertEqual(first[0], "127.0.0.1")
        self.assertEqual(second[0], "127.0.0.1")

    def test_authenticated_start_and_stop_dispatch_only_the_envelope(self):
        for action in ("start", "stop"):
            envelope = self.envelope()
            response, body = self.post(f"/api/v1/server/{action}", envelope)
            self.assertEqual(response.code, 202)
            self.assertEqual(body["status"], "accepted")
            self.assertEqual(body["command_id"], envelope["command_id"])
            self.assertNotIn("token", json.dumps(body).lower())

        self.assertEqual([item[0] for item in self.dispatched], ["start", "stop"])
        self.assertEqual(self.dispatched[0][1]["payload"], {})

    def test_authenticated_camera_profile_dispatch_validates_payload(self):
        envelope = self.envelope(
            payload={"resolution": "1280x960", "fps": 30}
        )
        response, body = self.post("/api/v1/cameras/profile", envelope)

        self.assertEqual(response.code, 202)
        self.assertEqual(body["status"], "accepted")
        self.assertEqual(self.dispatched[-1][0], "camera.profile")
        self.assertEqual(
            self.dispatched[-1][1]["payload"],
            {"resolution": "1280x960", "fps": 30},
        )

        for payload in (
            {},
            {"resolution": "1280x960"},
            {"resolution": "../bad", "fps": 30},
            {"resolution": "640x480", "fps": True},
            {"resolution": "640x480", "fps": 0},
            {"resolution": "640x480", "fps": 121},
            {"resolution": "640x480", "fps": 30, "extra": 1},
        ):
            with self.subTest(payload=payload):
                rejected, error = self.post(
                    "/api/v1/cameras/profile",
                    self.envelope(payload=payload),
                )
                self.assertEqual(rejected.code, 400)
                self.assertEqual(error["error"]["code"], "invalid_payload")

    def test_camera_role_and_teleop_commands_are_strictly_validated(self):
        role_payload = {
            "assignments": [
                {"key": "camera-a", "role": "right_wrist"},
                {"key": "camera-b", "role": "overhead"},
            ]
        }
        teleop_payload = {
            "workspace_scale": "2:1 (Delicate)",
            "gripper_trigger_mode": "Press Trigger to Open",
            "motion_smoothing": "Smooth",
            "gripper_speed_mode": "Slow",
            "wrist_roll_speed_mode": "Slow",
            "teleop_frequency": 30,
        }
        cases = (
            ("/api/v1/cameras/scan", {}, "camera.scan"),
            ("/api/v1/cameras/roles", role_payload, "camera.roles"),
            (
                "/api/v1/cameras/roles",
                {**role_payload, "launch_id": "a" * 32},
                "camera.roles",
            ),
            (
                "/api/v1/cameras/roles",
                {**role_payload, "serial_key": "linux-serial:/dev/ttyACM0"},
                "camera.roles",
            ),
            (
                "/api/v1/cameras/assignment/cancel",
                {"launch_id": "a" * 32},
                "camera.assignment.cancel",
            ),
            ("/api/v1/teleop/settings", teleop_payload, "teleop.settings"),
            (
                "/api/v1/cameras/profile/restart",
                {"resolution": "960x720", "fps": 30, "confirmed": True},
                "camera.profile.restart",
            ),
        )
        for path, payload, action in cases:
            with self.subTest(action=action):
                response, body = self.post(
                    path, self.envelope(payload=payload)
                )
                self.assertEqual(response.code, 202)
                self.assertEqual(body["status"], "accepted")
                self.assertEqual(self.dispatched[-1][0], action)

        invalid_payloads = (
            (
                "/api/v1/cameras/roles",
                {"assignments": [{"key": "a", "role": "overhead"}, {"key": "b", "role": "overhead"}]},
            ),
            (
                "/api/v1/cameras/roles",
                {"assignments": [{"key": "a", "role": "disabled"}]},
            ),
            (
                "/api/v1/cameras/roles",
                {**role_payload, "serial_key": ""},
            ),
            (
                "/api/v1/cameras/assignment/cancel",
                {"launch_id": "not-a-launch-id"},
            ),
            (
                "/api/v1/teleop/settings",
                {**teleop_payload, "motion_smoothing": "Unsafe"},
            ),
            (
                "/api/v1/teleop/settings",
                {**teleop_payload, "teleop_frequency": 61},
            ),
            (
                "/api/v1/cameras/profile/restart",
                {"resolution": "960x720", "fps": 30, "confirmed": False},
            ),
        )
        for path, payload in invalid_payloads:
            with self.subTest(path=path, payload=payload):
                response, body = self.post(path, self.envelope(payload=payload))
                self.assertEqual(response.code, 400)
                self.assertEqual(body["error"]["code"], "invalid_payload")

    def test_recording_dataset_and_deep_validation_commands_are_strictly_validated(self):
        recording = {
            "enabled": True,
            "dataset_name": "pick_plush_v1",
            "repository_id": "my_org/pick_plush_v1",
            "push_to_hub": False,
        }
        cases = (
            ("/api/v1/recording/config", recording, "recording.config"),
            ("/api/v1/datasets/select", {"path": "C:/project/datasets/recorded/pick_plush_v1"}, "dataset.select"),
            ("/api/v1/validation/deep/start", {}, "validation.deep.start"),
            ("/api/v1/validation/deep/cancel", {}, "validation.deep.cancel"),
        )
        for path, payload, action in cases:
            with self.subTest(action=action):
                response, body = self.post(path, self.envelope(payload=payload))
                self.assertEqual(response.code, 202)
                self.assertEqual(body["status"], "accepted")
                self.assertEqual(self.dispatched[-1][0], action)

        invalid = (
            ("/api/v1/recording/config", {**recording, "enabled": "yes"}),
            ("/api/v1/recording/config", {**recording, "extra": True}),
            ("/api/v1/recording/config", {**recording, "repository_id": "", "push_to_hub": True}),
            ("/api/v1/datasets/select", {"path": ""}),
            ("/api/v1/datasets/select", {"path": 3}),
            ("/api/v1/validation/deep/start", {"anything": True}),
            ("/api/v1/validation/deep/cancel", {"anything": True}),
        )
        for path, payload in invalid:
            with self.subTest(path=path, payload=payload):
                response, body = self.post(path, self.envelope(payload=payload))
                self.assertEqual(response.code, 400)
                self.assertEqual(body["error"]["code"], "invalid_payload")

    def test_fusion_commands_accept_an_optional_client_operation_id(self):
        # FIX 1b: the three dataset.fusion commands accept an optional
        # client-minted operation id, so the queue's browser-visible admission
        # response (operation_id = command_id) and the fusion snapshot can be
        # made to name the same operation.  Its shape is validated exactly like
        # sibling fields and the legacy no-id payloads keep working.
        review = {"sources": ["source-a", "source-b"]}
        start = {"sources": ["source-a", "source-b"], "name": "combined", "mode": "all", "seed": 0}
        for path, payload, action in (
            ("/api/v1/datasets/fusion/review", review, "dataset.fusion.review"),
            ("/api/v1/datasets/fusion/start", start, "dataset.fusion.start"),
            ("/api/v1/datasets/fusion/cancel", {}, "dataset.fusion.cancel"),
        ):
            with self.subTest(action=action, when="no-id"):
                response, body = self.post(path, self.envelope(payload=payload))
                self.assertEqual(response.code, 202)
                self.assertEqual(body["status"], "accepted")
                self.assertEqual(self.dispatched[-1][0], action)
        # A well-formed dashed UUID (as crypto.randomUUID emits) and other
        # [A-Za-z0-9-] tokens up to 64 chars are accepted and forwarded intact.
        for token in ("d4e0f1a2-3b4c-4d5e-8f90-1a2b3c4d5e6f", "operation-1", "A" * 64):
            for path, payload, action in (
                ("/api/v1/datasets/fusion/review", {**review, "operation_id": token}, "dataset.fusion.review"),
                ("/api/v1/datasets/fusion/start", {**start, "operation_id": token}, "dataset.fusion.start"),
                ("/api/v1/datasets/fusion/cancel", {"operation_id": token}, "dataset.fusion.cancel"),
            ):
                with self.subTest(action=action, token=token):
                    response, body = self.post(path, self.envelope(payload=payload))
                    self.assertEqual(response.code, 202)
                    self.assertEqual(body["status"], "accepted")
                    self.assertEqual(self.dispatched[-1][0], action)
                    self.assertEqual(self.dispatched[-1][1]["payload"]["operation_id"], token)
        # Malformed ids and unknown extra keys are rejected with invalid_payload,
        # matching the sibling validators.
        invalid = (
            ("/api/v1/datasets/fusion/review", {**review, "operation_id": ""}),
            ("/api/v1/datasets/fusion/review", {**review, "operation_id": "bad_id"}),
            ("/api/v1/datasets/fusion/review", {**review, "operation_id": "a.b"}),
            ("/api/v1/datasets/fusion/review", {**review, "operation_id": "A" * 65}),
            ("/api/v1/datasets/fusion/review", {**review, "operation_id": 5}),
            ("/api/v1/datasets/fusion/review", {**review, "operation_id": None}),
            ("/api/v1/datasets/fusion/start", {**start, "operation_id": "bad_id"}),
            ("/api/v1/datasets/fusion/cancel", {"operation_id": "bad_id"}),
            ("/api/v1/datasets/fusion/cancel", {"operation_id": "ok-id", "extra": 1}),
            ("/api/v1/datasets/fusion/cancel", {"anything": True}),
        )
        for path, payload in invalid:
            with self.subTest(path=path, payload=payload):
                response, body = self.post(path, self.envelope(payload=payload))
                self.assertEqual(response.code, 400)
                self.assertEqual(body["error"]["code"], "invalid_payload")

    def test_policy_motion_routes_require_explicit_notice_acknowledgement(self):
        for path, action in (
            ("/api/v1/policy/start", "policy.start"),
            ("/api/v1/policy/pose", "policy.pose"),
            ("/api/v1/server/reset-pose", "server.reset_pose"),
        ):
            with self.subTest(path=path):
                response, body = self.post(
                    path,
                    self.envelope(payload={"pose_notice_acknowledged": True}),
                )
                self.assertEqual(response.code, 202)
                self.assertEqual(body["status"], "accepted")
                self.assertEqual(self.dispatched[-1][0], action)

                rejected, error = self.post(path, self.envelope(payload={}))
                self.assertEqual(rejected.code, 400)
                self.assertEqual(error["error"]["code"], "invalid_payload")

        response, body = self.post("/api/v1/policy/stop", self.envelope())
        self.assertEqual(response.code, 202)
        self.assertEqual(body["status"], "accepted")
        self.assertEqual(self.dispatched[-1][0], "policy.stop")

    def test_manual_dataset_and_checkpoint_paths_are_bounded_strings(self):
        for path, action in (
            ("/api/v1/datasets/import-path", "dataset.import_path"),
            ("/api/v1/checkpoints/select-path", "checkpoint.select_path"),
        ):
            response, _body = self.post(path, self.envelope(payload={"path": "C:/data/run"}))
            self.assertEqual(response.code, 202)
            self.assertEqual(self.dispatched[-1][0], action)
            response, body = self.post(path, self.envelope(payload={"path": ""}))
            self.assertEqual(response.code, 400)
            self.assertEqual(body["error"]["code"], "invalid_payload")

    def test_calibration_export_and_maintenance_routes_are_authenticated_and_strict(self):
        calibration = {
            name: {
                "id": index,
                "drive_mode": 0,
                "homing_offset": 0,
                "range_min": 100,
                "range_max": 3900,
            }
            for index, name in enumerate(
                ("shoulder_pan", "shoulder_lift", "elbow_flex", "wrist_flex", "wrist_roll", "gripper"),
                start=1,
            )
        }
        self.api._calibration_export_provider = lambda: {
            "filename": "single_arm_right.json",
            "content": calibration,
        }
        _response, exported = self.get("/api/v1/calibration/export")
        self.assertEqual(exported["content"], calibration)
        unauthenticated, body = self.error("/api/v1/calibration/export")
        self.assertEqual(unauthenticated.code, 401)
        self.assertEqual(body["error"]["code"], "unauthorized")

        response, _body = self.post(
            "/api/v1/calibration/import",
            self.envelope(payload={"filename": "single_arm_right.json", "content": calibration}),
        )
        self.assertEqual(response.code, 202)
        self.assertEqual(self.dispatched[-1][0], "calibration.import")
        response, body = self.post(
            "/api/v1/calibration/delete",
            self.envelope(payload={"confirmed": True}),
        )
        self.assertEqual(response.code, 202)
        self.assertEqual(self.dispatched[-1][0], "calibration.delete")

        for path, payload in (
            ("/api/v1/calibration/import", {"filename": "../bad.json", "content": calibration}),
            ("/api/v1/calibration/delete", {"confirmed": False}),
        ):
            response, body = self.post(path, self.envelope(payload=payload))
            self.assertEqual(response.code, 400)
            self.assertEqual(body["error"]["code"], "invalid_payload")

    def test_command_cookie_authentication_works_without_exposing_header_token(self):
        envelope = self.envelope()
        request = Request(
            self.base + "/api/v1/server/start",
            data=json.dumps(envelope, separators=(",", ":")).encode(),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Cookie": "telerobot_supervisor=test-supervisor-token",
            },
        )
        with urlopen(request, timeout=3) as response:
            body = json.loads(response.read())
        self.assertEqual(response.status, 202)
        self.assertEqual(body["status"], "accepted")

    def test_commands_require_exact_token_and_current_revision(self):
        for token in ("", "wrong"):
            with self.subTest(token=token):
                response, body = self.post(
                    "/api/v1/server/start", self.envelope(), token=token
                )
                self.assertEqual(response.code, 401)
                self.assertEqual(body["error"]["code"], "unauthorized")
        response, body = self.post(
            "/api/v1/server/start", self.envelope(expected_revision=99)
        )
        self.assertEqual(response.code, 409)
        self.assertEqual(body["error"]["code"], "stale_revision")
        self.assertEqual(self.dispatched, [])

    def test_command_envelope_rejects_bad_content_time_and_shape(self):
        expired = self.envelope(
            issued_at=(self.now - timedelta(seconds=20))
            .isoformat()
            .replace("+00:00", "Z"),
            expires_at=self.now.isoformat().replace("+00:00", "Z"),
        )
        future = self.envelope(
            issued_at=(self.now + timedelta(seconds=10))
            .isoformat()
            .replace("+00:00", "Z"),
            expires_at=(self.now + timedelta(seconds=20))
            .isoformat()
            .replace("+00:00", "Z"),
        )
        cases = (
            (self.envelope(command_id="not-a-uuid"), "application/json", "invalid_command_id"),
            (self.envelope(expected_revision=True), "application/json", "invalid_revision"),
            (expired, "application/json", "expired_command"),
            (future, "application/json", "future_command"),
            (self.envelope(extra=True), "application/json", "invalid_envelope"),
            (self.envelope(), "text/plain", "invalid_content_type"),
        )
        for envelope, content_type, code in cases:
            with self.subTest(code=code):
                response, body = self.post(
                    "/api/v1/server/start", envelope, content_type=content_type
                )
                self.assertEqual(body["error"]["code"], code)
                self.assertGreaterEqual(response.code, 400)
        self.assertEqual(self.dispatched, [])

    def test_oversized_body_is_rejected_before_dispatch(self):
        request = Request(
            self.base + "/api/v1/server/start",
            data=b"x" * (MAX_COMMAND_BODY_BYTES + 1),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "X-Telerobot-Supervisor-Token": "test-supervisor-token",
            },
        )
        with self.assertRaises(HTTPError) as caught:
            urlopen(request, timeout=3)
        body = json.loads(caught.exception.read())
        self.assertEqual(caught.exception.code, 413)
        self.assertEqual(body["error"]["code"], "body_too_large")
        self.assertEqual(self.dispatched, [])

    def test_replay_is_idempotent_and_conflicting_body_is_rejected(self):
        envelope = self.envelope()
        first_response, first = self.post("/api/v1/server/start", envelope)
        replay_response, replay = self.post("/api/v1/server/start", envelope)
        changed = dict(envelope)
        changed["expires_at"] = (self.now + timedelta(seconds=21)).isoformat().replace(
            "+00:00", "Z"
        )
        conflict_response, conflict = self.post("/api/v1/server/start", changed)

        self.assertEqual(first_response.code, 202)
        self.assertEqual(first["status"], "accepted")
        self.assertEqual(replay_response.code, 200)
        self.assertEqual(replay["status"], "already_applied")
        self.assertEqual(replay["original_status"], "accepted")
        self.assertEqual(conflict_response.code, 409)
        self.assertEqual(conflict["error"]["code"], "replay_conflict")
        self.assertEqual(len(self.dispatched), 1)


if __name__ == "__main__":
    unittest.main()
