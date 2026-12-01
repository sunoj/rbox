#!/usr/bin/env bash
# Restore and probe a Debian/Ubuntu base build environment in the login home.
# Inputs: build user and apt packages; requires root, bash and apt.
set -euo pipefail
user=$1
shift
export DEBIAN_FRONTEND=noninteractive

command -v apt-get >/dev/null || { echo 'Only apt-based boxes are supported' >&2; exit 1; }
test "$(id -u)" = 0 || { echo 'Bootstrap admin must be root' >&2; exit 1; }
missing=()
for package in ca-certificates curl git python3-venv "$@"; do
    installed=$(dpkg-query -W -f='${Status}' "$package" 2>/dev/null || true)
    [ "$installed" = 'install ok installed' ] || missing+=("$package")
done
if [ "${#missing[@]}" -gt 0 ]; then
    # Fake-IP DNS proxies answer apt's SRV lookups with proxy addresses; A records stay real.
    printf 'Acquire::EnableSrvRecords "false";\n' > /etc/apt/apt.conf.d/99rbox-no-srv-records
    chmod 0644 /etc/apt/apt.conf.d/99rbox-no-srv-records
    apt-get -o DPkg::Lock::Timeout=120 update
    apt-get -o DPkg::Lock::Timeout=120 install -y --no-install-recommends "${missing[@]}"
fi
for package in "$@"; do
    test "$(dpkg-query -W -f='${Status}' "$package")" = 'install ok installed'
    case "$package" in
        lld) command -v ld.lld ;;
        build-essential) command -v cc c++ make ;;
        libssl-dev) pkg-config --exists openssl ;;
        git|rsync|pkg-config|curl) command -v "$package" ;;
    esac
done
# Box-side helpers need tomllib (3.11+). This checks python3 on ensure's fixed system PATH,
# which matches the default ssh session PATH; a user profile that reorders PATH is not covered.
if ! python3 -c 'import sys, tomllib; sys.exit(sys.version_info < (3, 11))'; then
    echo "rbox needs python3 >= 3.11 on the box; $(command -v python3 || echo python3) is $(python3 --version 2>&1)" >&2
    exit 1
fi
getconf ARG_MAX
df -Pk "$HOME"
