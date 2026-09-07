"""Transactional lifecycle for optional LeRobot policy environments.

The service deliberately owns only the optional environment root and its tiny
state records.  It does not own Hugging Face caches, datasets, checkpoints,
calibration, or the core TeLeRobot environment.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import shutil
import stat
import threading
import uuid
from dataclasses import dataclass
from typing import Callable, Mapping, Protocol, Sequence


LEROBOT_VERSION = "0.6.1"
REVIEWED_LOCK_SHA256 = "3202adcdd5cbcddf3cefe26c1e50dd3e67c902a18c06ab52ae9b5491d1383aad"
STATE_VERSION = 2
_FAMILY_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_DISTRO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_IMPORT_CHECK = (
    "import importlib; from importlib.metadata import version; "
    "assert version('lerobot') == '0.6.1'; "
    "missing=[]\n"
    "for name in MODULES:\n"
    "    try: importlib.import_module(name)\n"
    "    except Exception as exc: missing.append(name + ': ' + type(exc).__name__)\n"
    "assert not missing, 'missing modules: ' + ', '.join(missing)"
)


@dataclass(frozen=True)
class OptionalPolicyTarget:
    """Reviewed, immutable installation metadata for one dependency family."""

    family: str
    lerobot_extra: str
    lock_relative_path: str = "install/requirements-wsl-lock.txt"
    lerobot_version: str = LEROBOT_VERSION
    health_modules: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not _FAMILY_RE.fullmatch(self.family):
            raise ValueError("Invalid optional policy family")
        if not _FAMILY_RE.fullmatch(self.lerobot_extra):
            raise ValueError("Invalid LeRobot extra")
        if self.lock_relative_path != "install/requirements-wsl-lock.txt":
            raise ValueError("Optional policy locks must use the reviewed WSL lock")
        if self.lerobot_version != LEROBOT_VERSION:
            raise ValueError("Optional policy environments require LeRobot 0.6.1")
        if not isinstance(self.health_modules, tuple) or not self.health_modules or any(
            not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", name)
            for name in self.health_modules
        ):
            raise ValueError("Optional policy health modules are invalid")

    @property
    def target_fingerprint(self) -> str:
        """Stable identity of the reviewed install and health contract."""
        payload = json.dumps({
            "family": self.family,
            "lerobot_extra": self.lerobot_extra,
            "lerobot_version": self.lerobot_version,
            "lock_relative_path": self.lock_relative_path,
            "lock_sha256": REVIEWED_LOCK_SHA256,
            "health_modules": list(self.health_modules),
        }, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()


@dataclass(frozen=True)
class PolicyEnvironmentStatus:
    family: str
    status: str
    message: str
    progress: int = 0
    environment_path: str | None = None
    weights_status: str | None = None
    weights_error: str | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "family": self.family,
            "status": self.status,
            "message": self.message,
            "progress": self.progress,
            "weights_status": self.weights_status,
        }


@dataclass(frozen=True)
class LifecycleResult:
    accepted: bool
    reason_code: str | None = None
    message: str | None = None


class EnvironmentOperations(Protocol):
    """Filesystem boundary used by the OS-neutral lifecycle service."""

    root: str

    def ensure_layout(self) -> None: ...
    def environment_path(self, family: str) -> str: ...
    def staging_path(self, family: str, operation_id: str) -> str: ...
    def state_path(self, family: str) -> str: ...
    def read_state(self, family: str) -> Mapping[str, object] | None: ...
    def write_state(self, family: str, state: Mapping[str, object]) -> None: ...
    def delete_state(self, family: str) -> None: ...
    def environment_exists(self, path: str) -> bool: ...
    def validate_environment_path(self, path: str) -> None: ...
    def publish(self, staging: str, target: str) -> object: ...
    def commit_publish(self, token: object) -> None: ...
    def rollback_publish(self, token: object, target: str) -> None: ...
    def remove_environment(self, path: str) -> None: ...
    def cleanup_staging(self, path: str) -> None: ...
    def cleanup_stale_staging(self, family: str) -> None: ...


def _safe_child(root: Path, candidate: Path, *, label: str) -> Path:
    root = root.resolve(strict=False)
    candidate = candidate.expanduser()
    if not candidate.is_absolute():
        candidate = root / candidate
    resolved = candidate.resolve(strict=False)
    if resolved == root or root not in resolved.parents:
        raise ValueError(f"Refusing {label} outside the optional environment root")
    if resolved == Path.home().resolve(strict=False):
        raise ValueError(f"Refusing {label} at the home directory")
    current = candidate
    while current != root:
        if current.exists() and current.is_symlink():
            raise ValueError(f"Refusing symlinked {label}")
        current = current.parent
    return resolved


def _has_reparse_point(path: Path) -> bool:
    try:
        attributes = int(getattr(path.stat(), "st_file_attributes", 0))
    except OSError:
        return False
    return bool(attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


class LocalEnvironmentOperations:
    """Validated local filesystem operations for native Linux and tests."""

    def __init__(
        self,
        root: str | Path,
        *,
        source_root: str | Path | None = None,
    ) -> None:
        raw_root = Path(root).expanduser()
        if raw_root.exists() and (raw_root.is_symlink() or _has_reparse_point(raw_root)):
            raise ValueError("Optional environment root cannot be linked")
        self._root = raw_root.resolve(strict=False)
        self._source_root = (
            Path(source_root).expanduser().resolve(strict=False)
            if source_root is not None
            else None
        )
        if self._root == Path.home().resolve(strict=False):
            raise ValueError("Optional environment root cannot be home")
        if self._source_root is not None and self._root == self._source_root:
            raise ValueError("Optional environment root cannot be the source tree")
        self._root_identity: tuple[int, int] | None = None
        if raw_root.exists():
            if not raw_root.is_dir():
                raise ValueError("Optional environment root must be a directory")
            self._root_identity = self._stat_identity()

    @property
    def root(self) -> str:
        return str(self._root)

    def ensure_layout(self) -> None:
        self._revalidate_root(allow_missing=True)
        self._root.mkdir(parents=True, exist_ok=True)
        self._revalidate_root()
        for name in ("environments", "state", "staging"):
            path = self._root / name
            path.mkdir(parents=True, exist_ok=True)
            if (
                not path.is_dir()
                or path.is_symlink()
                or _has_reparse_point(path)
                or path.resolve(strict=False) != self._root / name
            ):
                raise ValueError("Optional environment layout contains a link")

    def environment_path(self, family: str) -> str:
        self._validate_family(family)
        return str(_safe_child(self._root / "environments", Path(family), label="environment"))

    def staging_path(self, family: str, operation_id: str) -> str:
        self._validate_family(family)
        if not re.fullmatch(r"[0-9a-f]{32}", operation_id):
            raise ValueError("Invalid staging operation id")
        return str(_safe_child(self._root / "staging", Path(f"{family}-{operation_id}"), label="staging path"))

    def state_path(self, family: str) -> str:
        self._validate_family(family)
        return str(_safe_child(self._root / "state", Path(f"{family}.json"), label="state path"))

    def read_state(self, family: str) -> Mapping[str, object] | None:
        self._revalidate_root(allow_missing=True)
        if not self._root.exists():
            return None
        self._revalidate_layout(require_all=False)
        path = Path(self.state_path(family))
        if not path.is_file() or path.is_symlink() or _has_reparse_point(path):
            return None
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return value if isinstance(value, Mapping) else None

    def write_state(self, family: str, state: Mapping[str, object]) -> None:
        self.ensure_layout()
        path = Path(self.state_path(family))
        temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        temporary.write_text(
            json.dumps(dict(state), sort_keys=True, separators=(",", ":")),
            encoding="utf-8",
        )
        os.replace(temporary, path)

    def delete_state(self, family: str) -> None:
        self._revalidate_layout()
        path = Path(self.state_path(family))
        _safe_child(self._root / "state", path, label="state path")
        if path.exists() or path.is_symlink():
            path.unlink()

    def environment_exists(self, path: str) -> bool:
        if not self._root.exists():
            return False
        candidate = Path(path)
        self.validate_environment_path(path)
        return candidate.is_dir() and not candidate.is_symlink() and not _has_reparse_point(candidate)

    def validate_environment_path(self, path: str) -> None:
        self._revalidate_layout()
        candidate = Path(path)
        root = self._root / "environments"
        resolved = _safe_child(root, candidate, label="environment path")
        if self._source_root is not None and (
            resolved == self._source_root or resolved in self._source_root.parents
        ):
            raise ValueError("Refusing a source-tree path")
        if candidate.exists() and _has_reparse_point(candidate):
            raise ValueError("Refusing a reparse-point environment path")

    def publish(self, staging: str, target: str) -> object:
        stage = Path(staging)
        destination = Path(target)
        self.validate_environment_path(target)
        _safe_child(self._root / "staging", stage, label="staging path")
        if not stage.is_dir() or stage.is_symlink() or _has_reparse_point(stage):
            raise ValueError("Staging environment is invalid")
        backup = destination.with_name(f".{destination.name}.{uuid.uuid4().hex}.backup")
        if destination.exists() or destination.is_symlink():
            destination.rename(backup)
        try:
            os.replace(stage, destination)
        except Exception:
            if backup.exists() and not destination.exists():
                backup.rename(destination)
            raise
        if backup.exists():
            return str(backup)
        return None

    def commit_publish(self, token: object) -> None:
        self._revalidate_layout()
        if token:
            backup = Path(str(token))
            _safe_child(self._root / "environments", backup, label="backup environment")
            if backup.exists():
                shutil.rmtree(backup)

    def rollback_publish(self, token: object, target: str) -> None:
        self._revalidate_layout()
        backup = Path(str(token))
        self.validate_environment_path(target)
        destination = Path(target)
        if destination.exists():
            shutil.rmtree(destination)
        if not token:
            return
        _safe_child(self._root / "environments", backup, label="backup environment")
        if backup.exists():
            backup.rename(destination)

    def remove_environment(self, path: str) -> None:
        self.validate_environment_path(path)
        candidate = Path(path)
        if candidate.exists() or candidate.is_symlink():
            if candidate.is_symlink() or _has_reparse_point(candidate):
                raise ValueError("Refusing linked environment removal")
            shutil.rmtree(candidate)

    def cleanup_staging(self, path: str) -> None:
        self._revalidate_layout()
        stage = Path(path)
        _safe_child(self._root / "staging", stage, label="staging path")
        if stage.exists() or stage.is_symlink():
            if stage.is_symlink() or _has_reparse_point(stage):
                raise ValueError("Refusing linked staging cleanup")
            shutil.rmtree(stage)

    def cleanup_stale_staging(self, family: str) -> None:
        self._validate_family(family)
        if not self._root.exists():
            return
        self._revalidate_layout()
        staging_root = self._root / "staging"
        if not staging_root.is_dir():
            return
        for path in staging_root.glob(f"{family}-*"):
            self.cleanup_staging(str(path))

    @staticmethod
    def _validate_family(family: str) -> None:
        if not _FAMILY_RE.fullmatch(family):
            raise ValueError("Invalid optional policy family")

    def _stat_identity(self) -> tuple[int, int]:
        info = self._root.stat()
        return int(info.st_dev), int(info.st_ino)

    def _revalidate_root(self, *, allow_missing: bool = False) -> None:
        if self._root.is_symlink() or _has_reparse_point(self._root):
            raise ValueError("Optional environment root cannot be linked")
        if not self._root.exists():
            if allow_missing and self._root_identity is None:
                return
            raise ValueError("Optional environment root is missing")
        if (
            not self._root.is_dir()
            or self._root.is_symlink()
            or _has_reparse_point(self._root)
            or self._root.resolve(strict=False) != self._root
        ):
            raise ValueError("Optional environment root cannot be linked")
        identity = self._stat_identity()
        if self._root_identity is None:
            self._root_identity = identity
        elif identity != self._root_identity:
            raise ValueError("Optional environment root identity changed")

    def _revalidate_layout(self, *, require_all: bool = True) -> None:
        self._revalidate_root()
        for name in ("environments", "state", "staging"):
            path = self._root / name
            if path.is_symlink() or _has_reparse_point(path):
                raise ValueError("Optional environment layout contains a link")
            if not path.exists():
                if require_all:
                    raise ValueError("Optional environment layout is incomplete")
                continue
            if (
                not path.is_dir()
                or path.resolve(strict=False) != path
            ):
                raise ValueError("Optional environment layout contains a link")


class WslEnvironmentOperations:
    """The same ownership boundary for a Windows edition's WSL filesystem."""

    def __init__(self, root: str, distro: str, runner: Callable[[list[str], float], object]):
        if not isinstance(root, str) or not root.startswith("/"):
            raise ValueError("WSL optional environment root must be absolute POSIX path")
        if not _DISTRO_RE.fullmatch(distro):
            raise ValueError("Invalid WSL distribution")
        self._root = str(PurePosixPath(root))
        self._distro = distro
        self._runner = runner

    @property
    def root(self) -> str:
        return self._root

    def _run(self, argv: list[str], timeout: float = 15.0) -> object:
        return self._runner(argv, timeout)

    def _path(self, area: str, name: str) -> str:
        if not _FAMILY_RE.fullmatch(name.split(".", 1)[0].split("-", 1)[0]):
            raise ValueError("Invalid optional environment path component")
        return str(PurePosixPath(self._root) / area / name)

    def ensure_layout(self) -> None:
        result = self._run(self._shell(
            f"set -eu; test ! -L {self._q(self._root)}; "
            f"mkdir -p {self._q(self._root + '/environments')} "
            f"{self._q(self._root + '/state')} {self._q(self._root + '/staging')}; "
            f"{self._layout_check_script()}"
        ))
        if getattr(result, "returncode", 1) != 0:
            raise RuntimeError("Could not prepare optional policy environment root")

    def environment_path(self, family: str) -> str:
        self._validate_family(family)
        return self._path("environments", family)

    def staging_path(self, family: str, operation_id: str) -> str:
        self._validate_family(family)
        if not re.fullmatch(r"[0-9a-f]{32}", operation_id):
            raise ValueError("Invalid staging operation id")
        return self._path("staging", f"{family}-{operation_id}")

    def state_path(self, family: str) -> str:
        self._validate_family(family)
        return self._path("state", f"{family}.json")

    def read_state(self, family: str) -> Mapping[str, object] | None:
        result = self._run(self._shell(self._layout_check_script(allow_missing=True)))
        if getattr(result, "returncode", 1) != 0:
            return None
        result = self._run(["wsl.exe", "-d", self._distro, "--", "cat", "--", self.state_path(family)])
        if getattr(result, "returncode", 1) != 0:
            return None
        try:
            value = json.loads(str(getattr(result, "stdout", "")))
        except ValueError:
            return None
        return value if isinstance(value, Mapping) else None

    def write_state(self, family: str, state: Mapping[str, object]) -> None:
        encoded = base64.b64encode(
            json.dumps(dict(state), sort_keys=True, separators=(",", ":")).encode()
        ).decode("ascii")
        self.ensure_layout()
        path = self.state_path(family)
        temporary = f"{path}.{uuid.uuid4().hex}.tmp"
        script = (
            f"set -eu; {self._layout_check_script()}; "
            f"printf %s {self._q(encoded)} | base64 -d > {self._q(temporary)}; "
            f"mv -- {self._q(temporary)} {self._q(path)}"
        )
        result = self._run(self._shell(script))
        if getattr(result, "returncode", 1) != 0:
            raise RuntimeError("Could not publish optional policy state")

    def delete_state(self, family: str) -> None:
        path = self.state_path(family)
        result = self._run(self._shell(
            f"set -eu; {self._layout_check_script()}; rm -f -- {self._q(path)}"
        ))
        if getattr(result, "returncode", 1) != 0:
            raise RuntimeError("Could not remove optional policy state")

    def environment_exists(self, path: str) -> bool:
        self.validate_environment_path(path)
        result = self._run(["wsl.exe", "-d", self._distro, "--", "test", "-d", path])
        return getattr(result, "returncode", 1) == 0

    def validate_environment_path(self, path: str) -> None:
        root = PurePosixPath(self._root) / "environments"
        candidate = PurePosixPath(path)
        if candidate == root or root not in candidate.parents or len(candidate.parts) != len(root.parts) + 1:
            raise ValueError("Refusing environment path outside the optional environment root")
        family = candidate.name
        self._validate_family(family)
        result = self._run(self._shell(
            f"set -eu; {self._layout_check_script()}; "
            f"test ! -L {self._q(path)} && "
            f"test \"$(realpath -m -- {self._q(path)})\" = {self._q(path)}"
        ))
        if getattr(result, "returncode", 1) != 0:
            raise ValueError("Refusing linked or escaped WSL environment path")

    def publish(self, staging: str, target: str) -> object:
        self.validate_environment_path(target)
        stage = PurePosixPath(staging)
        staging_root = PurePosixPath(self._root) / "staging"
        if stage.parent != staging_root:
            raise ValueError("Refusing staging path outside the optional root")
        stage_name = stage.name
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}-[0-9a-f]{32}", stage_name):
            raise ValueError("Refusing staging path outside the optional root")
        backup = f"{target}.{uuid.uuid4().hex}.backup"
        script = (
            f"set -eu; {self._layout_check_script()}; "
            f"test -d {self._q(staging)} && test ! -L {self._q(staging)} && "
            f"test \"$(realpath -m -- {self._q(staging)})\" = {self._q(staging)}; "
            f"backup={self._q(backup)}; "
            f"if [ -e {self._q(target)} ]; then mv -- {self._q(target)} \"$backup\"; fi; "
            f"if ! mv -- {self._q(staging)} {self._q(target)}; then "
            f"[ -e \"$backup\" ] && mv -- \"$backup\" {self._q(target)}; exit 1; fi; "
            f"true"
        )
        had_previous = self._remote_exists(target)
        result = self._run(self._shell(script), 30.0)
        if getattr(result, "returncode", 1) != 0:
            raise RuntimeError("Could not publish optional policy environment")
        return backup if had_previous else None

    def commit_publish(self, token: object) -> None:
        if token:
            result = self._run(self._shell(
                f"set -eu; {self._layout_check_script()}; "
                f"test \"$(realpath -m -- {self._q(str(token))})\" = {self._q(str(token))}; "
                f"rm -rf -- {self._q(str(token))}"
            ), 30.0)
            if getattr(result, "returncode", 1) != 0:
                raise RuntimeError("Could not commit optional policy environment")

    def rollback_publish(self, token: object, target: str) -> None:
        self.validate_environment_path(target)
        if token:
            backup = str(token)
            script = (
                f"set -eu; {self._layout_check_script()}; "
                f"test \"$(realpath -m -- {self._q(backup)})\" = {self._q(backup)}; "
                f"rm -rf -- {self._q(target)}; mv -- {self._q(backup)} {self._q(target)}"
            )
        else:
            script = f"set -eu; {self._layout_check_script()}; rm -rf -- {self._q(target)}"
        result = self._run(self._shell(script), 30.0)
        if getattr(result, "returncode", 1) != 0:
            raise RuntimeError("Could not roll back optional policy environment")

    def _remote_exists(self, path: str) -> bool:
        result = self._run(["wsl.exe", "-d", self._distro, "--", "test", "-e", path])
        return getattr(result, "returncode", 1) == 0

    def remove_environment(self, path: str) -> None:
        self.validate_environment_path(path)
        result = self._run(self._shell(f"rm -rf -- {self._q(path)}"), 30.0)
        if getattr(result, "returncode", 1) != 0:
            raise RuntimeError("Could not remove optional policy environment")

    def cleanup_staging(self, path: str) -> None:
        stage = PurePosixPath(path)
        if stage.parent != PurePosixPath(self._root) / "staging":
            raise ValueError("Refusing staging cleanup outside the optional root")
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}-[0-9a-f]{32}", stage.name):
            raise ValueError("Refusing staging path outside the optional root")
        result = self._run(self._shell(
            f"set -eu; {self._layout_check_script()}; "
            f"test ! -L {self._q(path)}; "
            f"test \"$(realpath -m -- {self._q(path)})\" = {self._q(path)}; "
            f"rm -rf -- {self._q(path)}"
        ), 30.0)
        if getattr(result, "returncode", 1) != 0:
            raise RuntimeError("Could not clean optional policy staging")

    def cleanup_stale_staging(self, family: str) -> None:
        self._validate_family(family)
        prefix = str(PurePosixPath(self._root) / "staging" / f"{family}-")
        result = self._run(self._shell(
            f"set -eu; {self._layout_check_script()}; "
            f"find {self._q(self._root + '/staging')} -mindepth 1 -maxdepth 1 "
            f"-type d -name {self._q(family + '-*')} -exec rm -rf -- {{}} +"
        ), 30.0)
        if getattr(result, "returncode", 1) != 0:
            raise RuntimeError(f"Could not clean optional staging for {prefix}")

    def _shell(self, script: str) -> list[str]:
        return ["wsl.exe", "-d", self._distro, "--", "bash", "-lc", script]

    def _layout_check_script(self, *, allow_missing: bool = False) -> str:
        root = self._q(self._root)
        if allow_missing:
            prefix = f"if [ ! -e {root} ]; then exit 2; fi; "
        else:
            prefix = ""
        checks = [
            f"test -d {root}",
            f"test ! -L {root}",
            f"test \"$(realpath -m -- {root})\" = {root}",
        ]
        for name in ("environments", "state", "staging"):
            path = self._q(self._root + "/" + name)
            checks.extend([
                f"test -d {path}",
                f"test ! -L {path}",
                f"test \"$(realpath -m -- {path})\" = {path}",
            ])
        return prefix + "; ".join(checks)

    @staticmethod
    def _q(value: str) -> str:
        return shlex.quote(value)

    @staticmethod
    def _validate_family(family: str) -> None:
        if not _FAMILY_RE.fullmatch(family):
            raise ValueError("Invalid optional policy family")


def _command_script(
    target: OptionalPolicyTarget,
    *,
    project_root: str,
    staging_path: str,
    environment_path: str,
    python_executable: str,
    download_weights: bool = False,
    pretrained_id: str | None = None,
) -> str:
    if not project_root or not staging_path or not environment_path or not python_executable:
        raise ValueError("Optional environment command paths are required")
    lock_path = str(PurePosixPath(project_root) / target.lock_relative_path)
    stage_python = str(PurePosixPath(staging_path) / "bin" / "python")
    modules = repr(tuple(target.health_modules))
    check = _IMPORT_CHECK.replace("MODULES", modules)
    q = shlex.quote
    lines = [
        "set -eu",
        # Normalize checkout line endings so the same reviewed lock works on
        # native Linux and when a Windows checkout is read through WSL.
        f"actual_lock_sha256=$(sed 's/\\r$//' {q(lock_path)} | sha256sum | cut -d ' ' -f 1)",
        f"test \"$actual_lock_sha256\" = {q(REVIEWED_LOCK_SHA256)}",
        f"{q(python_executable)} -m venv {q(staging_path)}",
        "# The reviewed lock carries every optional policy dependency; the exact extras install below records the requested LeRobot feature without resolving packages.",
        f"{q(stage_python)} -m pip install --no-deps setuptools==80.10.2 wheel==0.47.0",
        f"{q(stage_python)} -m pip install --no-deps -r {q(lock_path)}",
        f"{q(stage_python)} -m pip install --no-deps 'lerobot[{target.lerobot_extra}]=={target.lerobot_version}'",
        f"{q(stage_python)} -m pip install --no-deps -e {q(project_root)}",
        f"{q(stage_python)} -c {q(check)}",
    ]
    if download_weights and pretrained_id:
        # Best-effort model weights pre-download to the shared Hugging Face
        # cache. A failure here must NOT mark
        # the dependency install as failed: the pip steps above already
        # determined the venv "installed" status. The outcome is reported via
        # stdout markers that the lifecycle service parses into weights_status.
        error_path = q(str(PurePosixPath(staging_path) / ".telerobot_weights_err"))
        weights_code = (
            "import os; from huggingface_hub import snapshot_download; "
            "snapshot_download(os.environ['WEIGHTS_ID'])"
        )
        lines.extend([
            f"WEIGHTS_ID={q(pretrained_id)}",
            "if WEIGHTS_ID=\"$WEIGHTS_ID\" " + q(stage_python) + " -c " + q(weights_code) + " 2>" + error_path + "; then",
            '  echo "telerobot-weights: complete"',
            "else",
            '  echo "telerobot-weights: failed"',
            '  echo "telerobot-weights-error: "$(tail -n 3 ' + error_path + ' | tr "\\n" " ")',
            "fi",
        ])
    return "\n".join(lines)


def build_native_optional_install_command(
    target: OptionalPolicyTarget,
    *,
    project_root: str | Path,
    staging_path: str | Path,
    environment_path: str | Path,
    python_executable: str | Path,
    download_weights: bool = False,
    pretrained_id: str | None = None,
) -> list[str]:
    """Build the reviewed native-Linux staging install command."""
    return ["bash", "-lc", _command_script(
        target, project_root=str(Path(project_root).resolve()),
        staging_path=str(Path(staging_path).resolve()),
        environment_path=str(Path(environment_path).resolve()),
        python_executable=str(Path(python_executable).resolve()),
        download_weights=download_weights, pretrained_id=pretrained_id,
    )]


def build_wsl_optional_install_command(
    target: OptionalPolicyTarget,
    *,
    distro: str,
    project_root_wsl: str,
    staging_path: str,
    environment_path: str,
    python_executable: str,
    download_weights: bool = False,
    pretrained_id: str | None = None,
) -> list[str]:
    """Build the reviewed Windows+WSL staging install command."""
    if not _DISTRO_RE.fullmatch(distro):
        raise ValueError("Invalid WSL distribution")
    for value in (project_root_wsl, staging_path, environment_path):
        if not isinstance(value, str) or not value.startswith("/"):
            raise ValueError("WSL optional environment paths must be absolute")
    if python_executable != "python3" and (not isinstance(python_executable, str) or not python_executable.startswith("/")):
        raise ValueError("WSL optional Python must be the reviewed python3 command or an absolute path")
    return ["wsl.exe", "-d", distro, "--", "bash", "-lc", _command_script(
        target, project_root=project_root_wsl, staging_path=staging_path,
        environment_path=environment_path, python_executable=python_executable,
        download_weights=download_weights, pretrained_id=pretrained_id,
    )]


def build_native_optional_health_command(
    target: OptionalPolicyTarget, environment_path: str | Path
) -> list[str]:
    python = str(Path(environment_path).resolve() / "bin" / "python")
    check = _IMPORT_CHECK.replace("MODULES", repr(tuple(target.health_modules)))
    return [python, "-c", check]


def build_wsl_optional_health_command(
    target: OptionalPolicyTarget, *, distro: str, environment_path: str
) -> list[str]:
    if not _DISTRO_RE.fullmatch(distro) or not environment_path.startswith("/"):
        raise ValueError("Invalid WSL health command inputs")
    check = _IMPORT_CHECK.replace("MODULES", repr(tuple(target.health_modules)))
    return ["wsl.exe", "-d", distro, "--", environment_path + "/bin/python", "-c", check]


class OptionalPolicyEnvironmentService:
    """One guarded, asynchronous DLC lifecycle for all optional families."""

    def __init__(
        self,
        *,
        targets: Sequence[OptionalPolicyTarget],
        operations: EnvironmentOperations,
        command_builder: Callable[..., list[str]],
        health_command_builder: Callable[[OptionalPolicyTarget, str], list[str]],
        runner: Callable[[list[str], float], object],
        thread_factory: Callable[..., threading.Thread] = threading.Thread,
    ) -> None:
        self._targets = {target.family: target for target in targets}
        if len(self._targets) != len(tuple(targets)):
            raise ValueError("Optional policy families must be unique")
        self._operations = operations
        self._command_builder = command_builder
        self._health_command_builder = health_command_builder
        self._runner = runner
        self._thread_factory = thread_factory
        self._lock = threading.RLock()
        self._operation_lock = threading.Lock()
        self._active: dict[str, str] = {}
        self._progress: dict[str, PolicyEnvironmentStatus] = {}
        self._failures: dict[str, str] = {}
        self._healthy_identity: dict[str, str] = {}
        # Dashboard observations run on the supervisor owner thread.  Keep
        # the last background-computed projection there so an unavailable WSL
        # service cannot block or abort publication of unrelated state.
        self._snapshot_cache: dict[str, dict[str, object]] = {}

    @property
    def families(self) -> tuple[str, ...]:
        return tuple(self._targets)

    def target(self, family: str) -> OptionalPolicyTarget:
        try:
            return self._targets[family]
        except KeyError as exc:
            raise ValueError("Unknown optional policy family") from exc

    def status_for(self, family: str, *, refresh: bool = True) -> PolicyEnvironmentStatus:
        target = self.target(family)
        with self._lock:
            active = self._active.get(family)
            progress = self._progress.get(family)
            failure = self._failures.get(family)
        if active:
            return progress or PolicyEnvironmentStatus(family, "installing", "Installing optional policy environment", 1)
        state = self._operations.read_state(family)
        environment = self._operations.environment_path(family)
        # Weights outcome is informational and never changes the dependency
        # install status; it is carried from the stored state for projection.
        weights_status = state.get("weights_status") if state else None
        weights_error = state.get("weights_error") if state else None
        if not state:
            if failure:
                return PolicyEnvironmentStatus(family, "failed", failure, 0, environment)
            return PolicyEnvironmentStatus(family, "available", "Available to install", 0, environment)
        if state.get("schema_version") != STATE_VERSION or state.get("family") != family or state.get("status") != "complete":
            return PolicyEnvironmentStatus(family, "broken", "Optional policy environment state is incomplete", 0, environment)
        if (
            state.get("lerobot_version") != target.lerobot_version
            or state.get("target_lock") != target.lock_relative_path
            or state.get("target_lock_sha256") != REVIEWED_LOCK_SHA256
            or state.get("target_fingerprint") != target.target_fingerprint
            or state.get("environment_path") != environment
        ):
            return PolicyEnvironmentStatus(family, "broken", "Optional policy environment state is not valid", 0, environment)
        if not self._operations.environment_exists(environment):
            return PolicyEnvironmentStatus(family, "broken", "Optional policy environment is missing", 0, environment)
        identity = state.get("environment_identity")
        if not isinstance(identity, str) or not identity:
            return PolicyEnvironmentStatus(family, "broken", "Optional policy environment state is not valid", 0, environment)
        if self._healthy_identity.get(family) != identity:
            if not refresh:
                return PolicyEnvironmentStatus(family, "broken", "Optional policy environment health check is pending", 0, environment)
            try:
                result = self._runner(self._health_command_builder(target, environment), 30.0)
            except Exception:
                result = None
            if getattr(result, "returncode", 1) != 0:
                message = failure or "Optional policy environment health check failed"
                return PolicyEnvironmentStatus(family, "failed" if failure else "broken", message, 0, environment)
            with self._lock:
                self._healthy_identity[family] = identity
        message = "Installed"
        if failure:
            message = f"Installed; previous operation failed: {failure}"
        elif weights_status == "failed":
            message = "Installed; model weights pre-download failed and will be fetched when training starts"
        elif weights_status == "complete":
            message = "Installed; model weights pre-downloaded"
        return PolicyEnvironmentStatus(
            family, "installed", message, 100, environment,
            weights_status=weights_status, weights_error=weights_error,
        )

    def snapshot(self, *, refresh: bool = False) -> dict[str, dict[str, object]]:
        if not refresh:
            return {
                family: self.status_for(family, refresh=False).as_dict()
                for family in self._targets
            }
        snapshot = {
            family: self.status_for(family, refresh=True).as_dict()
            for family in self._targets
        }
        with self._lock:
            self._snapshot_cache = {
                family: dict(status) for family, status in snapshot.items()
            }
        return snapshot

    def snapshot_cached(self) -> dict[str, dict[str, object]]:
        """Return the latest background projection without touching WSL."""
        with self._lock:
            return {
                family: dict(status)
                for family, status in self._snapshot_cache.items()
            }

    def resolve(self, family: str, *, refresh: bool = True) -> dict[str, object]:
        status = self.status_for(family, refresh=refresh)
        return {
            "available": status.status == "installed",
            "status": status.status,
            "message": status.message,
            "family": family,
            "python_environment": status.environment_path,
        }

    def refresh(self) -> dict[str, dict[str, object]]:
        with self._lock:
            self._failures.clear()
        return self.snapshot(refresh=True)

    def refresh_async(self) -> None:
        worker = self._thread_factory(target=self.refresh, daemon=True)
        worker.start()

    def shutdown(self) -> None:
        """Clear transient failure presentation during application teardown."""
        with self._lock:
            self._failures.clear()

    def install(
        self,
        family: str,
        *,
        pretrained_id: str | None = None,
        download_weights: bool = False,
    ) -> LifecycleResult:
        target = self.target(family)
        with self._lock:
            if self._active:
                return LifecycleResult(False, "optional_environment_operation_active", "Another optional policy environment operation is active")
            if not self._operation_lock.acquire(blocking=False):
                return LifecycleResult(False, "optional_environment_operation_active", "Another optional policy environment operation is active")
            operation_id = uuid.uuid4().hex
            self._active[family] = operation_id
            self._progress[family] = PolicyEnvironmentStatus(family, "installing", "Installing optional policy environment", 5)
        worker = self._thread_factory(
            target=self._install_worker,
            args=(target, operation_id),
            kwargs={"pretrained_id": pretrained_id, "download_weights": download_weights},
            daemon=True,
        )
        worker.start()
        return LifecycleResult(True, message="Optional policy environment installation started")

    def uninstall(self, family: str, *, active_use: Callable[[str], bool] | None = None) -> LifecycleResult:
        self.target(family)
        with self._lock:
            if self._active:
                return LifecycleResult(False, "optional_environment_operation_active", "Another optional policy environment operation is active")
        if active_use is not None and active_use(family):
            return LifecycleResult(False, "optional_environment_in_use", "Stop training or policy use before uninstalling this environment")
        if not self._operation_lock.acquire(blocking=False):
            return LifecycleResult(False, "optional_environment_operation_active", "Another optional policy environment operation is active")
        try:
            environment = self._operations.environment_path(family)
            self._operations.validate_environment_path(environment)
            self._operations.remove_environment(environment)
            self._operations.delete_state(family)
            with self._lock:
                self._healthy_identity.pop(family, None)
                self._failures.pop(family, None)
        except Exception as exc:
            return LifecycleResult(False, "optional_environment_uninstall_failed", self._safe_failure(exc))
        finally:
            self._operation_lock.release()
        return LifecycleResult(True, message="Optional policy environment uninstalled")

    def _install_worker(
        self,
        target: OptionalPolicyTarget,
        operation_id: str,
        pretrained_id: str | None = None,
        download_weights: bool = False,
    ) -> None:
        family = target.family
        staging = self._operations.staging_path(family, operation_id)
        environment = self._operations.environment_path(family)
        publish_token: object = None
        published = False
        previous_state: Mapping[str, object] | None = None
        cleanup_failure: str | None = None
        try:
            previous_state = self._operations.read_state(family)
            self._operations.ensure_layout()
            self._operations.cleanup_stale_staging(family)
            self._operations.validate_environment_path(environment)
            command = self._command_builder(
                target, staging, environment,
                download_weights=download_weights, pretrained_id=pretrained_id,
            )
            self._set_progress(family, "Installing optional policy dependencies", 30)
            result = self._runner(command, 900.0)
            if getattr(result, "returncode", 1) != 0:
                raise RuntimeError("Optional policy dependency installation failed")
            # Weights outcome is informational and must never override the
            # dependency install result above. The command echoes a marker so we
            # can record it; a missing marker means weights were skipped.
            weights_status = "skipped"
            weights_error: str | None = None
            if download_weights and pretrained_id:
                stdout = getattr(result, "stdout", "") or ""
                if "telerobot-weights: failed" in stdout:
                    weights_status = "failed"
                    marker = "telerobot-weights-error: "
                    if marker in stdout:
                        weights_error = stdout.split(marker, 1)[1].splitlines()[0][:240]
                elif "telerobot-weights: complete" in stdout:
                    weights_status = "complete"
            self._set_progress(family, "Publishing optional policy environment", 90)
            publish_token = self._operations.publish(staging, environment)
            published = True
            self._operations.write_state(family, {
                "schema_version": STATE_VERSION,
                "family": family,
                "environment_path": environment,
                "environment_identity": f"{family}:{operation_id}",
                "lerobot_version": target.lerobot_version,
                "target_lock": target.lock_relative_path,
                "target_lock_sha256": REVIEWED_LOCK_SHA256,
                "target_fingerprint": target.target_fingerprint,
                "status": "complete",
                "weights_status": weights_status,
                "weights_error": weights_error,
            })
            try:
                self._operations.commit_publish(publish_token)
            except Exception as exc:
                # The new environment and state are already a matched pair. Keep
                # them published if backup cleanup alone fails; status remains
                # installed and presents this as a non-blocking operation note.
                cleanup_failure = self._safe_failure(exc)
            with self._lock:
                if cleanup_failure is None:
                    self._failures.pop(family, None)
                else:
                    self._failures[family] = cleanup_failure
                self._healthy_identity[family] = f"{family}:{operation_id}"
        except Exception as exc:
            if published:
                try:
                    self._operations.rollback_publish(publish_token, environment)
                except Exception:
                    pass
                try:
                    if previous_state is None:
                        self._operations.delete_state(family)
                    else:
                        self._operations.write_state(family, previous_state)
                except Exception:
                    pass
            with self._lock:
                self._failures[family] = self._safe_failure(exc)
        finally:
            try:
                self._operations.cleanup_staging(staging)
            except Exception:
                pass
            with self._lock:
                self._active.pop(family, None)
                self._progress.pop(family, None)
                self._operation_lock.release()

    def _set_progress(self, family: str, message: str, progress: int) -> None:
        with self._lock:
            self._progress[family] = PolicyEnvironmentStatus(family, "installing", message, progress)

    @staticmethod
    def _safe_failure(exc: Exception) -> str:
        message = str(exc).strip().replace("\r", " ").replace("\n", " ")
        message = re.sub(r"\s+", " ", message)
        if not message or len(message) > 240:
            message = "Optional policy environment operation failed"
        return message


__all__ = [
    "LEROBOT_VERSION", "REVIEWED_LOCK_SHA256", "STATE_VERSION", "OptionalPolicyTarget", "PolicyEnvironmentStatus",
    "LifecycleResult", "LocalEnvironmentOperations", "WslEnvironmentOperations",
    "OptionalPolicyEnvironmentService", "build_native_optional_install_command",
    "build_wsl_optional_install_command", "build_native_optional_health_command",
    "build_wsl_optional_health_command",
]
