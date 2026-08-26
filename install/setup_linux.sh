#!/usr/bin/env bash
set -eu

script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
project_dir=$(CDPATH= cd -- "$script_dir/.." && pwd)
mode=check
profile=auto
python_bin=python3.12
venv_dir="$project_dir/.venv"
source_lock="$script_dir/requirements-wsl-lock.txt"
profile_builder="$script_dir/linux_cpu_profile.py"
cpu_index=https://download.pytorch.org/whl/cpu
state_dir="$project_dir/.runtime/linux/install"
owned_packages_file="$state_dir/apt_packages_owned.txt"
owned_groups_file="$state_dir/groups_owned.txt"
platform_receipt="$state_dir/platform.txt"
apt_packages='python3.12 python3.12-venv python3-pip v4l-utils openssl ffmpeg libgl1 libglib2.0-0t64'

record_owned_item() {
    file=$1
    item=$2
    mkdir -p "$(dirname -- "$file")"
    if [ ! -f "$file" ] || ! grep -Fxq -- "$item" "$file"; then
        printf '%s\n' "$item" >> "$file"
    fi
}

usage() {
    printf '%s\n' \
        'Usage: setup_linux.sh [--check | --dry-run | --install] [--profile auto|cpu|nvidia] [--venv PATH] [--python COMMAND]' \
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
        --profile)
            [ "$#" -ge 2 ] || fail '--profile requires auto, cpu, or nvidia'
            profile=$2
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

case "$profile" in
    auto|cpu|nvidia) ;;
    *) fail '--profile requires auto, cpu, or nvidia' ;;
esac

resolved_profile=$profile
if [ "$resolved_profile" = auto ]; then
    stored_profile=''
    if [ -f "$state_dir/profile.txt" ]; then
        stored_profile=$(sed -n '1p' "$state_dir/profile.txt" 2>/dev/null || true)
    fi
    if [ "$stored_profile" = cpu ] || [ "$stored_profile" = nvidia ]; then
        resolved_profile=$stored_profile
    elif command -v nvidia-smi >/dev/null 2>&1 && nvidia-smi >/dev/null 2>&1; then
        resolved_profile=nvidia
    else
        resolved_profile=cpu
    fi
fi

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

is_wsl_host() {
    [ -n "${WSL_INTEROP:-}" ] || grep -Eqi '(microsoft|wsl)' /proc/sys/kernel/osrelease 2>/dev/null
}

print_plan() {
    printf '%s\n' \
        'TeLeRobot native Linux setup plan (no changes made):' \
        '  1. Require Ubuntu 24.04 and Python 3.12.' \
        '  2. Install: python3.12, python3.12-venv, python3-pip, v4l-utils,' \
        '     openssl, ffmpeg, libgl1, and libglib2.0-0t64.' \
        "  3. Create virtual environment: $venv_dir" \
        "  4. Install the pinned $resolved_profile dependency profile." \
        '  5. Install the exact non-GPU application profile and TeLeRobot.' \
        '  6. Generate a local HTTPS certificate for localhost and the LAN IP.' \
        '  7. Add the current user to dialout/video only when membership is missing.' \
        '  8. Run pip dependency and runtime import checks.' \
        '' \
        'No camera, serial device, robot, firewall, or udev setting is touched.'
}

if [ "$mode" = dry-run ]; then
    command -v "$python_bin" >/dev/null 2>&1 || fail "$python_bin is required to validate the package profile"
    if [ "$resolved_profile" = cpu ]; then
        "$python_bin" "$profile_builder" --source "$source_lock" --check
    fi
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
        "$venv_dir/bin/python" -c 'import accelerate, aiohttp, aiortc, cv2, lerobot, num2words, placo, qrcode, scipy, scservo_sdk, telerobot, torch, transformers, yaml' || status=1
        if [ "$resolved_profile" = cpu ]; then
            "$venv_dir/bin/python" -c 'import torch; assert torch.version.cuda is None, "CUDA-enabled torch is not the CPU profile"' || status=1
        else
            "$venv_dir/bin/python" -c 'import torch; assert torch.version.cuda is not None and torch.cuda.is_available(), "NVIDIA profile cannot access the GPU"' || status=1
        fi
        "$venv_dir/bin/python" -m pip check || status=1
    fi
    if [ ! -f "$project_dir/ssl_cert/server.key" ] || \
       [ ! -f "$project_dir/ssl_cert/server.crt" ] || \
       ! openssl x509 -in "$project_dir/ssl_cert/server.crt" -noout -checkend 86400 >/dev/null 2>&1; then
        printf '%s\n' 'MISSING: valid local HTTPS certificate.'
        status=1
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
is_wsl_host && fail 'native Linux setup cannot run inside WSL; use Setup_TeLeRobot.bat on Windows'
is_wsl_mount && fail 'copy or clone TeLeRobot onto the native Linux filesystem before installing'
command -v sudo >/dev/null 2>&1 || fail 'sudo is required to install Ubuntu packages'
command -v "$python_bin" >/dev/null 2>&1 || fail "$python_bin is required"

printf '%s\n' 'Installing the bounded TeLeRobot native Linux environment...'
missing_packages=''
for package in $apt_packages; do
    if ! dpkg-query -W -f='${Status}' "$package" 2>/dev/null | grep -Fq 'install ok installed'; then
        missing_packages="$missing_packages $package"
    fi
done
if [ -n "$missing_packages" ]; then
    sudo apt-get update
    # shellcheck disable=SC2086
    sudo apt-get install -y $missing_packages
    for package in $missing_packages; do
        record_owned_item "$owned_packages_file" "$package"
    done
else
    printf '%s\n' 'All declared Ubuntu system packages are already installed.'
fi

current_user=$(id -un)
for group in dialout video; do
    if ! id -nG "$current_user" | tr ' ' '\n' | grep -Fxq -- "$group"; then
        sudo usermod -aG "$group" "$current_user"
        record_owned_item "$owned_groups_file" "$group"
    fi
done

"$python_bin" -m venv "$venv_dir"
venv_python="$venv_dir/bin/python"
temporary_lock=$(mktemp)
trap 'rm -f -- "$temporary_lock"' EXIT HUP INT TERM
"$venv_python" -m pip install --upgrade pip wheel 'setuptools>=71,<81'
if [ "$resolved_profile" = cpu ]; then
    "$python_bin" "$profile_builder" --source "$source_lock" --output "$temporary_lock"
    "$venv_python" -m pip install --index-url "$cpu_index" --no-deps torch==2.10.0 torchvision==0.25.0
    "$venv_python" -m pip install --no-deps -r "$temporary_lock"
else
    nvidia-smi >/dev/null 2>&1 || fail 'the NVIDIA profile requires a working NVIDIA driver and nvidia-smi'
    "$venv_python" -m pip install --no-deps -r "$source_lock"
fi
"$venv_python" -m pip install --no-deps -e "$project_dir"
"$venv_python" -m pip check
"$venv_python" -c 'import accelerate, aiohttp, aiortc, cv2, lerobot, num2words, placo, qrcode, scipy, scservo_sdk, telerobot, torch, transformers, yaml'
if [ "$resolved_profile" = cpu ]; then
    "$venv_python" -c 'import torch; assert torch.version.cuda is None, "expected CPU-only torch"'
else
    "$venv_python" -c 'import torch; assert torch.version.cuda is not None and torch.cuda.is_available(), "NVIDIA profile cannot access the GPU"'
fi
mkdir -p "$state_dir"
printf '%s\n' "$resolved_profile" > "$state_dir/profile.txt"
printf '%s\n' 'native_linux' > "$platform_receipt"

lan_ip=$("$python_bin" -c 'import socket
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
try:
    s.connect(("10.255.255.255", 1))
    print(s.getsockname()[0])
except OSError:
    print("127.0.0.1")
finally:
    s.close()')
case "$lan_ip" in
    ''|*[!0-9.]*) lan_ip=127.0.0.1 ;;
esac
certificate_dir="$project_dir/ssl_cert"
mkdir -p "$certificate_dir"
if [ ! -f "$certificate_dir/server.key" ] || \
   [ ! -f "$certificate_dir/server.crt" ] || \
   ! openssl x509 -in "$certificate_dir/server.crt" -noout -checkip "$lan_ip" >/dev/null 2>&1; then
    openssl req -x509 -newkey rsa:4096 \
        -keyout "$certificate_dir/server.key.new" \
        -out "$certificate_dir/server.crt.new" \
        -days 365 -nodes -subj '/CN=localhost' \
        -addext "subjectAltName=DNS:localhost,IP:127.0.0.1,IP:$lan_ip"
    mv "$certificate_dir/server.key.new" "$certificate_dir/server.key"
    mv "$certificate_dir/server.crt.new" "$certificate_dir/server.crt"
fi
chmod 600 "$certificate_dir/server.key"
if [ -s "$owned_groups_file" ]; then
    printf '%s\n' 'Device group access was added. Log out and back in before hardware testing.'
fi
printf '%s\n' 'TeLeRobot native Linux environment installed. Run ./Run_UI_Linux.sh --preflight next.'
