# Run bootstrap/base.sh with mocked apt, dpkg and root identity, checking the python3 floor.
# The supported case forwards to the test runner's own interpreter (3.11+); old ones are faked.
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from rbox import ensure


def fake(directory: Path, name: str, body: str) -> None:
    path = directory / name
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)


class BasePythonFloorTests(unittest.TestCase):
    def run_base(self, python: str) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory() as raw:
            bin_dir = Path(raw)
            fake(bin_dir, "id", "echo 0")
            fake(bin_dir, "apt-get", "exit 0")
            fake(bin_dir, "dpkg-query", "printf 'install ok installed'")
            fake(bin_dir, "python3", python)
            env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "HOME": raw}
            return subprocess.run(["bash", str(ensure.BOOTSTRAP / "base.sh"), "builder"],
                                  env=env, capture_output=True, text=True, timeout=30)

    def test_supported_python_passes(self) -> None:
        result = self.run_base(f'exec {shlex.quote(sys.executable)} "$@"')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("python3 >= 3.11", result.stderr)

    def test_python_without_tomllib_fails_ensure_with_its_version(self) -> None:
        old = ('case "$1" in --version) echo "Python 3.10.12" ;; '
               '*) echo "ModuleNotFoundError: No module named \'tomllib\'" >&2; exit 1 ;; esac')
        result = self.run_base(old)
        self.assertEqual(result.returncode, 1)
        self.assertIn("rbox needs python3 >= 3.11 on the box", result.stderr)
        self.assertIn("is Python 3.10.12", result.stderr)

    def test_python_that_prints_nothing_fails_closed(self) -> None:
        result = self.run_base("exit 2")
        self.assertEqual(result.returncode, 1)
        self.assertIn("rbox needs python3 >= 3.11 on the box", result.stderr)


if __name__ == "__main__":
    unittest.main()
