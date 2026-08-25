#!/usr/bin/env bash
set -eu

project_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)

if [ "$(uname -s)" != Linux ]; then
    printf '%s\n' 'Uninstall_TeLeRobot_Linux.sh requires native Linux.' >&2
    exit 1
fi

if [ -n "${WSL_INTEROP:-}" ] || grep -Eqi '(microsoft|wsl)' /proc/sys/kernel/osrelease 2>/dev/null; then
    printf '%s\n' \
        'Uninstall_TeLeRobot_Linux.sh removes the native Linux edition and cannot run inside WSL.' \
        'On Windows, run Uninstall_TeLeRobot.bat instead.' >&2
    exit 1
fi

exec "$project_dir/install/uninstall_linux.sh" "$@"
