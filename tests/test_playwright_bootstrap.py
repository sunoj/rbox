# Playwright API probe and dependency-repair flow without downloads or browser installations.
# Runs bootstrap bash with fixture commands; checks the embedded JavaScript sequence separately.
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from rbox import ensure


COMMANDS = {
    "npx": '''
printf 'npx|%s|%s|%s|%s|%s|%s\\n' "$PWD" "$HOME" "${USER:-root}" "$*" \
    "${npm_config_cache:-}" "${APT_CONFIG:-}" >> "$HOME/calls"
case "$*" in
    '-y playwright@'*' install chromium') test ! -f "$HOME/install-fails" ;;
    '-y playwright@'*' install-deps chromium')
        test "$(cat "$APT_CONFIG")" = "$(printf 'DPkg::Lock::Timeout "120";\nAcquire::EnableSrvRecords "false";')" || exit 2
        test ! -f "$HOME/deps-fail"
        ;;
    '-y --package=playwright@'*) exec bash -c "$4" ;;
    *) exit 2 ;;
esac
''',
    "timeout": '''
printf 'timeout|%s\\n' "$1" >> "$HOME/calls"
test "$1" = 90 || exit 2
shift
exec "$@"
''',
    "playwright": "exit 2\n",
    "node": '''
printf '%s' "$2" > "$HOME/probe.js"
printf 'node|%s|%s|%s|%s\\n' "$PWD" "$USER" "$PLAYWRIGHT_BROWSERS_PATH" "$3" >> "$HOME/calls"
count=$(cat "$HOME/probes" 2>/dev/null || echo 0)
count=$((count + 1))
printf '%s' "$count" > "$HOME/probes"
if [ -f "$HOME/probe-fails" ] || { [ "$count" = 1 ] && [ -f "$HOME/first-probe-fails" ]; }; then
    exit 1
fi
echo 'fixture browser version'
''',
}

MOCK_ROOT = '''
runuser() {
    test "$1 $2 $3" = '-u builder --' || return 2
    shift 3
    "$@"
}
mktemp() { command mktemp -d "$FIXTURE_ROOT/deps.XXXXXX"; }
'''


class PlaywrightBootstrapTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.home = self.root / "home"
        self.bin = self.home / ".rbox/tools/node/bin"
        self.bin.mkdir(parents=True)
        for name, body in COMMANDS.items():
            command = self.bin / name
            command.write_text("#!/bin/bash\nset -eu\n" + body)
            command.chmod(0o755)

    def bootstrap(self, *failures: str, version: str = "1.56.1") -> subprocess.CompletedProcess[str]:
        for name in failures:
            (self.home / name).touch()
        source = (ensure.BOOTSTRAP / "tools/playwright.sh").read_text()
        result = subprocess.run(
            ["/bin/bash", "-u", "-s", "--", "builder", version], input=MOCK_ROOT + source,
            env={"HOME": str(self.home), "PATH": os.defpath, "FIXTURE_ROOT": str(self.root),
                 "USER": "root", "TMPDIR": str(self.home)},
            cwd=self.root, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(list(self.root.glob("deps.*")), [])
        return result

    def calls(self, command: str) -> list[list[str]]:
        return [line.split("|")[1:] for line in (self.home / "calls").read_text().splitlines()
                if line.startswith(command + "|")]

    def assert_user_calls(self, version: str, probes: int) -> None:
        calls = [call for call in self.calls("npx") if "install-deps" not in call[3]]
        self.assertEqual(len(calls), 1 + probes)
        self.assertEqual(calls[0][3], f"-y playwright@{version} install chromium")
        for call in calls:
            self.assertEqual(call[:3], [str(self.home), str(self.home), "builder"])
            self.assertIn(f"playwright@{version}", call[3])
        self.assertEqual(self.calls("timeout"), [["90"]] * probes)
        for call in self.calls("node"):
            self.assertEqual(call, [str(self.home), "builder", str(self.home / ".cache/ms-playwright"),
                                    str(self.bin / "playwright")])

    def test_successful_api_probe_skips_dependency_install_and_uses_selected_package(self) -> None:
        result = self.bootstrap(version="latest")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "fixture browser version\n")
        self.assert_user_calls("latest", 1)
        source = (self.home / "probe.js").read_text()
        sequence = ["realpathSync(process.argv[1])", "chromium.launch()", "browser.newPage()",
                    'page.setContent("<h1>ok</h1>")', 'page.textContent("h1") !== "ok"',
                    "console.log(browser.version())", "browser.close()", "process.exit(1)"]
        positions = [source.index(step) for step in sequence]
        self.assertEqual(positions, sorted(positions))
        script = (ensure.BOOTSTRAP / "tools/playwright.sh").read_text()
        for obsolete in ("executablePath", "--headless", "--dump-dom"):
            self.assertNotIn(obsolete, script)

    def test_failed_probe_repairs_dependencies_as_root_then_reprobes(self) -> None:
        result = self.bootstrap("first-probe-fails")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_user_calls("1.56.1", 2)
        calls = self.calls("npx")
        dependencies = calls[2]
        directory = Path(dependencies[0])
        self.assertEqual(directory.parent, self.root)
        self.assertEqual(dependencies[1:4], [str(self.home), "root",
                                           "-y playwright@1.56.1 install-deps chromium"])
        self.assertEqual(dependencies[4:], [str(directory / "npm"), str(directory / "apt.conf")])

    def test_second_probe_failure_exits_nonzero_without_more_repairs(self) -> None:
        result = self.bootstrap("probe-fails")
        self.assertNotEqual(result.returncode, 0)
        self.assert_user_calls("1.56.1", 2)
        self.assertEqual(len(self.calls("npx")), 4)

    def test_dependency_failure_exits_nonzero_without_reprobing(self) -> None:
        result = self.bootstrap("first-probe-fails", "deps-fail")
        self.assertNotEqual(result.returncode, 0)
        self.assert_user_calls("1.56.1", 1)
        self.assertEqual(len(self.calls("npx")), 3)

    def test_install_failure_exits_nonzero_without_probing_or_repairing(self) -> None:
        result = self.bootstrap("install-fails")
        self.assertNotEqual(result.returncode, 0)
        self.assert_user_calls("1.56.1", 0)
        self.assertFalse((self.home / "probe.js").exists())
