"""Run one owned helper in a private process group with cooperative cancel."""

from __future__ import annotations

import argparse
import os
import signal
import subprocess
import sys
import time


def stop_child(child: subprocess.Popen) -> None:
    """Stop this helper's private group, including children that ignore TERM."""
    try:
        os.killpg(child.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        child.wait(timeout=15)
    except subprocess.TimeoutExpired:
        pass
    # The direct child may exit before a decoder/encoder descendant does.
    # Kill the remaining private group before certifying cancellation.
    try:
        os.killpg(child.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    child.wait(timeout=15)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cancel-file", required=True)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    command = list(args.command)
    if command[:1] == ["--"]:
        command = command[1:]
    if not command:
        print("owned subprocess command is missing", file=sys.stderr)
        return 2
    if os.path.exists(args.cancel_file):
        print("__OWNED_SUBPROCESS_EXITED__", flush=True)
        return 143
    child = subprocess.Popen(command, start_new_session=True)
    try:
        while child.poll() is None:
            if os.path.exists(args.cancel_file):
                stop_child(child)
                print("__OWNED_SUBPROCESS_EXITED__", flush=True)
                return 143
            time.sleep(0.1)
    except BaseException:
        stop_child(child)
        raise
    print("__OWNED_SUBPROCESS_EXITED__", flush=True)
    return int(child.returncode or 0)


if __name__ == "__main__":
    raise SystemExit(main())
