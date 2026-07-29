import json
import sys
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "launcher"))

from supervisor_api import (  # noqa: E402
    MAX_LOG_LIMIT,
    FilteredLogBuffer,
    SupervisorAPIServer,
)
from supervisor_state import SupervisorStateStore  # noqa: E402


class SupervisorAPITests(unittest.TestCase):
    def setUp(self):
        self.store = SupervisorStateStore(
            instance_id="test-instance",
            clock=lambda: datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc),
        )
        self.logs = FilteredLogBuffer(capacity=3)
        self.api = SupervisorAPIServer(self.store, log_buffer=self.logs)
        host, port = self.api.start()
        self.base = f"http://{host}:{port}"

    def tearDown(self):
        self.api.stop()

    def get(self, path):
        with urlopen(self.base + path, timeout=3) as response:
            return response, json.loads(response.read())

    def error(self, path, *, method="GET"):
        with self.assertRaises(HTTPError) as caught:
            urlopen(Request(self.base + path, method=method), timeout=3)
        response = caught.exception
        return response, json.loads(response.read())

    def test_health_snapshot_and_no_store_headers(self):
        health_response, health = self.get("/healthz")
        snapshot_response, snapshot = self.get("/api/v1/snapshot")

        self.assertEqual(health, {"status": "ok"})
        self.assertEqual(snapshot["supervisor_instance_id"], "test-instance")
        self.assertEqual(snapshot_response.headers["Cache-Control"], "no-store")
        self.assertEqual(health_response.headers["Cache-Control"], "no-store")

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
                response, body = self.error("/api/v1/logs" + query)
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

    def test_loopback_only_and_clean_repeated_start_stop(self):
        for host in ("0.0.0.0", "::1", "localhost"):
            with self.subTest(host=host):
                with self.assertRaises(ValueError):
                    SupervisorAPIServer(self.store, host=host)

        self.api.stop()
        first = self.api.start()
        self.api.stop()
        second = self.api.start()
        self.assertEqual(first[0], "127.0.0.1")
        self.assertEqual(second[0], "127.0.0.1")


if __name__ == "__main__":
    unittest.main()
