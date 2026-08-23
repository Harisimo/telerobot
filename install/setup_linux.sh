#!/usr/bin/env bash
set -eu

script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
project_dir=$(CDPATH= cd -- "$script_dir/.." && pwd)
mode=check
python_bin=python3.12
venv_dir="$project_dir/.venv"
source_lock="$script_dir/requirements-wsl-lock.txt"
profile_builder="$script_dir/linux_cpu_profile.py"
cpu_index=https://download.pytorch.org/whl/cpu

usage() {
    printf '%s\n' \
        'Usage: setup_linux.sh [--check | --dry-run | --install] [--venv PATH] [--python COMMAND]' \
        '' \
        '  --check     Read-only environment verification (default).' \
        '  --dry-run   Print the bounded installation plan without changing anything.' \
        '  --install   Install Ubuntu packages and the project environment.'
}

fail() {
    printf 'ERROR: %s\n' "$1" >&2
    exit 1
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --check|--dry-run|--install)
            mode=${1#--}
            ;;
        --venv)
            [ "$#" -ge 2 ] || fail '--venv requires a path'
            venv_dir=$2
            shift
            ;;
        --python)
            [ "$#" -ge 2 ] || fail '--python requires a command'
            python_bin=$2
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            usage >&2
            fail "unknown argument: $1"
            ;;
    esac
    shift
done

[ "$(uname -s)" = Linux ] || fail 'native setup requires Linux'
[ -f "$source_lock" ] || fail "missing dependency lock: $source_lock"
[ -f "$profile_builder" ] || fail "missing CPU profile builder: $profile_builder"

is_ubuntu_2404() {
    [ -r /etc/os-release ] || return 1
    # shellcheck disable=SC1091
    . /etc/os-release
    [ "${ID:-}" = ubuntu ] && [ "${VERSION_ID:-}" = 24.04 ]
}

is_wsl_mount() {
    case "$project_dir" in
        /mnt/*) return 0 ;;
        *) return 1 ;;
    esac
}

print_plan() {
    printf '%s\n' \
        'TeLeRobot native Linux setup plan (no changes made):' \
        '  1. Require Ubuntu 24.04 and Python 3.12.' \
        '  2. Install: python3.12, python3.12-venv, python3-pip, v4l-utils,' \
        '     openssl, ffmpeg, libgl1, and libglib2.0-0.' \
        "  3. Create virtual environment: $venv_dir" \
        '  4. Install pinned CPU-only torch 2.10.0 and torchvision 0.25.0.' \
        '  5. Install the exact non-GPU application profile and TeLeRobot.' \
        '  6. Run pip dependency and runtime import checks.' \
        '' \
        'No camera, serial device, robot, firewall, group, or udev setting is touched.'
}

if [ "$mode" = dry-run ]; then
    command -v "$python_bin" >/dev/null 2>&1 || fail "$python_bin is required to validate the package profile"
    "$python_bin" "$profile_builder" --source "$source_lock" --check
    print_plan
    exit 0
fi

if [ "$mode" = check ]; then
    status=0
    is_ubuntu_2404 || { printf '%s\n' 'MISSING: supported host is Ubuntu 24.04.'; status=1; }
    is_wsl_mount && { printf '%s\n' 'MISSING: move the checkout from /mnt to the native Linux filesystem.'; status=1; }
    for command_name in "$python_bin" ffmpeg openssl v4l2-ctl; do
        if ! command -v "$command_name" >/dev/null 2>&1; then
            printf 'MISSING: command %s\n' "$command_name"
            status=1
        fi
    done
    if command -v "$python_bin" >/dev/null 2>&1; then
        "$python_bin" "$profile_builder" --source "$source_lock" --check || status=1
    fi
    if [ ! -x "$venv_dir/bin/python" ]; then
        printf 'MISSING: virtual environment %s\n' "$venv_dir"
        status=1
    else
        "$venv_dir/bin/python" -c 'import aiohttp, aiortc, cv2, lerobot, placo, qrcode, scservo_sdk, telerobot, torch, yaml; assert torch.version.cuda is None, "CUDA-enabled torch is not the CPU profile"' || status=1
        "$venv_dir/bin/python" -m pip check || status=1
    fi
    if [ "$status" -eq 0 ]; then
        printf '%s\n' 'TeLeRobot native Linux environment check passed.'
    else
        printf '%s\n' 'TeLeRobot native Linux environment is not ready.'
    fi
    exit "$status"
fi

[ "$mode" = install ] || fail "unsupported mode: $mode"
is_ubuntu_2404 || fail 'the initial native release supports Ubuntu 24.04 only'
is_wsl_mount && fail 'copy or clone TeLeRobot onto the native Linux filesystem before installing'
command -v sudo >/dev/null 2>&1 || fail 'sudo is required to install Ubuntu packages'
command -v "$python_bin" >/dev/null 2>&1 || fail "$python_bin is required"

printf '%s\n' 'Installing the bounded TeLeRobot native Linux environment...'
sudo apt-get update
sudo apt-get install -y python3.12 python3.12-venv python3-pip v4l-utils openssl ffmpeg libgl1 libglib2.0-0

"$python_bin" -m venv "$venv_dir"
venv_python="$venv_dir/bin/python"
temporary_lock=$(mktemp)
trap 'rm -f -- "$temporary_lock"' EXIT HUP INT TERM
"$python_bin" "$profile_builder" --source "$source_lock" --output "$temporary_lock"
"$venv_python" -m pip install --upgrade pip wheel 'setuptools>=71,<81'
"$venv_python" -m pip install --index-url "$cpu_index" --no-deps torch==2.10.0 torchvision==0.25.0
"$venv_python" -m pip install --no-deps -r "$temporary_lock"
"$venv_python" -m pip install --no-deps -e "$project_dir"
"$venv_python" -m pip check
"$venv_python" -c 'import aiohttp, aiortc, cv2, lerobot, placo, qrcode, scservo_sdk, telerobot, torch, yaml; assert torch.version.cuda is None, "expected CPU-only torch"'
printf '%s\n' 'TeLeRobot native Linux environment installed. Run ./Run_UI_Linux.sh --preflight next.'
