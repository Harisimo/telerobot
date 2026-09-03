"""Windows USB camera identity enumeration for saved-role topology checks.

A saved camera-role store silently survives USB topology changes: the same
Windows index can point at a different physical camera after a replug.  These
helpers enumerate the present USB camera instance ids through one read-only
PowerShell query (no admin rights, no third-party dependency) so the launcher
can detect that the topology changed since the roles were saved and force
preview/scan confirmation instead of trusting the stale mapping.

Every helper here is deliberately forgiving: enumeration failures return an
empty list so the feature degrades to the pre-existing behavior rather than
ever blocking startup.
"""

from __future__ import annotations

import subprocess
from typing import Callable, Sequence


CAMERA_IDENTITY_QUERY_COMMAND = (
    "Get-PnpDevice -PresentOnly | "
    "Where-Object { $_.Class -in 'Camera','Image' } | "
    "ForEach-Object { '{0}|{1}' -f $_.InstanceId, $_.FriendlyName }"
)


def build_camera_identity_query_command() -> list[str]:
    """Return the single-line, non-interactive PowerShell query argv."""
    return [
        "powershell",
        "-NoProfile",
        "-NonInteractive",
        "-Command",
        CAMERA_IDENTITY_QUERY_COMMAND,
    ]


def parse_camera_identity_listing(text: str) -> list[str]:
    """Return sorted unique instance ids from ``InstanceId|FriendlyName`` lines.

    Blank or malformed lines (no ``|`` separator, or an empty instance id) are
    skipped so partial PowerShell output still yields usable identities.
    """
    identities: set[str] = set()
    for line in str(text or "").splitlines():
        instance_id, separator, _friendly = line.partition("|")
        if not separator:
            continue
        instance_id = instance_id.strip()
        if instance_id:
            identities.add(instance_id)
    return sorted(identities)


def query_windows_camera_identities(
    command_runner: Callable[[list[str], float], object] | None = None,
    timeout: float = 10.0,
) -> list[str]:
    """Enumerate present Windows camera instance ids; [] on any failure.

    ``command_runner`` is injectable for tests and must accept
    ``(command, timeout)`` returning an object with ``returncode``/``stdout``.
    """
    command = build_camera_identity_query_command()
    try:
        if command_runner is None:
            completed = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=timeout,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        else:
            completed = command_runner(command, timeout)
        if int(getattr(completed, "returncode", 1)) != 0:
            return []
        return parse_camera_identity_listing(str(getattr(completed, "stdout", "")))
    except Exception:
        # Missing powershell, timeouts, weird exits: the identity check is a
        # best-effort diagnostic and never propagates to the launch path.
        return []


def camera_identities_changed(
    saved_ids: Sequence[str], present_ids: Sequence[str]
) -> tuple[bool, list[str], list[str]]:
    """Return (changed, removed, added) sorted diffs of two identity sets.

    An empty saved or present side means "unknown", never "changed": the
    topology check must not block startup on missing or failed enumeration.
    """
    saved = sorted({str(item).strip() for item in saved_ids or () if str(item).strip()})
    present = sorted(
        {str(item).strip() for item in present_ids or () if str(item).strip()}
    )
    if not saved or not present:
        return (False, [], [])
    present_set = set(present)
    saved_set = set(saved)
    removed = [item for item in saved if item not in present_set]
    added = [item for item in present if item not in saved_set]
    return (bool(removed or added), removed, added)
