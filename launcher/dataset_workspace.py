"""Tk-free dataset library selection and import ownership."""

from __future__ import annotations

import json
import shutil
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable


@dataclass(frozen=True)
class DatasetWorkspaceResult:
    accepted: bool
    path: Path | None = None
    reason_code: str | None = None
    imported: bool = False


class DatasetWorkspaceService:
    """Own the bounded project dataset library and selected path."""

    def __init__(
        self,
        root: str | Path,
        *,
        copytree: Callable[..., object] = shutil.copytree,
        timestamp: Callable[[], str] | None = None,
        clock: Callable[[], float] = time.monotonic,
        max_entries: int = 100,
    ) -> None:
        self.root = Path(root).resolve()
        self._copytree = copytree
        self._timestamp = timestamp or (lambda: time.strftime("%Y%m%d_%H%M%S"))
        self._clock = clock
        self.max_entries = int(max_entries)
        if self.max_entries < 1:
            raise ValueError("max_entries must be positive")
        self._lock = threading.RLock()
        self._selected: Path | None = None
        self._library_cache: list[dict[str, object]] = []
        self._library_cache_until = 0.0

    @property
    def selected_path(self) -> Path | None:
        with self._lock:
            return self._selected

    def ensure_folders(self) -> Path:
        self.root.mkdir(parents=True, exist_ok=True)
        for category in ("recorded", "imported", "exports"):
            (self.root / category).mkdir(exist_ok=True)
        return self.root

    @staticmethod
    def _dataset_metadata(path: Path) -> tuple[int, float]:
        """Return cheap sorting metadata without loading dataset media."""
        try:
            modified_at = float(path.stat().st_mtime)
        except OSError:
            modified_at = 0.0
        try:
            info_path = path / "meta" / "info.json"
            if info_path.stat().st_size > 1_000_000:
                raise ValueError("dataset metadata is unexpectedly large")
            info = json.loads(info_path.read_text(encoding="utf-8"))
            episodes = info.get("total_episodes", 0) if isinstance(info, dict) else 0
            if isinstance(episodes, bool) or not isinstance(episodes, int) or episodes < 0:
                episodes = 0
        except (OSError, ValueError, json.JSONDecodeError):
            episodes = 0
        return episodes, modified_at

    def library(self) -> list[dict[str, object]]:
        with self._lock:
            if self._clock() < self._library_cache_until:
                return [dict(item) for item in self._library_cache]
        self.ensure_folders()
        items: list[dict[str, object]] = []
        try:
            for category in ("recorded", "imported"):
                category_root = self.root / category
                for item in sorted(category_root.iterdir(), key=lambda value: value.name.lower()):
                    if item.is_dir():
                        episodes, modified_at = self._dataset_metadata(item)
                        items.append({
                            "name": item.name,
                            "category": category,
                            "path": str(item.resolve()),
                            "episodes": episodes,
                            "modified_at": modified_at,
                        })
                        manifest_path = item / "meta" / "telerobot_fusion.json"
                        try:
                            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                            if isinstance(manifest, dict) and manifest.get("type") == "telerobot_dataset_fusion":
                                items[-1]["fused"] = True
                                items[-1]["fusion"] = manifest
                        except (OSError, ValueError, json.JSONDecodeError):
                            pass
                        if len(items) >= self.max_entries:
                            break
                if len(items) >= self.max_entries:
                    break
        except OSError:
            return []
        with self._lock:
            self._library_cache = [dict(item) for item in items]
            self._library_cache_until = self._clock() + 2.0
        return items

    def invalidate_cache(self) -> None:
        with self._lock:
            self._library_cache_until = 0.0

    def select(self, requested: str | Path) -> DatasetWorkspaceResult:
        try:
            selected = Path(requested).resolve()
            selected.relative_to(self.root)
        except (OSError, ValueError, TypeError):
            return DatasetWorkspaceResult(False, reason_code="dataset_not_in_library")
        allowed = {Path(item["path"]) for item in self.library()}
        if selected not in allowed:
            return DatasetWorkspaceResult(False, reason_code="dataset_not_in_library")
        if not selected.is_dir():
            return DatasetWorkspaceResult(False, reason_code="dataset_not_found")
        with self._lock:
            self._selected = selected
        return DatasetWorkspaceResult(True, path=selected)

    def import_path(self, requested: str | Path) -> DatasetWorkspaceResult:
        source = Path(requested).expanduser()
        if not source.is_absolute() or not source.is_dir():
            return DatasetWorkspaceResult(False, reason_code="dataset_not_found")
        source = source.resolve()
        destination_root = (self.ensure_folders() / "imported").resolve()
        try:
            source.relative_to(destination_root)
        except ValueError:
            pass
        else:
            return DatasetWorkspaceResult(False, reason_code="dataset_already_imported")

        destination = destination_root / source.name
        if destination.exists():
            destination = destination_root / f"{source.name}_{self._timestamp()}"
        try:
            self._copytree(source, destination)
        except (OSError, shutil.Error):
            return DatasetWorkspaceResult(False, reason_code="dataset_import_failed")
        destination = destination.resolve()
        with self._lock:
            self._selected = destination
            self._library_cache_until = 0.0
        return DatasetWorkspaceResult(True, path=destination, imported=True)

    def clear_selection(self) -> None:
        with self._lock:
            self._selected = None
