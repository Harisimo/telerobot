#!/usr/bin/env bash
set -eu

project_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)

if [ "$(uname -s)" != "Linux" ]; then
    echo "Run_UI_Linux.sh requires native Linux. Use Run_UI.bat on Windows." >&2
    exit 1
fi

if [ -n "${TELEROBOT_LINUX_PYTHON:-}" ]; then
    python_bin=$TELEROBOT_LINUX_PYTHON
elif [ -x "$project_dir/.venv/bin/python" ]; then
    python_bin=$project_dir/.venv/bin/python
elif command -v python3.12 >/dev/null 2>&1; then
    python_bin=$(command -v python3.12)
else
    echo "Python 3.12 was not found. Configure TELEROBOT_LINUX_PYTHON." >&2
    exit 1
fi

if ! "$python_bin" -c 'import sys; raise SystemExit(sys.version_info[:2] != (3, 12))'; then
    echo "TeLeRobot native Linux currently requires Python 3.12." >&2
    exit 1
fi

cd "$project_dir"
exec "$python_bin" -u -m launcher.linux_main "$@"
