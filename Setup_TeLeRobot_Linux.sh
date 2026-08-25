#!/usr/bin/env bash
set -eu

project_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)

if [ "$(uname -s)" != Linux ]; then
    printf '%s\n' 'Setup_TeLeRobot_Linux.sh requires native Linux.' >&2
    exit 1
fi

if [ "$#" -eq 0 ]; then
    set -- --install
fi

exec "$project_dir/install/setup_linux.sh" "$@"
