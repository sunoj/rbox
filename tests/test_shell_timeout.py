# Verify the stdlib timeout stand-in's CLI and fixture-only installation policy.
# Uses isolated PATHs and Python child processes; production shell dependencies stay unchanged.
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from shell_support import install_timeout, run_script


class ShellTimeoutTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.bin = Path(temporary.name)
        self.original_path = os.environ["PATH"]
        install_timeout(self.bin, "")

    def run_timeout(self, seconds: str, command: str, *,
                    data: bytes = b"") -> subprocess.CompletedProcess[bytes]:
        path = self.bin / "command.py"
        path.write_text(command)
        return subprocess.run([str(self.bin / "timeout"), seconds, sys.executable, str(path)],
                              input=data, capture_output=True, timeout=5)

    def test_success_preserves_streams_and_stdin(self) -> None:
        result = self.run_timeout("2s", "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read()); "
                                  "sys.stderr.write('diagnostic')", data=b"payload")
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, b"payload", b"diagnostic"))

    def test_command_exit_code_is_preserved(self) -> None:
        result = self.run_timeout("2s", "raise SystemExit(23)")
        self.assertEqual(result.returncode, 23, result.stderr)

    def test_expiry_returns_124(self) -> None:
        result = self.run_timeout("0.1s", "import time; time.sleep(60)")
        self.assertEqual(result.returncode, 124, result.stderr)

    def test_large_fixture_script_preserves_stdin_streams_and_exit(self) -> None:
        script = "#" + "x" * (512 * 1024) + '\nread -r value\nprintf "%s" "$value"\n'
        script += 'printf diagnostic >&2\nexit 23\n'
        result = run_script(script, data=b"payload\n")
        self.assertEqual((result.code, result.stdout, result.stderr), (23, b"payload", b"diagnostic"))

    def test_existing_timeout_is_kept_and_parent_path_is_unchanged(self) -> None:
        (self.bin / "timeout").write_text("#!/bin/sh\nexit 23\n")
        content = (self.bin / "timeout").read_bytes()
        install_timeout(self.bin, str(self.bin))
        self.assertEqual((self.bin / "timeout").read_bytes(), content)
        self.assertEqual(os.environ["PATH"], self.original_path)
