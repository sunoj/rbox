#!/usr/bin/env bash
# Install and launch Playwright Chromium, repairing OS dependencies only after a failed probe.
# Inputs: build user and exact/latest version; requires root, runuser and the declared Node tool.
set -euo pipefail
user=$1
version=$2
export PATH="$HOME/.rbox/tools/node/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export PLAYWRIGHT_BROWSERS_PATH="$HOME/.cache/ms-playwright"
playwright_user() {
    runuser -u "$user" -- env -i HOME="$HOME" USER="$user" LOGNAME="$user" \
        PATH="$PATH" PLAYWRIGHT_BROWSERS_PATH="$PLAYWRIGHT_BROWSERS_PATH" \
        bash -s -- "$version" "$1" <<'PLAYWRIGHT'
set -euo pipefail
cd "$HOME"
if [ "$2" = install ]; then
    exec npx -y "playwright@$1" install chromium
fi
exec timeout 90 npx -y --package="playwright@$1" -c 'node -e '\''
const { chromium } = require(require("path").dirname(require("fs").realpathSync(process.argv[1])));
(async () => {
    const browser = await chromium.launch();
    const page = await browser.newPage();
    await page.setContent("<h1>ok</h1>");
    if (await page.textContent("h1") !== "ok") throw new Error("Playwright content probe failed");
    console.log(browser.version());
    await browser.close();
})().catch(error => { console.error(error); process.exit(1); });
'\'' "$(command -v playwright)"'
PLAYWRIGHT
}
playwright_user install
if ! playwright_user probe; then
    temporary=$(mktemp -d)
    trap 'rm -rf -- "$temporary"' EXIT
    printf 'DPkg::Lock::Timeout "120";\nAcquire::EnableSrvRecords "false";\n' > "$temporary/apt.conf"
    cd "$temporary"
    env APT_CONFIG="$temporary/apt.conf" DEBIAN_FRONTEND=noninteractive \
        npm_config_cache="$temporary/npm" npx -y "playwright@$version" install-deps chromium
    playwright_user probe
fi
