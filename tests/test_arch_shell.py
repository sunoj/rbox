# Execute the Arch base bootstrap with fake package commands and local lock fixtures.
# Covers idempotence, lock bounds, host guards and verification without installations.
import os
import shlex
import subprocess
import tempfile
import unittest
from pathlib import Path

from rbox import ensure


STUBS = '''
id() { echo "${ROOT_UID:-0}"; }
pacman() {
    echo "pacman $*" >> "$LOG"
    if [ "$1" = -Q ]; then
        [ "$2" != "${MISSING:-}" ] || [ -f "$HOME/installed" ]
    else
        [ "${INSTALL_FAIL:-0}" = 0 ] || return 1
        [ "${STILL_MISSING:-0}" = 1 ] || touch "$HOME/installed"
    fi
}
command() {
    echo "command $*" >> "$LOG"
    [ "$*" != "-v ${BAD_COMMAND:-}" ]
}
pkg-config() { echo "pkg-config $*" >> "$LOG"; [ "${BAD_SSL:-0}" = 0 ]; }
python() { echo "python $*" >> "$LOG"; }
getconf() { echo "getconf $*" >> "$LOG"; }
df() { echo "df $*" >> "$LOG"; }
sleep() {
    echo "sleep $*" >> "$LOG"
    if [ "${RELEASE_LOCK:-0}" = 1 ]; then rm "$HOME/db.lck"; else SECONDS=$((SECONDS + 120)); fi
}
'''
PACKAGES = ["base-devel", "openssl", "lld", "rsync", "pkgconf"]


class ArchShellTests(unittest.TestCase):
    def run_script(self, *, locked: bool = False, distro: str = "arch",
                   **settings: str) -> tuple[subprocess.CompletedProcess[str], str]:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            release = root / "os-release"
            release.write_text(f'ID={distro}\n')
            log = root / "commands"
            log.touch()
            if locked:
                (root / "db.lck").touch()
            source = (ensure.BOOTSTRAP / "base-arch.sh").read_text()
            source = source.replace('/etc/os-release', shlex.quote(str(release)))
            source = source.replace('/var/lib/pacman/db.lck', str(root / 'db.lck'))
            result = subprocess.run(
                ["bash", "-s", "--", "builder", *PACKAGES], input=STUBS + source,
                env={"PATH": os.defpath, "HOME": directory, "LOG": str(log), **settings},
                capture_output=True, text=True, timeout=5)
            return result, log.read_text()

    def test_installed_packages_skip_upgrade_and_run_all_probes(self) -> None:
        result, log = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("pacman -S", log)
        for package in ["ca-certificates", "curl", "git", "python", *PACKAGES]:
            self.assertEqual(log.count(f"pacman -Q {package}\n"), 2)
        for probe in ("command -v cc", "command -v c++", "command -v make", "pkg-config --exists openssl",
                      "command -v ld.lld", "command -v rsync", "command -v pkgconf",
                      "command -v git", "command -v curl", "python -m venv --help",
                      "getconf ARG_MAX", "df -Pk"):
            self.assertIn(probe, log)

    def test_missing_package_triggers_one_full_upgrade(self) -> None:
        result, log = self.run_script(MISSING="openssl")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(log.count("pacman -Syu --needed --noconfirm openssl\n"), 1)

    def test_lock_release_allows_installation(self) -> None:
        result, log = self.run_script(locked=True, MISSING="python", RELEASE_LOCK="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("sleep 1", log)
        self.assertIn("pacman -Syu --needed --noconfirm python", log)

    def test_lock_timeout_does_not_install_or_remove_lock(self) -> None:
        result, log = self.run_script(locked=True, MISSING="python")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("did not clear within 120 seconds", result.stderr)
        self.assertEqual(log.count("sleep 1\n"), 1)
        self.assertNotIn("pacman -S", log)

    def test_wrong_host_and_nonroot_stop_before_package_queries(self) -> None:
        for settings in ({"distro": "debian"}, {"ROOT_UID": "1000"}):
            with self.subTest(settings=settings):
                result, log = self.run_script(**settings)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("pacman", log)

    def test_install_and_verification_failures_abort(self) -> None:
        for settings in ({"MISSING": "openssl", "INSTALL_FAIL": "1"},
                         {"MISSING": "openssl", "STILL_MISSING": "1"},
                         {"BAD_SSL": "1"}, {"BAD_COMMAND": "ld.lld"},
                         {"BAD_COMMAND": "cc"}, {"BAD_COMMAND": "c++"}, {"BAD_COMMAND": "make"}, {"BAD_COMMAND": "pacman"}):
            with self.subTest(settings=settings):
                result, log = self.run_script(**settings)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("df -Pk", log)
