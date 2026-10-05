import json
import re
import subprocess
import time


USBIPD_COMMAND_TIMEOUT_SECONDS = 15
USBIPD_ELEVATION_TIMEOUT_SECONDS = 120


def _cancel_requested(app) -> bool:
    checker = getattr(app, "cancel_requested", None)
    return bool(checker is not None and checker())


def _terminate_owned_process(process) -> None:
    """Gracefully stop a helper tree, then force it only if still alive."""
    pid = getattr(process, "pid", None)
    if not isinstance(pid, int):
        # Test doubles and non-Windows process wrappers may not expose a real
        # PID; retain their normal termination hook in that case.
        try:
            process.terminate()
        except Exception:
            pass
        return

    def taskkill(force: bool) -> bool:
        argv = ["taskkill", "/T", "/PID", str(pid)]
        if force:
            argv.insert(1, "/F")
        try:
            result = subprocess.run(
                argv,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5 if force else 2,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return result.returncode == 0
        except Exception:
            return False

    # Do not call Popen.terminate() on Windows: it is TerminateProcess and can
    # kill the wrapper before its descendants are handled.  First target the
    # intact owned tree without /F, then wait briefly for it to exit.
    taskkill(False)
    try:
        process.wait(timeout=1)
    except Exception:
        pass
    try:
        alive = process.poll() is None
    except Exception:
        alive = True
    if alive:
        taskkill(True)
        try:
            process.kill()
        except Exception:
            pass


def _run_owned(command, *, timeout, app=None, creationflags=0):
    """Run a short Windows/WSL helper without leaving pipe-owning children.

    ``communicate`` is polled in small slices so startup cancellation can stop
    an in-flight attach or serial probe.  On timeout/cancellation the whole
    owned process tree is terminated before returning.
    """
    process = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        creationflags=creationflags,
    )
    deadline = time.monotonic() + float(timeout)
    while True:
        if _cancel_requested(app):
            _terminate_owned_process(process)
            try:
                stdout, stderr = process.communicate(timeout=2)
            except Exception:
                stdout, stderr = "", ""
            return subprocess.CompletedProcess(command, 130, stdout or "", stderr or "")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            _terminate_owned_process(process)
            try:
                process.communicate(timeout=2)
            except Exception:
                pass
            raise subprocess.TimeoutExpired(command, timeout)
        try:
            stdout, stderr = process.communicate(timeout=min(0.2, remaining))
            return subprocess.CompletedProcess(
                command, process.returncode, stdout or "", stderr or ""
            )
        except subprocess.TimeoutExpired:
            continue


def _run_bounded(command, *, timeout, app=None, creationflags=0):
    """Use owned polling for real launch state, preserving simple test apps."""
    if bool(getattr(app, "use_owned_usb_helpers", False)):
        return _run_owned(
            command, timeout=timeout, app=app, creationflags=creationflags
        )
    return subprocess.run(
        command,
        capture_output=True,
        text=True,
        timeout=timeout,
        creationflags=creationflags,
    )


def _record_owned_usbipd_bus(app, bus):
    """Remember only USB bindings TeLeRobot itself created."""
    path = app.runtime_dir / "usbipd_owned_buses.json"
    try:
        buses = []
        if path.exists():
            payload = json.loads(path.read_text(encoding="utf-8"))
            buses = list(payload.get("buses", [])) if isinstance(payload, dict) else []
        if bus not in buses:
            buses.append(bus)
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(".tmp")
            temporary.write_text(json.dumps({"buses": buses}, indent=2), encoding="utf-8")
            temporary.replace(path)
    except (OSError, ValueError, TypeError) as exc:
        app.log_to_terminal(f"⚠️ Could not record USB sharing ownership: {exc}\n")


def is_usbipd_busid(value):
    """Return True only for attachable usbipd BUSIDs such as ``1-4``."""
    return isinstance(value, str) and re.match(r"^\d+-\d+$", value.strip()) is not None


def ensure_usbipd_buses_shared(app, buses, label):
    """Ensure one or more USB devices are shared with usbipd."""
    if not buses:
        return

    if isinstance(buses, str):
        buses = [buses]

    buses = [bus for bus in buses if bus]
    if not buses:
        return

    needs_elevation = []

    for bus in buses:
        bind_res = subprocess.run(
            ["usbipd", "bind", "--busid", bus],
            capture_output=True,
            text=True,
            timeout=USBIPD_COMMAND_TIMEOUT_SECONDS,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )

        bind_text = ((bind_res.stdout or "") + "\n" + (bind_res.stderr or "")).strip()
        bind_lower = bind_text.lower()

        if bind_res.returncode == 0:
            _record_owned_usbipd_bus(app, bus)
            app.log_to_terminal(f"✨ {label} BUSID {bus} shared with usbipd.\n")
            continue

        if (
            "already" in bind_lower
            or "shared" in bind_lower
            or "bound" in bind_lower
            or "attached" in bind_lower
        ):
            continue

        needs_admin = (
            "administrator" in bind_lower
            or "access is denied" in bind_lower
            or "elevated" in bind_lower
            or "not shared" in bind_lower
        )

        if not needs_admin:
            app.log_to_terminal(f"⚠️ Could not share {label} BUSID {bus} normally: {bind_text}\n")

        needs_elevation.append(bus)

    if not needs_elevation:
        return

    unique_buses = []
    for bus in needs_elevation:
        if bus not in unique_buses:
            unique_buses.append(bus)

    app.log_to_terminal(
        f">> Administrator permission is needed to share one or more {label.lower()} device(s) with usbipd.\n"
    )
    app.log_to_terminal(
        ">> A Windows UAC prompt may appear. Click Yes to allow USB device sharing.\n"
    )

    safe_label = str(label).lower().replace(" ", "_")
    ps1_path = app.runtime_dir / f"usbipd_bind_{safe_label}_admin.ps1"

    commands = [
        "$ErrorActionPreference = 'Continue'",
        "Write-Host ''",
        f"Write-Host 'TeLeRobot {label} sharing setup' -ForegroundColor Cyan",
        "Write-Host 'This window is running as Administrator.' -ForegroundColor Yellow",
        "Write-Host ''",
    ]

    for bus in unique_buses:
        commands.extend(
            [
                f"Write-Host 'Sharing {label} BUSID {bus} with usbipd...'",
                f"usbipd bind --busid {bus}",
                "Write-Host ''",
            ]
        )

    commands.extend(
        [
            f"Write-Host '{label} sharing setup complete.' -ForegroundColor Green",
            "Start-Sleep -Seconds 1",
        ]
    )

    ps1_path.write_text("\n".join(commands), encoding="utf-8")

    ps_arg = f'-NoProfile -ExecutionPolicy Bypass -File "{ps1_path}"'

    elevate_res = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            f"Start-Process PowerShell -Verb RunAs -Wait -ArgumentList '{ps_arg}'",
        ],
        capture_output=True,
        text=True,
        timeout=USBIPD_ELEVATION_TIMEOUT_SECONDS,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )

    elevate_text = ((elevate_res.stdout or "") + "\n" + (elevate_res.stderr or "")).strip()

    if elevate_res.returncode != 0:
        app.log_to_terminal(
            f"⚠️ Administrator {label} sharing step did not complete successfully: {elevate_text}\n"
        )
        return

    for bus in unique_buses:
        verify_res = subprocess.run(
            ["usbipd", "bind", "--busid", bus],
            capture_output=True,
            text=True,
            timeout=USBIPD_COMMAND_TIMEOUT_SECONDS,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )

        verify_text = ((verify_res.stdout or "") + "\n" + (verify_res.stderr or "")).strip()
        verify_lower = verify_text.lower()

        if (
            verify_res.returncode == 0
            or "already" in verify_lower
            or "shared" in verify_lower
            or "bound" in verify_lower
            or "attached" in verify_lower
        ):
            _record_owned_usbipd_bus(app, bus)
            app.log_to_terminal(f"✨ {label} BUSID {bus} is now shared with usbipd.\n")
        else:
            app.log_to_terminal(f"⚠️ {label} BUSID {bus} still does not appear shared: {verify_text}\n")


def attach_usbipd_device_to_wsl(app, busid, label, attempts=3):
    """Detach then attach one usbipd device to WSL with retries."""
    # This is the Windows USB ownership boundary. A headset/network loss is
    # handled by the server/session layer and is not USB attachment state.
    if _cancel_requested(app):
        return False, "cancelled"
    try:
        _run_bounded(
            ["usbipd", "detach", "--busid", busid],
            timeout=USBIPD_COMMAND_TIMEOUT_SECONDS,
            app=app,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except subprocess.TimeoutExpired:
        return False, "usbipd detach timed out"
    if _cancel_requested(app):
        return False, "cancelled"
    deadline = time.monotonic() + 0.8
    while time.monotonic() < deadline:
        if _cancel_requested(app):
            return False, "cancelled"
        time.sleep(min(0.1, max(0.0, deadline - time.monotonic())))

    attach_text = ""

    for attempt in range(1, attempts + 1):
        if _cancel_requested(app):
            return False, "cancelled"
        try:
            attach_res = _run_bounded(
                ["usbipd", "attach", "--wsl", "--busid", busid],
                timeout=USBIPD_COMMAND_TIMEOUT_SECONDS,
                app=app,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except subprocess.TimeoutExpired:
            attach_text = "usbipd attach timed out"
            attach_res = subprocess.CompletedProcess([], 1, "", attach_text)

        attach_text = ((attach_res.stdout or "") + "\n" + (attach_res.stderr or "")).strip()

        if attach_res.returncode == 0 or "already attached" in attach_text.lower():
            # Success is silent here by design: the caller logs the single
            # user-facing milestone once the device is fully usable (for the
            # arm, after the WSL serial port is known).  The detail still
            # travels in the return value for failure paths and debugging.
            return True, attach_text

        if attempt < attempts:
            app.log_to_terminal(f"⚠️ {label} BUSID {busid} attach attempt {attempt} failed. Retrying...\n")
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                if _cancel_requested(app):
                    return False, "cancelled"
                time.sleep(min(0.1, max(0.0, deadline - time.monotonic())))

    return False, attach_text


def release_usbipd_devices_to_windows(app, buses, label="Camera", settle_s=2.0):
    """Detach selected USB devices from WSL so Windows can open them again."""
    unique_buses = []
    for bus in buses or []:
        if bus and bus not in unique_buses:
            unique_buses.append(bus)

    if not unique_buses:
        return True

    all_released = True
    for bus in unique_buses:
        try:
            result = subprocess.run(
                ["usbipd", "detach", "--busid", bus],
                capture_output=True,
                text=True,
                timeout=15,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            output = ((result.stdout or "") + "\n" + (result.stderr or "")).strip()
            already_released = "not attached" in output.lower()
            if result.returncode == 0 or already_released:
                app.log_to_terminal(
                    f"✨ Released {label} BUSID {bus} from WSL for Windows use.\n"
                )
            else:
                all_released = False
                app.log_to_terminal(
                    f"⚠️ Could not confirm release of {label} BUSID {bus}: {output}\n"
                )
        except Exception as exc:
            all_released = False
            app.log_to_terminal(
                f"⚠️ Could not release {label} BUSID {bus} from WSL: {exc}\n"
            )

    if settle_s > 0:
        time.sleep(settle_s)
    return all_released


def find_wsl_serial_port(app, attempts=12, delay_s=1.0):
    """Find the first WSL serial port for the robot arm."""
    for _ in range(attempts):
        if _cancel_requested(app):
            return None
        try:
            res = _run_bounded(
                [
                    "wsl",
                    "--",
                    "bash",
                    "-lc",
                    "ls /dev/ttyACM* /dev/ttyUSB* 2>/dev/null | head -n 1 || true",
                ],
                timeout=5,
                app=app,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )

            port = (res.stdout or "").strip().splitlines()
            if port:
                detected = port[0].strip()

                _run_bounded(
                    ["wsl", "-u", "root", "chmod", "666", detected],
                    timeout=5,
                    app=app,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )

                return detected

        except Exception:
            if _cancel_requested(app):
                return None
        deadline = time.monotonic() + max(0.0, delay_s)
        while time.monotonic() < deadline:
            if _cancel_requested(app):
                return None
            time.sleep(min(0.1, max(0.0, deadline - time.monotonic())))

    return None
