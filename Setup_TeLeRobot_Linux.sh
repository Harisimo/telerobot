#!/usr/bin/env bash
set -eu

project_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)

if [ "$(uname -s)" != Linux ]; then
    printf '%s\n' 'Setup_TeLeRobot_Linux.sh requires native Linux.' >&2
    exit 1
fi

if [ -n "${WSL_INTEROP:-}" ] || grep -Eqi '(microsoft|wsl)' /proc/sys/kernel/osrelease 2>/dev/null; then
    printf '%s\n' \
        'Setup_TeLeRobot_Linux.sh installs the native Linux edition and cannot run inside WSL.' \
        'On Windows, run Setup_TeLeRobot.bat instead.' >&2
    exit 1
fi

if [ "$#" -eq 0 ]; then
    set -- --install
fi

exec "$project_dir/install/setup_linux.sh" "$@"
