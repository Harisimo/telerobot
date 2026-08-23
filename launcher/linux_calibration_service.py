"""Bounded native Linux calibration document maintenance."""

from __future__ import annotations

import json
import os
import re
import uuid
from pathlib import Path

try:
    from .calibration_service import CalibrationResult, validate_calibration_document
except ImportError:  # pragma: no cover - direct imports from launcher/.
    from calibration_service import CalibrationResult, validate_calibration_document


_FILENAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,119}\.json\Z")


class LinuxCalibrationService:
    """Read or replace only SO-follower JSON files below one captured root."""

    def __init__(self, calibration_root: str | Path) -> None:
        self.root = Path(calibration_root).expanduser().resolve()
        self.state = CalibrationResult(
            "idle", "Calibration maintenance is ready."
        )

    def export(self) -> dict[str, object] | None:
        try:
            candidates = sorted(self.root.glob("*.json"), key=lambda path: path.name)
        except OSError:
            return None
        for path in candidates[:100]:
            if path.is_symlink() or _FILENAME.fullmatch(path.name) is None:
                continue
            try:
                if not path.is_file() or not 1 <= path.stat().st_size <= 4096:
                    continue
                content = validate_calibration_document(
                    json.loads(path.read_text(encoding="utf-8"))
                )
            except (OSError, TypeError, ValueError, json.JSONDecodeError):
                continue
            return {"filename": path.name, "content": content}
        return None

    def import_document(self, filename: object, content: object) -> CalibrationResult:
        if not isinstance(filename, str) or _FILENAME.fullmatch(filename) is None:
            raise ValueError("Calibration filename is invalid")
        normalized = validate_calibration_document(content)
        self.root.mkdir(parents=True, exist_ok=True)
        temporary = self.root / f".{uuid.uuid4().hex}.tmp"
        destination = self.root / filename
        try:
            temporary.write_text(
                json.dumps(normalized, indent=4, allow_nan=False),
                encoding="utf-8",
            )
            os.chmod(temporary, 0o600)
            temporary.replace(destination)
        finally:
            temporary.unlink(missing_ok=True)
        self.state = CalibrationResult(
            "succeeded", f"Imported {filename}.", filename
        )
        return self.state

    def delete(self) -> CalibrationResult:
        removed = 0
        try:
            candidates = tuple(self.root.glob("*.json"))[:1000]
        except OSError:
            candidates = ()
        for path in candidates:
            if _FILENAME.fullmatch(path.name) is None:
                continue
            try:
                path.unlink()
                removed += 1
            except FileNotFoundError:
                continue
        self.state = CalibrationResult(
            "succeeded",
            f"Deleted {removed} calibration file(s). The next robot launch will recalibrate.",
        )
        return self.state
