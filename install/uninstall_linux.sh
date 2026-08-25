#!/usr/bin/env bash
set -eu

script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
project_dir=$(CDPATH= cd -- "$script_dir/.." && pwd)
runtime_dir="$project_dir/.runtime"
state_dir="$runtime_dir/linux/install"
owned_packages_file="$state_dir/apt_packages_owned.txt"
owned_groups_file="$state_dir/groups_owned.txt"
platform_receipt="$state_dir/platform.txt"
calibration_dir="$HOME/.cache/huggingface/lerobot/calibration/robots/so_follower"

[ "$(uname -s)" = Linux ] || {
    printf '%s\n' 'ERROR: native Linux uninstall requires Linux.' >&2
    exit 1
}
if [ -n "${WSL_INTEROP:-}" ] || grep -Eqi '(microsoft|wsl)' /proc/sys/kernel/osrelease 2>/dev/null; then
    printf '%s\n' 'ERROR: this removes only the native Linux edition; use Uninstall_TeLeRobot.bat on Windows.' >&2
    exit 1
fi
if [ -f "$platform_receipt" ] && [ "$(sed -n '1p' "$platform_receipt")" != native_linux ]; then
    printf '%s\n' 'ERROR: the installation receipt belongs to another platform.' >&2
    exit 1
fi

ask_yes_no() {
    printf '%s [y/N] ' "$1"
    read -r answer || answer=''
    case "$answer" in
        y|Y|yes|YES|Yes) return 0 ;;
        *) return 1 ;;
    esac
}

safe_remove_project_dir() {
    target=$1
    expected=$2
    [ -e "$target" ] || return 0
    resolved=$(realpath -m -- "$target")
    [ "$resolved" = "$expected" ] || {
        printf 'ERROR: refusing unexpected removal path: %s\n' "$resolved" >&2
        exit 1
    }
    rm -rf -- "$resolved"
}

printf '%s\n' 'TeLeRobot native Linux uninstall'
printf '%s\n' 'The program source is always preserved.'
ask_yes_no 'Continue and remove the installed Linux environment?' || {
    printf '%s\n' 'Uninstall cancelled.'
    exit 0
}

remove_datasets=false
remove_checkpoints=false
remove_calibration=false
ask_yes_no "Permanently delete project datasets at '$project_dir/datasets'?" && remove_datasets=true
ask_yes_no "Permanently delete training checkpoints at '$project_dir/checkpoints'?" && remove_checkpoints=true
ask_yes_no "Permanently delete robot calibration at '$calibration_dir'?" && remove_calibration=true

lock_file="$runtime_dir/linux/launcher.lock"
if [ -f "$lock_file" ]; then
    launcher_pid=$(sed -n '1p' "$lock_file" 2>/dev/null || true)
    case "$launcher_pid" in
        ''|*[!0-9]*) launcher_pid='' ;;
    esac
    if [ -n "$launcher_pid" ] && [ -r "/proc/$launcher_pid/cmdline" ] && \
       tr '\0' ' ' < "/proc/$launcher_pid/cmdline" | grep -Fq 'launcher.linux_main'; then
        kill -INT "$launcher_pid" 2>/dev/null || true
        attempts=0
        while kill -0 "$launcher_pid" 2>/dev/null && [ "$attempts" -lt 20 ]; do
            sleep 1
            attempts=$((attempts + 1))
        done
        if kill -0 "$launcher_pid" 2>/dev/null; then
            kill -TERM "$launcher_pid" 2>/dev/null || true
        fi
    fi
fi

owned_packages=''
if [ -f "$owned_packages_file" ]; then
    while IFS= read -r package; do
        case "$package" in
            python3.12|python3.12-venv|python3-pip|v4l-utils|openssl|ffmpeg|libgl1|libglib2.0-0)
                owned_packages="$owned_packages $package"
                ;;
        esac
    done < "$owned_packages_file"
fi
owned_groups=''
if [ -f "$owned_groups_file" ]; then
    owned_groups=$(tr '\n' ' ' < "$owned_groups_file")
fi

safe_remove_project_dir "$project_dir/.venv" "$project_dir/.venv"
safe_remove_project_dir "$runtime_dir" "$runtime_dir"
safe_remove_project_dir "$project_dir/ssl_cert" "$project_dir/ssl_cert"
rm -f -- "$project_dir/config.linux.yaml"

if $remove_datasets; then
    safe_remove_project_dir "$project_dir/datasets" "$project_dir/datasets"
fi
if $remove_checkpoints; then
    safe_remove_project_dir "$project_dir/checkpoints" "$project_dir/checkpoints"
fi
if $remove_calibration; then
    if [ -L "$calibration_dir" ]; then
        printf '%s\n' 'ERROR: refusing a symlinked calibration directory.' >&2
        exit 1
    fi
    calibration_parent=$(realpath -m -- "$HOME/.cache/huggingface/lerobot/calibration/robots")
    resolved_calibration=$(realpath -m -- "$calibration_dir")
    expected_calibration="$calibration_parent/so_follower"
    [ "$resolved_calibration" = "$expected_calibration" ] || {
        printf '%s\n' 'ERROR: refusing unexpected calibration path.' >&2
        exit 1
    }
    rm -rf -- "$resolved_calibration"
fi

if [ -n "$owned_packages" ]; then
    # Every name came from setup's fixed apt package list and ownership file.
    # shellcheck disable=SC2086
    sudo apt-get remove --purge -y $owned_packages
    sudo apt-get autoremove --purge -y
fi
for group in $owned_groups; do
    case "$group" in
        dialout|video) sudo gpasswd -d "$(id -un)" "$group" >/dev/null 2>&1 || true ;;
    esac
done

printf '%s\n' 'TeLeRobot native Linux environment removed. Program files were preserved.'
