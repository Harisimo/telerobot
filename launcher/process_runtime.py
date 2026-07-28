"""Injected non-UI primitives for launcher-managed helper processes."""

import threading
from subprocess import TimeoutExpired


WSL_TERMINATION_PATTERNS = {
    "policy rollout": "[r]un_policy_rollout.py",
    "reset helper": "[_]request_server_reset.py",
    "dataset pose helper": "[_]request_dataset_pose.py",
    "training": "[l]erobot_train.py",
}


def register_process(lock, registry, label, process):
    with lock:
        registry[id(process)] = (label, process)


def unregister_process(lock, registry, process):
    with lock:
        registry.pop(id(process), None)


def taskkill_argv(process):
    return ["taskkill", "/F", "/T", "/PID", str(process.pid)]


def wsl_termination_argv(label):
    pattern = WSL_TERMINATION_PATTERNS.get(label)
    if pattern is None:
        return None
    return ["wsl.exe", "--", "bash", "-lc", f"pkill -9 -f '{pattern}' || true"]


def collect_process_output(process, timeout, terminate, unregister, stdout_callback=None):
    """Drain streams concurrently; inject lifecycle callbacks owned by launcher."""
    stdout_lines = []
    stderr_lines = []

    def read(stream, destination, callback=None):
        if stream is None:
            return
        try:
            for line in iter(stream.readline, ""):
                if not line:
                    break
                destination.append(line)
                if callback is not None:
                    callback(line)
        except (OSError, ValueError):
            pass

    readers = []
    if process.stdout is not None:
        readers.append(
            threading.Thread(
                target=read,
                args=(process.stdout, stdout_lines, stdout_callback),
                daemon=True,
            )
        )
    if process.stderr is not None and process.stderr is not process.stdout:
        readers.append(
            threading.Thread(
                target=read,
                args=(process.stderr, stderr_lines),
                daemon=True,
            )
        )
    for reader in readers:
        reader.start()
    try:
        process.wait(timeout=timeout)
    except TimeoutExpired:
        terminate(process)
        raise
    finally:
        for reader in readers:
            reader.join(timeout=5)
        unregister(process)
    return "".join(stdout_lines), "".join(stderr_lines)
