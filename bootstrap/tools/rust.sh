#!/usr/bin/env bash
# Install and probe Rust, ziglang and cargo-zigbuild in the build user's home.
# Inputs: build user and Rust toolchain; requires root, runuser, curl and python3-venv.
set -euo pipefail
user=$1
rust=$2
runuser -u "$user" -- env -i HOME="$HOME" USER="$user" LOGNAME="$user" \
    PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    bash -s -- "$rust" <<'RUSTUP'
set -euo pipefail
cd "$HOME"
rust=$1
export CARGO_HOME="$HOME/.cargo" RUSTUP_HOME="$HOME/.rustup"
export PATH="$CARGO_HOME/bin:$PATH"
if [ ! -x "$CARGO_HOME/bin/rustup" ]; then
    installer=$(mktemp)
    trap 'rm -f "$installer"' EXIT
    curl --proto '=https' --tlsv1.2 --fail --location --connect-timeout 20 --max-time 180 \
        https://sh.rustup.rs -o "$installer"
    bash "$installer" -y --no-modify-path --profile minimal --default-toolchain none
    rm -f "$installer"
    trap - EXIT
fi
"$CARGO_HOME/bin/rustup" toolchain install "$rust" --profile minimal \
    --component rustfmt --component clippy
"$CARGO_HOME/bin/rustup" default "$rust"
"$CARGO_HOME/bin/rustup" run "$rust" rustc --version
"$CARGO_HOME/bin/rustup" run "$rust" cargo --version
venv="$HOME/.rbox/ziglang"
python3 -m venv "$venv"
"$venv/bin/python" -m pip install --disable-pip-version-check ziglang cargo-zigbuild
ln -sf "$venv/bin/cargo-zigbuild" "$CARGO_HOME/bin/cargo-zigbuild"
printf '#!/bin/sh\nexec "%s/bin/python" -m ziglang "$@"\n' "$venv" > "$CARGO_HOME/bin/zig"
chmod +x "$CARGO_HOME/bin/zig"
# --version is a top-level flag; cargo zigbuild --version is rejected by clap.
"$CARGO_HOME/bin/cargo-zigbuild" --version
zig version
RUSTUP
