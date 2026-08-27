"""Read-only Linux camera-role workflow for the shared browser dashboard."""

from __future__ import annotations

import copy
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field

from .linux_device_roles import (
    LinuxDeviceRoleSelection,
    LinuxDeviceRoleStore,
    build_linux_role_selection,
)
from .linux_host_probe import LinuxDeviceInventory


@dataclass
class LinuxCameraAssignmentState:
    candidates: list[dict] = field(default_factory=list)
    serial_candidates: list[dict] = field(default_factory=list)
    serial_key: str | None = None
    scan_status: str = "idle"
    pending_start: dict | None = None
    workflow: str = "idle"
    launch_id: str | None = None


class LinuxCameraCoordinator:
    """Enumerate device identities only; never open or preview a camera."""

    def __init__(
        self,
        *,
        inventory_provider: Callable[[], LinuxDeviceInventory],
        role_store: LinuxDeviceRoleStore,
        role_presets: Sequence[str],
        start_callback: Callable[[Mapping[str, object], list[dict]], bool],
        log: Callable[[str], None],
        launch_id_factory: Callable[[], str] = lambda: uuid.uuid4().hex,
        clock: Callable[[], float] = time.monotonic,
        assignment_ttl: float = 300.0,
    ) -> None:
        if not all(
            callable(value)
            for value in (inventory_provider, start_callback, log, launch_id_factory, clock)
        ):
            raise TypeError("Linux camera coordinator dependencies must be callable")
        self.inventory_provider = inventory_provider
        self.role_store = role_store
        self.role_presets = tuple(role_presets)
        self.start_callback = start_callback
        self.log = log
        self.launch_id_factory = launch_id_factory
        self.clock = clock
        self.assignment_ttl = float(assignment_ttl)
        self.state = LinuxCameraAssignmentState()
        self.event_sink: Callable[[Mapping[str, object]], None] = lambda _event: None
        self._inventory = LinuxDeviceInventory(serial=(), cameras=())
        self._scan_completed_at: float | None = None

    def queue_start(self, recording_decision: Mapping[str, object]) -> bool:
        if self.state.pending_start is not None:
            return False
        launch_id = self.launch_id_factory()
        self.state.pending_start = {
            "recording_decision": copy.deepcopy(dict(recording_decision)),
            "launch_id": launch_id,
        }
        self.state.launch_id = launch_id
        if not self.start_scan():
            self.state.workflow = "failed"
            self.state.pending_start = None
            self.state.launch_id = None
            return False
        if self._roles_complete():
            self.log(
                "Saved Linux camera roles match the current device identities. "
                "Resuming server launch.\n"
            )
            return self.resume(launch_id, self._enabled_assignments())
        self.state.workflow = "awaiting_roles"
        self.log(
            "Linux camera roles need confirmation. Device identities were "
            "scanned without opening the cameras.\n"
        )
        return True

    def start_scan(self) -> bool:
        self._scan_completed_at = None
        try:
            inventory = self.inventory_provider()
        except Exception:
            self.state.scan_status = "failed"
            self.state.candidates = []
            self.state.serial_candidates = []
            self.state.serial_key = None
            return False
        if not isinstance(inventory, LinuxDeviceInventory):
            raise TypeError("inventory_provider must return LinuxDeviceInventory")
        self._inventory = inventory
        saved = self.role_store.load()
        saved_serial = saved.serial_key if saved is not None else None
        serial_keys = {candidate.key for candidate in inventory.serial}
        self.state.serial_key = (
            saved_serial if saved_serial in serial_keys else None
        )
        if saved_serial is None and len(inventory.serial) == 1:
            self.state.serial_key = inventory.serial[0].key
        self.state.serial_candidates = [
            {
                "key": candidate.key,
                "name": candidate.label,
                "path": candidate.path,
                "persistent": candidate.persistent,
            }
            for candidate in inventory.serial
        ]
        saved_roles = (
            {key: role for role, key in saved.camera_roles}
            if saved is not None
            else {}
        )
        self.state.candidates = [
            {
                "key": candidate.key,
                "name": candidate.label,
                "path": candidate.path,
                "role": saved_roles.get(candidate.key, "disabled"),
                "recognized": candidate.key in saved_roles,
                "preview_status": "unavailable",
                "persistent": candidate.persistent,
            }
            for candidate in inventory.cameras
        ]
        self._scan_completed_at = self.clock()
        self.state.scan_status = "succeeded" if self.state.candidates else "failed"
        if self.state.pending_start is None:
            self.state.workflow = "idle" if self.state.candidates else "failed"
        return bool(self.state.candidates)

    def apply_roles(
        self,
        launch_id: str | None,
        assignments: Sequence[Mapping[str, object]],
    ) -> dict[str, str | None]:
        pending = self.state.pending_start
        if pending is not None and pending.get("launch_id") != launch_id:
            return {"status": "rejected", "reason_code": "stale_camera_assignment"}
        if pending is None and launch_id is not None:
            return {"status": "rejected", "reason_code": "stale_camera_assignment"}
        if (
            self._scan_completed_at is None
            or self.clock() - self._scan_completed_at > self.assignment_ttl
        ):
            return {"status": "rejected", "reason_code": "camera_scan_expired"}
        saved = self.role_store.load()
        serial_key = self.state.serial_key
        try:
            selection = build_linux_role_selection(
                serial_key=serial_key,
                assignments=assignments,
                available_cameras=self._inventory.cameras,
            )
        except (TypeError, ValueError):
            return {"status": "rejected", "reason_code": "invalid_camera_assignment"}
        requested = {str(item.get("key")): item.get("role") for item in assignments}
        for candidate in self.state.candidates:
            candidate["role"] = requested[candidate["key"]]
            candidate["recognized"] = True
        try:
            self.role_store.save(selection, self._inventory)
        except ValueError:
            self.log(
                "Camera roles will be used for this session but cannot be "
                "remembered because a stable Linux device link is unavailable.\n"
            )
        if pending is None:
            return {"status": "succeeded"}
        self.log("Linux camera roles selected. Resuming server launch.\n")
        return (
            {"status": "succeeded"}
            if self.resume(str(launch_id), self._enabled_assignments())
            else {"status": "failed", "reason_code": "camera_role_resume_failed"}
        )

    def set_serial_key(self, serial_key: str) -> dict[str, str]:
        if not isinstance(serial_key, str) or serial_key not in {
            candidate.key for candidate in self._inventory.serial
        }:
            return {"status": "rejected", "reason_code": "invalid_serial_device"}
        self.state.serial_key = serial_key
        return {"status": "succeeded"}

    def cancel(self, launch_id: str | None = None, *, stop_scan: bool = False) -> bool:
        pending = self.state.pending_start
        if launch_id is not None and (
            pending is None or pending.get("launch_id") != launch_id
        ):
            return False
        self.state.pending_start = None
        self.state.launch_id = None
        self.state.workflow = "cancelled"
        if stop_scan:
            self.state.scan_status = "idle"
            self.state.candidates = []
            self.state.serial_candidates = []
            self.state.serial_key = None
            self._scan_completed_at = None
        return True

    def resume(self, launch_id: str, assignments: list[dict]) -> bool:
        pending = self.state.pending_start
        if pending is None or pending.get("launch_id") != launch_id:
            return False
        self.state.pending_start = None
        self.state.launch_id = None
        self.state.workflow = "resuming"
        launched = bool(
            self.start_callback(pending.get("recording_decision", {}), assignments)
        )
        self.state.workflow = "idle" if launched else "failed"
        return launched

    def stop_preview(self, *, fast: bool = False) -> None:
        del fast

    def apply_scan_event(self, _event: Mapping[str, object]) -> str:
        return "stale"

    def apply_probe_event(self, _event: Mapping[str, object]) -> str:
        return "stale"

    def _roles_complete(self) -> bool:
        enabled = [
            item for item in self.state.candidates if item.get("role") != "disabled"
        ]
        serial_ready = len(self._inventory.serial) <= 1 or self.state.serial_key is not None
        return serial_ready and bool(enabled) and all(
            item.get("recognized") and item.get("role") in self.role_presets
            for item in enabled
        ) and len({item["role"] for item in enabled}) == len(enabled)

    def _enabled_assignments(self) -> list[dict]:
        return [
            dict(candidate)
            for candidate in self.state.candidates
            if candidate.get("role") != "disabled"
        ]
