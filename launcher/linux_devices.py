"""Pure Linux serial and V4L2 device identity helpers.

The functions in this module perform no filesystem or hardware I/O.  A future
Linux platform adapter will supply verified device nodes and ``readlink``
results.  Keeping normalization and selection pure makes enumeration changes,
stale links, and ambiguous devices testable without touching ``/dev``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
import posixpath
import re


_SERIAL_NODE = re.compile(r"/dev/(ttyACM|ttyUSB)([0-9]+)")
_VIDEO_NODE = re.compile(r"/dev/video([0-9]+)")
_VIDEO_LINK_INDEX = re.compile(r".+-video-index([0-9]+)")


class LinuxDeviceSelectionError(ValueError):
    """Base error for a fail-closed Linux device selection."""


class MissingLinuxDeviceError(LinuxDeviceSelectionError):
    """The requested device is absent or a saved identity is stale."""


class AmbiguousLinuxDeviceError(LinuxDeviceSelectionError):
    """More than one device is available and none was selected explicitly."""


@dataclass(frozen=True)
class LinuxSerialCandidate:
    """One verified serial device with its preferred launch path."""

    key: str
    path: str
    resolved_path: str
    label: str
    identity_source: str

    @property
    def persistent(self) -> bool:
        return self.identity_source == "by-id"


@dataclass(frozen=True)
class LinuxCameraCandidate:
    """One V4L2 capture node with its preferred launch path."""

    key: str
    path: str
    resolved_path: str
    label: str
    identity_source: str
    video_index: int

    @property
    def persistent(self) -> bool:
        return self.identity_source in {"by-id", "by-path"}


def _normalize_nodes(paths: Iterable[object], pattern: re.Pattern[str]) -> set[str]:
    normalized = set()
    for value in paths:
        if not isinstance(value, str):
            continue
        path = posixpath.normpath(value.strip())
        if pattern.fullmatch(path):
            normalized.add(path)
    return normalized


def _resolve_link_target(
    link: object,
    target: object,
    *,
    expected_parent: str,
    target_pattern: re.Pattern[str],
) -> tuple[str, str] | None:
    if not isinstance(link, str) or not isinstance(target, str):
        return None
    normalized_link = posixpath.normpath(link.strip())
    if posixpath.dirname(normalized_link) != expected_parent:
        return None
    basename = posixpath.basename(normalized_link)
    if not basename or basename.startswith("."):
        return None
    raw_target = target.strip()
    if not raw_target:
        return None
    normalized_target = posixpath.normpath(
        raw_target
        if raw_target.startswith("/")
        else posixpath.join(expected_parent, raw_target)
    )
    if not target_pattern.fullmatch(normalized_target):
        return None
    return normalized_link, normalized_target


def _serial_sort_key(path: str) -> tuple[int, int, str]:
    match = _SERIAL_NODE.fullmatch(path)
    if match is None:
        return 2, 0, path
    family, index = match.groups()
    return (0 if family == "ttyACM" else 1), int(index), path


def _video_sort_key(path: str) -> tuple[int, str]:
    match = _VIDEO_NODE.fullmatch(path)
    return (int(match.group(1)), path) if match is not None else (2**31, path)


def build_serial_candidates(
    by_id_links: Mapping[object, object],
    serial_devices: Iterable[object],
) -> tuple[LinuxSerialCandidate, ...]:
    """Build deterministic serial candidates, preferring stable by-id links.

    ``serial_devices`` must be the caller's verified character-device listing.
    Stale or malformed links are ignored. A fallback node already represented
    by a stable link is never returned a second time.
    """
    if not isinstance(by_id_links, Mapping):
        raise TypeError("by_id_links must be a mapping")
    available = _normalize_nodes(serial_devices, _SERIAL_NODE)
    candidates: list[LinuxSerialCandidate] = []
    represented = set()

    resolved_links = []
    for link, target in by_id_links.items():
        resolved = _resolve_link_target(
            link,
            target,
            expected_parent="/dev/serial/by-id",
            target_pattern=_SERIAL_NODE,
        )
        if resolved is not None:
            resolved_links.append(resolved)

    for link, target in sorted(resolved_links):
        if target not in available or target in represented:
            continue
        represented.add(target)
        candidates.append(
            LinuxSerialCandidate(
                key=f"linux-serial:{link}",
                path=link,
                resolved_path=target,
                label=posixpath.basename(link),
                identity_source="by-id",
            )
        )

    for path in sorted(available - represented, key=_serial_sort_key):
        candidates.append(
            LinuxSerialCandidate(
                key=f"linux-serial:{path}",
                path=path,
                resolved_path=path,
                label=posixpath.basename(path),
                identity_source="session",
            )
        )
    return tuple(candidates)


def _resolved_camera_links(
    links: Mapping[object, object],
    *,
    parent: str,
    source: str,
    available: set[str],
) -> tuple[list[tuple[str, str, str]], set[str]]:
    if not isinstance(links, Mapping):
        raise TypeError(f"{source}_links must be a mapping")
    capture_links = []
    companion_nodes = set()
    for link, target in links.items():
        resolved = _resolve_link_target(
            link,
            target,
            expected_parent=parent,
            target_pattern=_VIDEO_NODE,
        )
        if resolved is None:
            continue
        normalized_link, normalized_target = resolved
        if normalized_target not in available:
            continue
        index_match = _VIDEO_LINK_INDEX.fullmatch(posixpath.basename(normalized_link))
        if index_match is None:
            continue
        if int(index_match.group(1)) == 0:
            capture_links.append((normalized_link, normalized_target, source))
        else:
            companion_nodes.add(normalized_target)
    return capture_links, companion_nodes


def build_camera_candidates(
    by_id_links: Mapping[object, object],
    by_path_links: Mapping[object, object],
    video_devices: Iterable[object],
) -> tuple[LinuxCameraCandidate, ...]:
    """Build V4L2 capture candidates in by-id, by-path, then session order.

    Only ``video-index0`` stable links are capture candidates. Nodes identified
    as companion ``video-index1`` (or higher) endpoints are excluded from the
    volatile ``/dev/videoN`` fallback list.
    """
    available = _normalize_nodes(video_devices, _VIDEO_NODE)
    by_id, id_companions = _resolved_camera_links(
        by_id_links,
        parent="/dev/v4l/by-id",
        source="by-id",
        available=available,
    )
    by_path, path_companions = _resolved_camera_links(
        by_path_links,
        parent="/dev/v4l/by-path",
        source="by-path",
        available=available,
    )
    candidates: list[LinuxCameraCandidate] = []
    represented = set()

    for link, target, source in sorted(by_id) + sorted(by_path):
        if target in represented:
            continue
        represented.add(target)
        match = _VIDEO_NODE.fullmatch(target)
        candidates.append(
            LinuxCameraCandidate(
                key=f"linux-camera:{link}",
                path=link,
                resolved_path=target,
                label=posixpath.basename(link),
                identity_source=source,
                video_index=int(match.group(1)),
            )
        )

    excluded_fallbacks = represented | id_companions | path_companions
    for path in sorted(available - excluded_fallbacks, key=_video_sort_key):
        match = _VIDEO_NODE.fullmatch(path)
        candidates.append(
            LinuxCameraCandidate(
                key=f"linux-camera:{path}",
                path=path,
                resolved_path=path,
                label=posixpath.basename(path),
                identity_source="session",
                video_index=int(match.group(1)),
            )
        )
    return tuple(candidates)


def _select_candidate(
    candidates: Sequence[object],
    saved_key: str | None,
    *,
    kind: str,
):
    if saved_key is not None:
        if not isinstance(saved_key, str) or not saved_key.strip():
            raise MissingLinuxDeviceError(f"Saved {kind} identity is invalid")
        matches = [
            candidate
            for candidate in candidates
            if saved_key in {candidate.key, candidate.path}
        ]
        if len(matches) != 1:
            raise MissingLinuxDeviceError(
                f"Saved {kind} device is no longer available"
            )
        return matches[0]
    if not candidates:
        raise MissingLinuxDeviceError(f"No Linux {kind} device is available")
    if len(candidates) != 1:
        raise AmbiguousLinuxDeviceError(
            f"Multiple Linux {kind} devices are available; select one explicitly"
        )
    return candidates[0]


def select_serial_candidate(
    candidates: Sequence[LinuxSerialCandidate], saved_key: str | None = None
) -> LinuxSerialCandidate:
    """Resolve a saved serial identity, or auto-select only one candidate."""
    return _select_candidate(candidates, saved_key, kind="serial")


def select_camera_candidate(
    candidates: Sequence[LinuxCameraCandidate], saved_key: str | None = None
) -> LinuxCameraCandidate:
    """Resolve a saved camera identity, or auto-select only one candidate."""
    return _select_candidate(candidates, saved_key, kind="camera")
