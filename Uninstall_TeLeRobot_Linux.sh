#!/usr/bin/env bash
set -eu

project_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)

if [ "$(uname -s)" != Linux ]; then
    printf '%s\n' 'Uninstall_TeLeRobot_Linux.sh requires native Linux.' >&2
    exit 1
fi

exec "$project_dir/install/uninstall_linux.sh" "$@"
