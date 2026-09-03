"""Tk-free ownership of Windows camera bridge runtime state.

This intentionally does not discover cameras or start bridge workers yet.
It owns only credentials/process bookkeeping and the bounded cleanup/handoff
steps used by the browser-supervisor launch path.
"""

from __future__ import annotations

import datetime
import json
import re
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable, Mapping, MutableMapping, Sequence


class CameraAssignmentState:
    """Tk-free state for the browser camera-assignment workflow."""

    def __init__(self) -> None:
        self.candidates: list[dict] = []
        self.scan_status = "idle"
        self.preview_process: object | None = None
        self.preview_released_at: float | None = None
        self.generation = 0
        self.completed_generation: int | None = None
        self.completed_at: float | None = None
        self.pending_start: dict | None = None
        self.workflow = "idle"
        self.launch_id: str | None = None
        # Roles from the saved assignment that triggered the current probe.
        # This prevents a partial scan from being treated as a complete match.
        self.expected_roles: frozenset[str] = frozenset()

    def next_generation(self, pending_start: dict | None = None) -> int:
        self.generation += 1
        self.completed_generation = None
        self.completed_at = None
        if pending_start is not None:
            pending_start["scan_generation"] = self.generation
        return self.generation

    def accepts_event(self, process: object, generation: int) -> bool:
        return self.preview_process is process and self.generation == generation

    def complete_scan(self, generation: int, now: float) -> None:
        self.preview_process = None
        self.preview_released_at = now
        self.completed_generation = generation
        self.completed_at = now

    def scan_is_fresh(
        self, pending_start: Mapping[str, object], ttl: float, now: float
    ) -> bool:
        return bool(
            self.completed_at is not None
            and self.completed_generation == pending_start.get("scan_generation")
            and now - self.completed_at <= ttl
        )

    @staticmethod
    def roles_are_complete(
        candidates: Sequence[Mapping[str, object]], presets: Sequence[str]
    ) -> bool:
        enabled = [item for item in candidates if item.get("role") != "disabled"]
        return (
            bool(enabled)
            and all(item.get("recognized") for item in candidates)
            and all(item.get("role") in presets for item in candidates)
            and len({item.get("role") for item in enabled}) == len(enabled)
        )

    def pending_roles(self) -> list[dict]:
        return [
            {
                key: camera.get(
                    key, "" if key in {"vidpid", "usb_name"} else None
                )
                for key in (
                    "role",
                    "busid",
                    "vidpid",
                    "usb_name",
                    "windows_index",
                )
            }
            for camera in self.candidates
        ]


class WindowsCameraRuntime:
    """Own live Windows camera bridge credentials and process bookkeeping."""

    def __init__(self, *, role_store_path: Path | None = None) -> None:
        self.processes: dict[str, object] = {}
        self.tokens: dict[str, str] = {}
        self.ports: dict[str, int] = {}
        # Preserve the launcher's established safe 480p defaults before a
        # bridge has been started (including mocked bridge-start tests).
        self.last_width = 640
        self.last_height = 480
        self.last_fps = 30
        self.last_quality = 50
        self.released_at: float | None = None
        self.role_store_path = role_store_path

    def load_roles(self, *, role_store_path: Path | None = None) -> dict[str, str]:
        """Read persisted role mappings, treating a missing/bad file as empty."""
        path = self._role_store(role_store_path)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            return {}

    def save_roles(
        self,
        assignments: Sequence[Mapping[str, object]],
        *,
        role_presets: Sequence[str],
        role_key: Callable[[Mapping[str, object]], str],
        role_store_path: Path | None = None,
    ) -> None:
        """Atomically merge valid camera-role assignments into the role store."""
        path = self._role_store(role_store_path)
        roles = self.load_roles(role_store_path=path)
        allowed_roles = set(role_presets)
        assigned_roles = {
            camera.get("role")
            for camera in assignments
            if camera.get("role") in allowed_roles
            and camera.get("role") != "disabled"
        }
        for camera in assignments:
            key = role_key(camera)
            role = camera.get("role")
            if key and role in allowed_roles:
                roles[key] = role
        # A camera may disappear between launches. Remove its old key when the
        # same enabled role is assigned to a newly scanned camera; otherwise a
        # stale identity makes the next saved-role probe ambiguous forever.
        if assigned_roles:
            roles = {
                key: role
                for key, role in roles.items()
                if role not in assigned_roles
                or any(role_key(camera) == key for camera in assignments)
            }
        temporary = path.with_suffix(".tmp")
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(
            json.dumps(roles, indent=2, sort_keys=True), encoding="utf-8"
        )
        temporary.replace(path)

    def saved_vidpid_for_role(
        self,
        role: str,
        *,
        roles: Mapping[str, object] | None = None,
        role_store_path: Path | None = None,
    ) -> str:
        """Return the stable saved USB VID:PID for one role, if available."""
        saved_roles = (
            roles
            if roles is not None
            else self.load_roles(role_store_path=role_store_path)
        )
        for key, saved_role in saved_roles.items():
            if saved_role != role:
                continue
            vidpid = str(key).split("|", 1)[0].strip().lower()
            if re.fullmatch(r"[0-9a-f]{4}:[0-9a-f]{4}", vidpid):
                return vidpid
        return ""

    @staticmethod
    def enabled_camera_buses(
        usbipd_out: str,
        *,
        roles_prompted: bool,
        pending_roles: Sequence[Mapping[str, object]],
        build_candidates: Callable[
            [str, Callable[[str], bool]], Sequence[Mapping[str, object]]
        ],
        is_busid: Callable[[str], bool],
    ) -> list[str]:
        """Return selected buses, falling back to all Windows camera candidates."""
        if roles_prompted:
            return [
                str(item["busid"])
                for item in pending_roles
                if item.get("busid") and item.get("role") != "disabled"
            ]
        return [
            str(camera["busid"])
            for camera in build_candidates(usbipd_out, is_busid)
            if camera.get("busid")
        ]

    def _role_store(self, configured: Path | None) -> Path:
        path = configured or self.role_store_path
        if path is None:
            raise ValueError("role_store_path is required for role persistence")
        return Path(path)

    def _identity_store(self, configured: Path | None) -> Path:
        """Return the identity sidecar path next to the role store."""
        return self._role_store(configured).with_name(
            "windows_camera_identities.json"
        )

    def save_camera_identities(
        self,
        ids: Sequence[str],
        *,
        role_store_path: Path | None = None,
    ) -> None:
        """Atomically persist the camera USB instance ids beside the role store.

        The identities are a topology sidecar only: they never become role
        keys, so ``saved_vidpid_for_role`` and the MSMF/ANY backend selection
        are unaffected.
        """
        path = self._identity_store(role_store_path)
        payload = {
            "saved_at": datetime.datetime.now(datetime.timezone.utc)
            .replace(microsecond=0)
            .isoformat(),
            "identities": sorted({str(item).strip() for item in ids if str(item).strip()}),
        }
        temporary = path.with_suffix(".tmp")
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(
            json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8"
        )
        temporary.replace(path)

    def load_camera_identities(
        self, *, role_store_path: Path | None = None
    ) -> list[str]:
        """Read persisted camera identities, treating missing/bad data as empty."""
        path = self._identity_store(role_store_path)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            return []
        if not isinstance(data, dict):
            return []
        identities = data.get("identities")
        if not isinstance(identities, list):
            return []
        return sorted({str(item).strip() for item in identities if str(item).strip()})

    def set_profile(self, width: int, height: int, fps: int, quality: int) -> None:
        self.last_width = int(width)
        self.last_height = int(height)
        self.last_fps = int(fps)
        self.last_quality = int(quality)

    def register_bridge(self, role: str, process: object, token: str, port: int) -> None:
        self.processes[str(role)] = process
        self.tokens[str(role)] = str(token)
        self.ports[str(role)] = int(port)

    def redact(self, text: object) -> str:
        """Remove known and query-string bridge credentials from text."""
        redacted = str(text)
        for token in self.tokens.values():
            if token:
                redacted = redacted.replace(token, "REDACTED")
        return re.sub(
            r"([?&]token=)[^&\s\"']+",
            r"\1REDACTED",
            redacted,
            flags=re.IGNORECASE,
        )

    def scrub_credentials(
        self,
        cameras: Sequence[MutableMapping[str, object]],
        config_path: Path | object,
        *,
        log: Callable[[str], None],
    ) -> None:
        """Remove stopped bridge URLs from in-memory and persisted config state."""
        for camera in cameras:
            for key in ("index", "video_index"):
                value = camera.get(key)
                if isinstance(value, str) and "token=" in value.lower():
                    camera[key] = self.redact(value)
        try:
            if config_path.exists():
                content = config_path.read_text(encoding="utf-8")
                scrubbed = self.redact(content)
                if scrubbed != content:
                    config_path.write_text(scrubbed, encoding="utf-8")
        except OSError:
            log(
                ">> WARNING: could not scrub stopped camera-service credentials "
                "from config.yaml.\n"
            )

    def stop(
        self,
        *,
        cameras: Sequence[MutableMapping[str, object]],
        config_path: Path | object,
        log: Callable[[str], None],
        orphan_cleanup: Callable[[], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        urlopen: Callable[..., object] = urllib.request.urlopen,
        urlencode: Callable[[Mapping[str, str]], str] = urllib.parse.urlencode,
    ) -> bool:
        """Stop each tracked bridge, scrub credentials, and clear ownership.

        The graceful authenticated endpoint is attempted before bounded process
        termination. Cleanup failures are deliberately isolated per process.
        """
        stopped_any = False
        for role, process in list(self.processes.items()):
            if process is None:
                continue
            stopped_any = True
            token = self.tokens.get(role)
            port = self.ports.get(role)
            if token and port:
                try:
                    shutdown_url = (
                        f"http://127.0.0.1:{int(port)}/shutdown?"
                        + urlencode({"token": token})
                    )
                    with urlopen(shutdown_url, timeout=1.0):
                        pass
                except Exception:
                    pass
            try:
                process.wait(timeout=3)
            except Exception:
                try:
                    process.terminate()
                    process.wait(timeout=2)
                except Exception:
                    try:
                        process.kill()
                        process.wait(timeout=2)
                    except Exception:
                        pass

        self.scrub_credentials(cameras, config_path, log=log)
        self.processes.clear()
        self.tokens.clear()
        self.ports.clear()
        if orphan_cleanup is not None:
            try:
                orphan_cleanup()
            except Exception:
                pass
        if stopped_any:
            self.released_at = clock()
            log(">> Windows Native Camera Service stopped.\n")
        return stopped_any

    def settle_preview_handoff(
        self,
        *,
        preview_process: object | None,
        preview_released_at: float | None,
        preview_settle_seconds: float,
        bridge_settle_seconds: float,
        is_process_live: Callable[[object | None], bool],
        stop_preview: Callable[[], None],
        log: Callable[[str], None],
        stop_event: object | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """Give preview and previous bridge handles bounded time to release."""
        if is_process_live(preview_process):
            log(">> Releasing Windows camera previews before native capture...\n")
            stop_preview()

        self._wait_remaining(
            preview_settle_seconds,
            preview_released_at,
            clock=clock,
            sleep=sleep,
            stop_event=stop_event,
            log=log,
            message=(
                ">> Waiting briefly for Windows camera preview handles to release...\n"
            ),
        )
        self._wait_remaining(
            bridge_settle_seconds,
            self.released_at,
            clock=clock,
            sleep=sleep,
            stop_event=stop_event,
            log=log,
        )

    @staticmethod
    def _wait_remaining(
        settle_seconds: float,
        released_at: float | None,
        *,
        clock: Callable[[], float],
        sleep: Callable[[float], None],
        stop_event: object | None,
        log: Callable[[str], None],
        message: str | None = None,
    ) -> None:
        if released_at is None:
            return
        remaining = float(settle_seconds) - (clock() - released_at)
        if remaining <= 0:
            return
        if message:
            log(message)
        wait = getattr(stop_event, "wait", None)
        if callable(wait):
            wait(remaining)
        else:
            sleep(remaining)
