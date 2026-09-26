"""Tk-free browser camera assignment workflow coordinator."""

from __future__ import annotations

import copy
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Callable, Mapping, Sequence

from .windows_camera_identities import camera_identities_changed
from .windows_camera_runtime import CameraAssignmentState


class BrowserCameraCoordinator:
    """Own probe/preview assignment state and produce data-only worker events."""

    def __init__(
        self,
        *,
        runtime_dir: Path,
        snapshot_script: Path,
        root_dir: Path,
        max_indices: int,
        role_presets: Sequence[str],
        selected_profile: Callable[[], tuple[int, int, int]],
        load_roles: Callable[[], Mapping[str, str]],
        saved_assignments: Callable[[Mapping[str, str], Sequence[str]], list[dict]],
        windows_candidates: Callable[[Sequence[int]], list[dict]],
        preview_id: Callable[[int], str],
        role_key: Callable[[Mapping[str, object]], str],
        require_index: Callable[[Mapping[str, object]], int],
        parse_indices: Callable[[str], list[int]],
        save_roles: Callable[[Sequence[Mapping[str, object]]], None],
        event_sink: Callable[[Mapping[str, object]], None],
        start_callback: Callable[[Mapping[str, object], list[dict]], bool],
        log: Callable[[str], None],
        scan_starter: Callable[[], bool] | None = None,
        probe_starter: Callable[[Sequence[Mapping[str, object]]], bool] | None = None,
        resume_starter: Callable[[str], bool] | None = None,
        state: CameraAssignmentState | None = None,
        process_factory: Callable[..., object] | None = None,
        thread_factory: Callable[..., object] | None = None,
        clock: Callable[[], float] = time.monotonic,
        launch_id_factory: Callable[[], str] = lambda: uuid.uuid4().hex,
        executable: str = sys.executable,
        creationflags: int = 0,
        assignment_ttl: float = 300.0,
        camera_identity_enumeration: Callable[[], Sequence[str]] | None = None,
        save_camera_identities: Callable[[Sequence[str]], None] | None = None,
        load_camera_identities: Callable[[], Sequence[str]] | None = None,
    ) -> None:
        self.state = state or CameraAssignmentState()
        self.runtime_dir = Path(runtime_dir)
        self.snapshot_script = Path(snapshot_script)
        self.root_dir = Path(root_dir)
        self.max_indices = int(max_indices)
        self.role_presets = tuple(role_presets)
        self.selected_profile = selected_profile
        self.load_roles = load_roles
        self.saved_assignments = saved_assignments
        self.windows_candidates = windows_candidates
        self.preview_id = preview_id
        self.role_key = role_key
        self.require_index = require_index
        self.parse_indices = parse_indices
        self.save_roles = save_roles
        self.event_sink = event_sink
        self.start_callback = start_callback
        self.log = log
        self.scan_starter = scan_starter or self.start_scan
        self.probe_starter = probe_starter or self.start_index_probe
        self.resume_starter = resume_starter or (
            lambda launch_id: self.resume(launch_id, self.state.pending_roles())
        )
        self.process_factory = process_factory or subprocess.Popen
        self.thread_factory = thread_factory or threading.Thread
        self.clock = clock
        self.launch_id_factory = launch_id_factory
        self.executable = executable
        self.creationflags = creationflags
        self.assignment_ttl = float(assignment_ttl)
        # Optional camera USB-identity sidecar.  All three default to None so
        # the topology check is fully off and behavior is unchanged unless the
        # launcher wires every callable.
        self.camera_identity_enumeration = camera_identity_enumeration
        self.save_camera_identities = save_camera_identities
        self.load_camera_identities = load_camera_identities

    def queue_start(self, recording_decision: Mapping[str, object]) -> bool:
        if self.state.pending_start is not None:
            return False
        launch_id = self.launch_id_factory()
        self.state.pending_start = {
            "recording_decision": copy.deepcopy(dict(recording_decision)),
            "launch_id": launch_id,
        }
        self.state.launch_id = launch_id
        self.state.workflow = "scanning"
        self.state.scan_status = "running"
        self.state.candidates = []
        remembered = self.saved_assignments(self.load_roles(), self.role_presets)
        self.state.expected_roles = frozenset(
            str(item.get("role"))
            for item in remembered
            if item.get("role") != "disabled"
        )
        if (
            remembered
            and not self._saved_camera_topology_changed()
            and self.probe_starter(remembered)
        ):
            self.log("Checking saved Windows camera roles before preview capture.\n")
            return True
        if self.scan_starter():
            self.log(
                "Camera roles need confirmation. Capturing Windows camera "
                "previews before server launch.\n"
            )
            return True
        self.state.scan_status = "failed"
        self.state.workflow = "failed"
        self.state.pending_start = None
        self.state.launch_id = None
        self.log(
            "Camera identification could not start. No robot, WSL, or USB "
            "setup was attempted. Try scanning cameras again.\n"
        )
        return False

    def _save_present_camera_identities(self) -> None:
        """Best-effort sidecar snapshot of present camera identities.

        Never blocks or fails the role save: an empty or raised enumeration
        simply leaves the previous sidecar (if any) untouched.
        """
        if self.camera_identity_enumeration is None or self.save_camera_identities is None:
            return
        try:
            identities = list(self.camera_identity_enumeration())
        except Exception:
            return
        if not identities:
            return
        try:
            self.save_camera_identities(identities)
        except Exception:
            pass

    def _saved_camera_topology_changed(self) -> bool:
        """True only when saved and enumerated identities both exist and differ.

        Any unknown side (unwired feature, unreadable store, failed or empty
        enumeration) keeps the existing saved-role probe fast path intact.
        """
        if (
            self.camera_identity_enumeration is None
            or self.save_camera_identities is None
            or self.load_camera_identities is None
        ):
            return False
        try:
            saved = list(self.load_camera_identities())
        except Exception:
            return False
        if not saved:
            return False
        try:
            present = list(self.camera_identity_enumeration())
        except Exception:
            return False
        if not present:
            return False
        changed, removed, added = camera_identities_changed(saved, present)
        if changed:
            self.log("⚠️ Windows camera connections changed; confirming saved roles.\n")
            self.log(
                f"[camera-identities] Identity changes since saved roles "
                f"(removed: {removed}; added: {added}).\n"
            )
        return changed

    def stop_preview(self, *, fast: bool = False) -> None:
        process = self.state.preview_process
        self.state.preview_process = None
        if process is None:
            return
        try:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=0.25 if fast else 2)
        except Exception:
            try:
                process.kill()
            except Exception:
                pass
        self.state.preview_released_at = self.clock()

    def start_scan(self) -> bool:
        self.stop_preview()
        generation = self.state.next_generation(self.state.pending_start)
        preview_dir = self.runtime_dir / "camera_previews"
        preview_dir.mkdir(exist_ok=True)
        for path in preview_dir.glob("*.jpg"):
            try:
                path.unlink()
            except OSError:
                pass
        width, height, _fps = self.selected_profile()
        command = [
            self.executable,
            str(self.snapshot_script),
            "--output-dir", str(preview_dir),
            "--width", str(width),
            "--height", str(height),
            "--scan-indices", str(self.max_indices),
        ]
        try:
            process = self.process_factory(
                command,
                cwd=str(self.root_dir),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=self.creationflags,
            )
        except Exception:
            self.state.scan_status = "failed"
            return False
        self.state.preview_process = process

        def wait_for_scan():
            timed_out = False
            exit_code = None
            try:
                exit_code = process.wait(timeout=45)
            except Exception:
                timed_out = True
                try:
                    process.kill()
                except Exception:
                    pass
            self.event_sink({
                "type": "camera_scan_finished",
                "process": process,
                "generation": generation,
                "preview_dir": preview_dir,
                "timed_out": timed_out,
                "exit_code": exit_code,
            })

        self.thread_factory(target=wait_for_scan, daemon=True).start()
        return True

    def start_index_probe(self, assignments: Sequence[Mapping[str, object]]) -> bool:
        try:
            expected = sorted({self.require_index(item) for item in assignments})
        except (AttributeError, ValueError):
            return False
        if not expected:
            return False
        self.stop_preview()
        generation = self.state.next_generation(self.state.pending_start)
        command = [
            self.executable,
            str(self.snapshot_script),
            "--output-dir", str(self.runtime_dir / "camera_previews"),
            "--width", "160", "--height", "120",
            "--probe-indices", str(self.max_indices),
        ]
        try:
            process = self.process_factory(
                command,
                cwd=str(self.root_dir),
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                creationflags=self.creationflags,
            )
        except Exception:
            return False
        self.state.preview_process = process

        def wait_for_probe():
            output = ""
            timed_out = False
            exit_code = None
            try:
                output, _stderr = process.communicate(timeout=20)
                exit_code = getattr(process, "returncode", None)
            except Exception:
                timed_out = True
                try:
                    process.kill()
                    output, _stderr = process.communicate(timeout=2)
                except Exception:
                    pass
            self.event_sink({
                "type": "camera_probe_finished",
                "process": process,
                "generation": generation,
                "output": output,
                "expected": tuple(expected),
                "assignments": tuple(dict(item) for item in assignments),
                "timed_out": timed_out,
                "exit_code": exit_code,
            })

        self.thread_factory(target=wait_for_probe, daemon=True).start()
        return True

    def apply_scan_event(self, event: Mapping[str, object]) -> str:
        process, generation = event["process"], int(event["generation"])
        if not self.state.accepts_event(process, generation):
            return "stale"
        self.state.complete_scan(generation, self.clock())
        preview_dir = Path(event["preview_dir"])
        if event.get("timed_out") or event.get("exit_code") not in (None, 0):
            self.state.candidates = []
            self.state.scan_status = "failed"
            pending = self.state.pending_start
            if pending and pending.get("scan_generation") == generation:
                self.state.workflow = "failed"
                self.state.pending_start = None
                self.state.launch_id = None
            for path in preview_dir.glob("*.jpg"):
                try:
                    path.unlink()
                except OSError:
                    pass
            return "failed"
        available = [
            index for index in range(self.max_indices)
            if (preview_dir / f"{self.preview_id(index)}.jpg").is_file()
        ]
        saved = self.load_roles()
        self.state.candidates = []
        for camera in self.windows_candidates(available):
            key = self.role_key(camera)
            self.state.candidates.append({
                **camera,
                "key": key,
                "role": saved.get(key, "disabled"),
                "recognized": key in saved,
                "preview_status": "ready",
            })
        if not self.state.candidates:
            self.state.scan_status = "failed"
            if self.state.pending_start:
                self.state.workflow = "failed"
                self.state.pending_start = None
                self.state.launch_id = None
            return "failed"
        self.state.scan_status = "succeeded"
        pending = self.state.pending_start
        if pending and pending.get("scan_generation") == generation:
            candidate_roles = frozenset(
                str(item.get("role"))
                for item in self.state.candidates
                if item.get("role") != "disabled"
            )
            if (
                self.state.roles_are_complete(self.state.candidates, self.role_presets)
                and self.state.expected_roles.issubset(candidate_roles)
            ):
                self.log(
                    "Saved camera roles match the scanned cameras. "
                    "Resuming server launch.\n"
                )
                self.resume_starter(str(pending["launch_id"]))
                return "resumed"
            self.state.workflow = "awaiting_roles"
        return "awaiting_roles"

    def apply_probe_event(self, event: Mapping[str, object]) -> str:
        process, generation = event["process"], int(event["generation"])
        if not self.state.accepts_event(process, generation):
            return "stale"
        self.state.preview_process = None
        self.state.preview_released_at = self.clock()
        available = self.parse_indices(str(event.get("output", "")))
        if event.get("timed_out") or event.get("exit_code") not in (None, 0):
            pending = self.state.pending_start
            self.state.scan_status = "failed"
            self.state.workflow = "failed" if pending and pending.get("scan_generation") == generation else self.state.workflow
            if pending and pending.get("scan_generation") == generation:
                self.state.pending_start = None
                self.state.launch_id = None
            return "failed"
        expected = list(event["expected"])
        assignments = [dict(item) for item in event["assignments"]]
        if available != expected:
            # This is a technical transition detail. The supervisor emits a
            # concise actionable warning for normal mode when the topology
            # actually changed, while Debug Mode retains this full trace.
            self.log(
                "[camera-identities] Windows camera availability changed. "
                "Capturing previews for role confirmation.\n"
            )
            if self.scan_starter():
                return "scan_started"
            self.state.scan_status = "failed"
            self.state.workflow = "failed"
            self.state.pending_start = None
            self.state.launch_id = None
            return "failed"
        roles = {self.require_index(item): item["role"] for item in assignments}
        self.state.candidates = [
            {
                **camera,
                "key": self.role_key(camera),
                "role": roles[camera["windows_index"]],
                "recognized": True,
                "preview_status": "not_required",
            }
            for camera in self.windows_candidates(available)
        ]
        self.state.scan_status = "succeeded"
        self.state.completed_generation = generation
        self.state.completed_at = self.clock()
        pending = self.state.pending_start
        if pending and pending.get("scan_generation") == generation:
            self.log(
                "Saved camera roles match the available Windows camera "
                "indexes. Skipping previews and resuming server launch.\n"
            )
            self.resume_starter(str(pending["launch_id"]))
            return "resumed"
        return "succeeded"

    def apply_roles(
        self, launch_id: str | None, assignments: Sequence[Mapping[str, object]]
    ) -> dict[str, str | None]:
        pending = self.state.pending_start
        if pending is not None and pending.get("launch_id") != launch_id:
            return {"status": "rejected", "reason_code": "stale_camera_assignment"}
        if pending is None and launch_id is not None:
            return {"status": "rejected", "reason_code": "stale_camera_assignment"}
        if pending is not None and not self.state.scan_is_fresh(
            pending, self.assignment_ttl, self.clock()
        ):
            self.state.workflow = "awaiting_roles"
            return {"status": "rejected", "reason_code": "camera_scan_expired"}
        requested = {str(item.get("key")): item.get("role") for item in assignments}
        candidates = {str(item.get("key")): item for item in self.state.candidates}
        enabled = [role for role in requested.values() if role != "disabled"]
        if set(requested) != set(candidates) or not candidates:
            return {"status": "rejected", "reason_code": "camera_scan_stale"}
        if (
            any(role not in self.role_presets for role in requested.values())
            or not enabled
            or len(enabled) != len(set(enabled))
        ):
            return {"status": "rejected", "reason_code": "invalid_camera_assignment"}
        selected = [
            {
                **candidate,
                "role": requested[key],
            }
            for key, candidate in candidates.items()
        ]
        pending_roles = [
            {
                "role": camera["role"],
                "busid": camera.get("busid"),
                "vidpid": camera.get("vidpid", ""),
                "usb_name": camera.get("usb_name", ""),
                "windows_index": camera.get("windows_index"),
            }
            for camera in selected
        ]
        self.state.candidates = selected
        self.save_roles(pending_roles)
        self._save_present_camera_identities()
        if pending is None:
            return {"status": "succeeded"}
        self.log(
            "Camera roles saved. Resuming the requested server launch.\n"
        )
        launched = self.resume_starter(str(launch_id))
        if launched:
            return {"status": "succeeded"}
        return {"status": "failed", "reason_code": "camera_role_resume_failed"}

    def cancel(self, launch_id: str | None = None, *, stop_scan: bool = False) -> bool:
        pending = self.state.pending_start
        if launch_id is not None and (
            not pending or pending.get("launch_id") != launch_id
        ):
            return False
        self.state.pending_start = None
        self.state.workflow = "cancelled"
        self.state.launch_id = None
        if stop_scan:
            self.stop_preview(fast=True)
            self.state.scan_status = "idle"
            self.state.candidates = []
        return True

    def resume(self, launch_id: str, assignments: list[dict]) -> bool:
        pending = self.state.pending_start
        if not pending or pending.get("launch_id") != launch_id:
            return False
        self.state.pending_start = None
        self.state.launch_id = None
        self.state.workflow = "resuming"
        launched = bool(
            self.start_callback(pending.get("recording_decision", {}), assignments)
        )
        self.state.workflow = "idle" if launched else "failed"
        return launched
