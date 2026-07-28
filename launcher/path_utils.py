import re


def to_wsl_path(path):
    """Convert Windows/WSL paths without spawning a conversion subprocess."""
    if not path:
        return path

    text = str(path)
    if text.startswith("/") and not text.startswith("//"):
        return text

    normalized = text.replace("\\", "/")
    unc_match = re.match(
        r"^//(?:wsl\.localhost|wsl\$)/[^/]+(?P<linux_path>/.*)$",
        normalized,
        flags=re.IGNORECASE,
    )
    if unc_match:
        return unc_match.group("linux_path")

    drive_match = re.match(r"^(?P<drive>[A-Za-z]):(?P<rest>/.*)?$", normalized)
    if drive_match:
        drive = drive_match.group("drive").lower()
        rest = drive_match.group("rest") or ""
        return f"/mnt/{drive}{rest}"

    return text
