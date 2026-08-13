"""Bounded, Tk-free SO-101 calibration maintenance."""

from __future__ import annotations

import json
import re
import shlex
import subprocess
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping


CALIBRATION_JOINT_ORDER = (
    "shoulder_pan",
    "shoulder_lift",
    "elbow_flex",
    "wrist_flex",
    "wrist_roll",
    "gripper",
)
CALIBRATION_FIELDS = frozenset(
    {"id", "drive_mode", "homing_offset", "range_min", "range_max"}
)
_FILENAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,119}\.json\Z")
_WSL_PATH = re.compile(r"/[A-Za-z0-9_./-]+\.json\Z")


def validate_calibration_document(content: object) -> dict[str, dict[str, int]]:
    """Validate and copy the exact six-joint LeRobot calibration schema."""
    if not isinstance(content, dict) or set(content) != set(CALIBRATION_JOINT_ORDER):
        raise ValueError("Calibration must contain the six SO-101 joints")
    normalized: dict[str, dict[str, int]] = {}
    for expected_id, joint in enumerate(CALIBRATION_JOINT_ORDER, start=1):
        values = content.get(joint)
        if not isinstance(values, dict) or set(values) != CALIBRATION_FIELDS:
            raise ValueError(f"Calibration fields are invalid for {joint}")
        if any(isinstance(value, bool) or not isinstance(value, int) for value in values.values()):
            raise ValueError(f"Calibration values must be integers for {joint}")
        if values["id"] != expected_id or values["drive_mode"] not in {0, 1}:
            raise ValueError(f"Calibration motor identity is invalid for {joint}")
        if not 0 <= values["range_min"] < values["range_max"] <= 4095:
            raise ValueError(f"Calibration range is invalid for {joint}")
        if not -8192 <= values["homing_offset"] <= 8192:
            raise ValueError(f"Calibration homing offset is invalid for {joint}")
        normalized[joint] = {field: values[field] for field in CALIBRATION_FIELDS}
    return normalized


@dataclass(frozen=True)
class CalibrationResult:
    status: str
    message: str
    filename: str = ""

    def as_dict(self) -> dict[str, str]:
        return {"status": self.status, "message": self.message, "filename": self.filename}


class CalibrationService:
    """Perform calibration reads and mutations through injected OS commands."""

    def __init__(
        self,
        *,
        runtime_dir: str | Path,
        wsl_home: str,
        to_wsl_path: Callable[[str], str],
        run_command: Callable[..., Any] = subprocess.run,
        shutdown_wsl: Callable[[], Any] | None = None,
    ) -> None:
        self._runtime_dir = Path(runtime_dir)
        self._calibration_root = (
            f"{wsl_home.rstrip('/')}/.cache/huggingface/lerobot/calibration/robots/so_follower"
        )
        self._to_wsl_path = to_wsl_path
        self._run = run_command
        self._shutdown = shutdown_wsl or self._default_shutdown
        self.state = CalibrationResult("idle", "Calibration maintenance is ready.")

    def _call(self, argv: list[str], timeout: float):
        return self._run(argv, capture_output=True, text=True, timeout=timeout)

    def _default_shutdown(self):
        return self._run(["wsl.exe", "--shutdown"], timeout=15)

    @staticmethod
    def _output(result: Any) -> str:
        return ((getattr(result, "stdout", "") or "") + "\n" + (getattr(result, "stderr", "") or "")).strip()

    def export(self) -> dict[str, object] | None:
        """Return one validated calibration document, or None when unavailable."""
        found = self._call(
            [
                "wsl.exe", "--", "bash", "-lc",
                f"find {shlex.quote(self._calibration_root)} -maxdepth 1 -type f "
                "-name '*.json' -print -quit 2>/dev/null",
            ],
            10,
        )
        path = (getattr(found, "stdout", "") or "").strip()
        if (
            getattr(found, "returncode", 1) != 0
            or not path.startswith(self._calibration_root + "/")
            or _WSL_PATH.fullmatch(path) is None
        ):
            return None
        filename = path.rsplit("/", 1)[-1]
        if _FILENAME.fullmatch(filename) is None:
            return None
        loaded = self._call(["wsl.exe", "--", "cat", "--", path], 10)
        raw = getattr(loaded, "stdout", "") or ""
        if getattr(loaded, "returncode", 1) != 0 or not 1 <= len(raw) <= 4096:
            return None
        try:
            content = validate_calibration_document(json.loads(raw))
        except (TypeError, ValueError, json.JSONDecodeError):
            return None
        return {"filename": filename, "content": content}

    def import_document(self, filename: object, content: object) -> CalibrationResult:
        if not isinstance(filename, str) or _FILENAME.fullmatch(filename) is None:
            raise ValueError("Calibration filename is invalid")
        normalized = validate_calibration_document(content)
        self._runtime_dir.mkdir(parents=True, exist_ok=True)
        temporary = self._runtime_dir / f"calibration_import_{uuid.uuid4().hex}.json"
        temporary.write_text(json.dumps(normalized, indent=4, allow_nan=False), encoding="utf-8")
        try:
            source = self._to_wsl_path(str(temporary))
            command = (
                "set -e; mkdir -p " + shlex.quote(self._calibration_root) + "; install -m 600 "
                + shlex.quote(source) + " "
                + shlex.quote(f"{self._calibration_root}/{filename}") + "; echo CALIBRATION_IMPORTED"
            )
            completed = self._call(["wsl.exe", "--", "bash", "-lc", command], 20)
            if getattr(completed, "returncode", 1) != 0 or "CALIBRATION_IMPORTED" not in self._output(completed):
                raise RuntimeError(self._output(completed) or "WSL calibration import failed")
            self._shutdown()
        finally:
            temporary.unlink(missing_ok=True)
        self.state = CalibrationResult("succeeded", f"Imported {filename}. WSL was restarted.", filename)
        return self.state

    def delete(self) -> CalibrationResult:
        """Delete only the SO-follower calibration documents; keep other cache data."""
        command = (
            "set -e; mkdir -p " + shlex.quote(self._calibration_root) + "; find "
            + shlex.quote(self._calibration_root)
            + " -maxdepth 1 -type f -name '*.json' -delete; echo CALIBRATION_DELETED"
        )
        completed = self._call(["wsl.exe", "--", "bash", "-lc", command], 20)
        if getattr(completed, "returncode", 1) != 0 or "CALIBRATION_DELETED" not in self._output(completed):
            raise RuntimeError(self._output(completed) or "WSL calibration deletion failed")
        self._shutdown()
        self.state = CalibrationResult("succeeded", "Calibration deleted. The next robot launch will recalibrate.")
        return self.state
