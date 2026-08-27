"""Windows-native camera index discovery helpers.

OpenCV exposes cameras by numerical index, while ``usbipd list`` exposes USB
BUSIDs.  Those two enumeration orders are independent, so callers must never
derive an OpenCV index from the position of an item in a usbipd listing.

This module contains no camera I/O.  The Windows snapshot worker performs the
bounded scan, while these helpers keep its resulting indexes explicit.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
import hashlib
import re


MAX_WINDOWS_CAMERA_INDICES = 8
_WINDOWS_CAMERA_KEY = re.compile(r"windows-index:([0-9]+)")


def parse_available_windows_indices(output: str, limit: int = MAX_WINDOWS_CAMERA_INDICES) -> list[int]:
    """Parse the deliberately small protocol emitted by the index probe.

    The probe is intentionally separate from preview capture: it only opens an
    OpenCV index long enough to establish that Windows currently exposes it,
    then releases it without reading or writing an image.  Treat malformed
    output as no result instead of guessing an index from a device-list order.
    """
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError("limit must be a positive integer")
    available = set()
    for line in str(output or "").splitlines():
        prefix, separator, value = line.partition("\t")
        if prefix != "AVAILABLE" or not separator or not value.isdecimal():
            continue
        index = int(value)
        if index < limit:
            available.add(index)
    return sorted(available)


def windows_index_candidates(indices: Iterable[int]) -> list[dict]:
    """Build role-assignment candidates directly from verified OpenCV indexes.

    These records intentionally use ``windows_index`` as their identity.  They
    must not be zipped to a usbipd listing: doing that recreates the ordering
    bug this module exists to avoid.
    """
    candidates = []
    seen = set()
    for index in indices:
        if isinstance(index, bool) or not isinstance(index, int) or index < 0:
            raise ValueError("camera indexes must be non-negative integers")
        if index in seen:
            continue
        seen.add(index)
        candidates.append(
            {
                "name": f"Windows Camera {index}",
                "windows_index": index,
                "camera_key": f"windows-index:{index}",
                "preview_id": windows_camera_preview_id(index),
            }
        )
    return candidates


def windows_camera_preview_id(index: int) -> str:
    """Return the safe, deterministic preview filename stem for an index."""
    if isinstance(index, bool) or not isinstance(index, int) or index < 0:
        raise ValueError("camera index must be a non-negative integer")
    key = f"windows-index:{index}".encode("utf-8")
    return hashlib.sha256(key).hexdigest()[:16]


def require_windows_index(camera: dict) -> int:
    """Return a validated explicit index from a saved camera assignment."""
    index = camera.get("windows_index")
    if isinstance(index, bool) or not isinstance(index, int) or index < 0:
        raise ValueError("camera assignment has no valid windows_index")
    return index


def saved_windows_role_assignments(
    saved_roles: Mapping[str, object], role_values: Iterable[str]
) -> list[dict]:
    """Return a complete, valid browser-role set stored by Windows index.

    Legacy USB identity keys and malformed entries are ignored.  Duplicate
    enabled roles make the saved browser assignment ambiguous, so callers must
    rescan instead of choosing an arbitrary camera.
    """
    if not isinstance(saved_roles, Mapping):
        return []
    allowed = set(role_values)
    assignments = []
    for key, role in saved_roles.items():
        match = _WINDOWS_CAMERA_KEY.fullmatch(key) if isinstance(key, str) else None
        if match is None or not isinstance(role, str) or role not in allowed:
            continue
        index = int(match.group(1))
        if index >= MAX_WINDOWS_CAMERA_INDICES:
            continue
        assignments.append({"role": role, "windows_index": index})

    assignments.sort(key=lambda item: item["windows_index"])
    if len({item["windows_index"] for item in assignments}) != len(assignments):
        return []
    enabled = [item for item in assignments if item["role"] != "disabled"]
    if not enabled or len({item["role"] for item in enabled}) != len(enabled):
        return []
    return assignments
