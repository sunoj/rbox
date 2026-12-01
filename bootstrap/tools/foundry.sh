#!/usr/bin/env bash
# Install and probe Foundry in the build user's home.
# Inputs: build user and Foundry version; requires root, runuser and curl.
set -euo pipefail
user=$1
foundry=$2
runuser -u "$user" -- env -i HOME="$HOME" USER="$user" LOGNAME="$user" \
    PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    bash -s -- "$foundry" <<'FOUNDRY'
set -euo pipefail
cd "$HOME"
export FOUNDRY_DIR="$HOME/.foundry"
export PATH="$HOME/.cargo/bin:$FOUNDRY_DIR/bin:$PATH"
if [ ! -x "$FOUNDRY_DIR/bin/foundryup" ]; then
    installer=$(mktemp)
    trap 'rm -f "$installer"' EXIT
    curl --proto '=https' --tlsv1.2 --fail --location --connect-timeout 20 --max-time 180 \
        https://raw.githubusercontent.com/foundry-rs/foundryup/HEAD/foundryup-init.sh -o "$installer"
    bash "$installer" -y
    rm -f "$installer"
    trap - EXIT
fi
"$FOUNDRY_DIR/bin/foundryup" --install "$1"
"$FOUNDRY_DIR/bin/forge" --version
"$FOUNDRY_DIR/bin/cast" --version
"$FOUNDRY_DIR/bin/anvil" --version
FOUNDRY
