#!/usr/bin/env bash
# Install verified official linux-x64 Node tarballs in the build user's home.
# Inputs: build user and major/exact version; requires root, runuser, curl and Python.
set -euo pipefail
user=$1
version=$2
runuser -u "$user" -- env -i HOME="$HOME" USER="$user" LOGNAME="$user" \
    PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    bash -s -- "$version" <<'NODE'
set -euo pipefail
cd "$HOME"
request=$1
destination="$HOME/.rbox/tools/node"
export PATH="$destination/bin:$PATH"
installed=$("$destination/bin/node" --version 2>/dev/null || true)
matches=0
if [[ "$request" =~ ^[0-9]+$ ]]; then
    [[ "$installed" == v"$request".* ]] && matches=1
elif [[ "$request" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
    [ "$installed" = "v$request" ] && matches=1
else
    echo 'Node version must be a major or exact version' >&2
    exit 1
fi
if [ "$matches" = 0 ]; then
    test "$(uname -s)-$(uname -m)" = Linux-x86_64 || {
        echo 'Node bootstrap requires linux-x64' >&2; exit 1;
    }
    temporary=$(mktemp -d)
    staging=
    trap 'rm -rf -- "$temporary" "$staging"' EXIT
    fetch() {
        curl --proto '=https' --tlsv1.2 --fail --location --connect-timeout 20 --max-time 180 "$@"
    }
    version=$request
    if [[ "$request" =~ ^[0-9]+$ ]]; then
        fetch https://nodejs.org/dist/index.json -o "$temporary/index.json"
        version=$(python3 - "$temporary/index.json" "$request" <<'RESOLVE'
import json
import sys
with open(sys.argv[1]) as stream:
    releases = json.load(stream)
versions = [item["version"][1:] for item in releases
            if item["version"].startswith("v" + sys.argv[2] + ".")
            and "linux-x64" in item["files"]]
if not versions:
    raise SystemExit("No official linux-x64 Node release for requested major")
print(max(versions, key=lambda value: tuple(map(int, value.split(".")))))
RESOLVE
)
    fi
    archive="node-v$version-linux-x64.tar.gz"
    url="https://nodejs.org/dist/v$version"
    fetch "$url/$archive" -o "$temporary/$archive"
    fetch "$url/SHASUMS256.txt" -o "$temporary/SHASUMS256.txt"
    (
        cd "$temporary"
        awk -v name="$archive" '$2 == name {print; found=1} END {if (!found) exit 1}' \
            SHASUMS256.txt > checksum
        sha256sum --check checksum
    )
    mkdir -p "$HOME/.rbox/tools"
    staging=$(mktemp -d "$HOME/.rbox/tools/node.XXXXXX")
    tar -xzf "$temporary/$archive" --strip-components=1 -C "$staging"
    rm -rf -- "$destination"
    mv -- "$staging" "$destination"
fi
"$destination/bin/node" --version
"$destination/bin/npm" --version
NODE
