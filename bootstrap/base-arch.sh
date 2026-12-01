#!/usr/bin/env bash
# Restore and probe an Arch base build environment in the login home.
# Inputs: build user and pacman packages; requires root, bash and Arch Linux.
set -euo pipefail
user=$1
shift
test "$(id -u)" = 0 || { echo 'Bootstrap admin must be root' >&2; exit 1; }
. /etc/os-release
test "${ID:-}" = arch || { echo 'Arch bootstrap requires an Arch Linux host' >&2; exit 1; }
command -v pacman >/dev/null || { echo 'Arch bootstrap requires pacman' >&2; exit 1; }
missing=()
for package in ca-certificates curl git python "$@"; do
    pacman -Q "$package" >/dev/null 2>&1 || missing+=("$package")
done
if [ "${#missing[@]}" -gt 0 ]; then
    deadline=$((SECONDS + 120))
    while [ -e /var/lib/pacman/db.lck ]; do
        if [ "$SECONDS" -ge "$deadline" ]; then
            echo 'Pacman lock /var/lib/pacman/db.lck did not clear within 120 seconds' >&2
            exit 1
        fi
        sleep 1
    done
    pacman -Syu --needed --noconfirm "${missing[@]}"
fi
for package in ca-certificates curl git python "$@"; do
    pacman -Q "$package" >/dev/null
    case "$package" in
        base-devel) for tool in cc c++ make; do command -v "$tool"; done ;;
        openssl) pkg-config --exists openssl ;;
        lld) command -v ld.lld ;;
        git|rsync|curl|pkgconf) command -v "$package" ;;
        python) python -m venv --help >/dev/null ;;
    esac
done
getconf ARG_MAX
df -Pk "$HOME"
