# Bootstrap cwd isolation and clean Node replacement without installations or remote access.
# Uses shell shape checks, synthetic tarballs and mocked download/platform commands.
import io
import os
import re
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path

from rbox import ensure


MOCK_COMMANDS = '''
curl() {
    local url=${@: -3:1}
    cp "$FIXTURES/${url##*/}" "${@: -1}"
}
uname() {
    case "$1" in
        -s) echo Linux ;;
        -m) echo x86_64 ;;
    esac
}
sha256sum() { return 0; }
'''


class BootstrapShapeTests(unittest.TestCase):
    def test_each_build_user_body_starts_in_home_with_explicit_environment(self) -> None:
        scripts = [ensure.BOOTSTRAP / "base.sh", *sorted((ensure.BOOTSTRAP / "tools").glob("*.sh"))]
        for path in scripts:
            with self.subTest(script=path.name):
                source = path.read_text()
                bodies = re.findall(r"bash -s -- [^\n]* <<'([A-Z]+)'\n(.*?)\n\1", source, re.S)
                self.assertEqual(source.count('runuser -u "$user"'), len(bodies))
                self.assertEqual(source.count('HOME="$HOME" USER="$user" LOGNAME="$user"'),
                                 len(bodies))
                if path.parent.name == "tools":
                    self.assertGreater(len(bodies), 0)
                for label, body in bodies:
                    with self.subTest(body=label):
                        commands = [line.strip() for line in body.splitlines()
                                    if line.strip() and not line.startswith(("#", "set -"))]
                        self.assertEqual(commands[0], 'cd "$HOME"')

    def test_root_playwright_dependencies_run_in_root_temporary_directory(self) -> None:
        source = (ensure.BOOTSTRAP / "tools/playwright.sh").read_text()
        self.assertIn('temporary=$(mktemp -d)', source)
        self.assertIn('    cd "$temporary"\n    env APT_CONFIG=', source)
        self.assertIn('npm_config_cache="$temporary/npm" npx', source)


class NodeReplacementTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.home = self.root / "home"
        self.destination = self.home / ".rbox/tools/node"
        (self.destination / "bin").mkdir(parents=True)
        self.old_files = {
            "bin/node": b"#!/bin/sh\nprintf 'v20.0.0\\n'\n",
            "lib/node_modules/npm/stale.txt": b"old npm file\n",
        }
        for name, content in self.old_files.items():
            path = self.destination / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        (self.destination / "bin/node").chmod(0o755)
        self.fixtures = self.root / "fixtures"
        self.fixtures.mkdir()
        self.archive = self.fixtures / "node-v22.11.0-linux-x64.tar.gz"
        self.new_files = {
            "bin/node": b"#!/bin/sh\nprintf 'v22.11.0\\n'\n",
            "bin/npm": b"#!/bin/sh\nprintf '10.9.0\\n'\n",
            "lib/node_modules/npm/new.txt": b"new npm file\n",
        }
        with tarfile.open(self.archive, "w:gz") as archive:
            for name, content in self.new_files.items():
                entry = tarfile.TarInfo("node-v22.11.0-linux-x64/" + name)
                entry.size = len(content)
                entry.mode = 0o755 if name.startswith("bin/") else 0o644
                archive.addfile(entry, io.BytesIO(content))
        (self.fixtures / "SHASUMS256.txt").write_text(f"{'0' * 64}  {self.archive.name}\n")

    def run_node_body(self) -> subprocess.CompletedProcess[str]:
        source = (ensure.BOOTSTRAP / "tools/node.sh").read_text()
        body = source.split("<<'NODE'\n", 1)[1].rsplit("\nNODE", 1)[0]
        return subprocess.run(
            ["/bin/bash", "-u", "-s", "--", "22.11.0"], input=MOCK_COMMANDS + body,
            env={"HOME": str(self.home), "PATH": os.defpath, "FIXTURES": str(self.fixtures)},
            cwd=self.root, capture_output=True, text=True, timeout=10,
        )

    def installed_files(self) -> dict[str, bytes]:
        return {path.relative_to(self.destination).as_posix(): path.read_bytes()
                for path in self.destination.rglob("*") if path.is_file()}

    def test_upgrade_replaces_old_tree_with_exact_tarball_contents(self) -> None:
        result = self.run_node_body()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), ["v22.11.0", "10.9.0"])
        self.assertEqual(self.installed_files(), self.new_files)
        self.assertEqual(list(self.destination.parent.iterdir()), [self.destination])

    def test_failed_extraction_preserves_old_install_and_removes_staging(self) -> None:
        self.archive.write_bytes(b"invalid tarball")
        result = self.run_node_body()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.installed_files(), self.old_files)
        self.assertEqual(list(self.destination.parent.iterdir()), [self.destination])
