"""Tk-free startup pipeline for Windows-native camera bridge processes."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Callable, Sequence

from .windows_camera_runtime import WindowsCameraRuntime


def windows_camera_source_ready(info, required_fps=30):
    """Accept an active MSMF stream without inventing a content rate.

    A full one-second measurement is valuable telemetry, but it is not a
    startup prerequisite: a bridge with recent camera callbacks is usable;
    its distinct visual-content FPS is measured at runtime.
    Older bridge payloads retain the previous conservative rate check.
    """
    frames = int(info.get("frames", 0) or 0)
    try:
        last_frame_age = info.get("last_frame_age_seconds")
        if last_frame_age is not None and float(last_frame_age) > 0.5:
            return False
    except (TypeError, ValueError):
        return False

    if "stream_active" in info:
        return bool(info.get("stream_active")) and bool(info.get("ok")) and frames > 0

    source_fps = float(info.get("capture_fps", 0.0) or 0.0)
    minimum_fps = max(1.0, float(required_fps) - 1.0)
    return bool(info.get("ok") or frames > 0) and source_fps >= minimum_fps


def format_windows_camera_health(info, required_fps):
    """Return token-free negotiated camera details for a startup failure."""
    info = info if isinstance(info, dict) else {}

    def integer(key, default=0):
        try:
            return int(info.get(key, default) or default)
        except (TypeError, ValueError):
            return default

    def number(key, default=0.0):
        try:
            return float(info.get(key, default) or default)
        except (TypeError, ValueError):
            return default

    def safe_text(key, default="unknown"):
        value = str(info.get(key) or default).strip() or default
        return re.sub(r"\btoken=[^\s;,&]+", "token=REDACTED", value, flags=re.I)

    backend = safe_text("backend")
    fourcc = str(info.get("actual_fourcc") or "unknown").strip() or "unknown"
    frames = integer("frames")
    detail = (
        f"frames={frames}; backend={backend}; requested={integer('width')}x{integer('height')}"
        f"@{integer('fps_target')} FPS; capture target="
        f"{integer('capture_fps_target')} FPS; actual="
        f"{integer('actual_width')}x{integer('actual_height')}"
        f"@{number('actual_fps'):.1f} FPS {fourcc}; distinct visual rate="
        f"{number('capture_fps'):.1f} FPS; recent camera callbacks required"
    )
    if "capture_measurement_ready" in info:
        measurement_seconds = number("capture_measurement_seconds")
        age = info.get("last_frame_age_seconds")
        if not bool(info.get("capture_measurement_ready")):
            detail += f"; rate verification pending ({measurement_seconds:.1f}s sampled)"
        if age is not None:
            detail += f"; last frame age={number('last_frame_age_seconds'):.2f}s"
    if frames <= 0:
        detail += f"; capture status={safe_text('error', 'no frame received')}"
        attempts = integer("open_attempts")
        if attempts:
            detail += f"; open attempts={attempts}"
    return detail


class WindowsCameraBridgePipeline:
    """Start and verify one localhost bridge per selected camera role."""

    def __init__(self, runtime: WindowsCameraRuntime) -> None:
        self.runtime = runtime

    def start(
        self,
        role_indices: Sequence[tuple[str, int]],
        *,
        bridge_script: Path,
        root_dir: Path,
        profile: tuple[int, int, int, int],
        saved_vidpid_for_role: Callable[[str], str],
        source_ready: Callable[[dict, int], bool],
        format_health: Callable[[dict, int], str],
        redact: Callable[[object], str],
        log: Callable[[str], None],
        stop_event: object | None,
        process_factory: Callable[..., object],
        urlopen: Callable[..., object],
        token_factory: Callable[[int], str],
        token_path_factory: Callable[[int], Path],
        wall_clock: Callable[[], float],
        sleep: Callable[[float], None],
        executable: str,
        creationflags: int,
        max_attempts: int,
        retry_delay_seconds: float,
        base_port: int = 8766,
    ) -> dict[str, str]:
        width, height, fps, quality = profile
        self.runtime.set_profile(width, height, fps, quality)
        successful: dict[str, str] = {}

        for offset, (role, camera_index) in enumerate(role_indices):
            if self._cancelled(stop_event):
                break
            port = base_port + offset
            last_status = "not ready yet"
            started = False
            token = None
            video_url = None
            process = None
            device_vidpid = saved_vidpid_for_role(role)

            for attempt in range(max_attempts):
                token = token_factory(24)
                token_path = token_path_factory(port)
                token_path.write_text(token, encoding="utf-8")
                try:
                    token_path.chmod(0o600)
                except OSError:
                    pass

                if attempt == 0:
                    log(f"  Connecting camera '{role}'...\n")
                else:
                    log(f"  Retrying camera '{role}'...\n")
                command = self._command(
                    executable=executable,
                    bridge_script=bridge_script,
                    port=port,
                    token_path=token_path,
                    camera_index=camera_index,
                    width=width,
                    height=height,
                    fps=fps,
                    quality=quality,
                    role=role,
                    device_vidpid=device_vidpid,
                )
                try:
                    process = process_factory(
                        command,
                        cwd=str(root_dir),
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        text=True,
                        creationflags=creationflags,
                    )
                except Exception as exc:
                    last_status = f"could not start bridge process: {exc}"
                    self._unlink(token_path)
                    process = None
                    break

                health_url = f"http://127.0.0.1:{port}/health?token={token}"
                video_url = f"http://127.0.0.1:{port}/video.mjpg?token={token}"
                deadline = wall_clock() + 10.0
                saw_health = False
                saw_frames = False
                while wall_clock() < deadline:
                    if self._cancelled(stop_event):
                        last_status = "server start cancelled"
                        break
                    if process.poll() is not None:
                        last_status = "bridge process exited early"
                        break
                    try:
                        with urlopen(health_url, timeout=0.5) as response:
                            body = response.read().decode("utf-8", "replace")
                        info = json.loads(body)
                        saw_health = True
                        frames = int(info.get("frames", 0) or 0)
                        saw_frames = saw_frames or frames > 0
                        if source_ready(info, fps):
                            started = True
                            break
                        last_status = format_health(info, fps)
                    except Exception as exc:
                        last_status = f"{type(exc).__name__}: {exc}"
                    self._wait(stop_event, 0.2, sleep)

                self._unlink(token_path)
                if started:
                    break
                self._stop_process(process, fast=self._cancelled(stop_event))
                if saw_health and attempt + 1 < max_attempts:
                    retry_reason = "no frames" if not saw_frames else "no active recent frames"
                    log(
                        f"  {retry_reason.capitalize()} from '{role}' after native "
                        "preview handoff; retrying once after a short Windows "
                        "camera settle.\n"
                    )
                    self._wait(stop_event, retry_delay_seconds, sleep)
                    continue
                break

            if started:
                self.runtime.register_bridge(role, process, token, port)
                successful[role] = video_url
                log(f"  Camera ready for '{role}' on port {port}.\n")
            else:
                log(
                    f"Camera '{role}' could not start. Check its USB connection, "
                    "close other camera apps, and try Start Server again.\n"
                )
                log(
                    f"[camera-bridge] FAILED bridge for '{role}' "
                    f"(index {camera_index}, port {port}): "
                    f"{redact(last_status)}\n"
                )
        return successful

    @staticmethod
    def _command(
        *, executable, bridge_script, port, token_path, camera_index,
        width, height, fps, quality, role, device_vidpid,
    ) -> list[str]:
        command = [
            executable, str(bridge_script), "--host", "127.0.0.1",
            "--port", str(port), "--token-file", str(token_path),
            "--index", str(camera_index), "--width", str(width),
            "--height", str(height), "--fps", str(fps),
            "--capture-fps", str(fps), "--jpeg-quality", str(quality),
            "--backend", "winrt" if device_vidpid else "msmf",
        ]
        if device_vidpid:
            command.extend(["--device-vidpid", device_vidpid])
        if "wrist" in role:
            command.extend(["--powerline-hz", "60"])
        return command

    @staticmethod
    def _cancelled(stop_event: object | None) -> bool:
        return bool(stop_event is not None and stop_event.is_set())

    @staticmethod
    def _wait(stop_event: object | None, seconds: float, sleep) -> None:
        if stop_event is not None:
            stop_event.wait(seconds)
        else:
            sleep(seconds)

    @staticmethod
    def _unlink(path: Path) -> None:
        try:
            path.unlink()
        except (FileNotFoundError, OSError):
            pass

    @staticmethod
    def _stop_process(process: object | None, *, fast: bool = False) -> None:
        if process is None:
            return
        try:
            process.terminate()
        except Exception:
            pass
        try:
            process.wait(timeout=0.25 if fast else 2)
        except Exception:
            try:
                process.kill()
            except Exception:
                pass
