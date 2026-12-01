# Real local pipeline timeout coverage for partial output and bounded group cleanup.
# Exercises runner with stdlib subprocess fixtures; no network or remote machines.
import contextlib
import io
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from rbox import runner


class PipelineTests(unittest.TestCase):
    def test_timeout_captures_partial_streams_and_preserves_output_file_contract(self) -> None:
        script = 'import os, signal; os.write(1,b"partial"); os.write(2,b"diagnostic"); signal.pause()'
        with tempfile.TemporaryDirectory() as directory:
            for file_output in (False, True):
                output = Path(directory) / 'output' if file_output else None
                with self.assertRaises(
                        runner.CommandTimeout) as caught:
                    runner.pipeline([[sys.executable, '-c', script]], timeout=0.5, output=output)
                self.assertEqual(caught.exception.result.stdout, b'' if output else b'partial')
                self.assertEqual(caught.exception.result.stderr, b'diagnostic')
                self.assertEqual(caught.exception.result.code, -signal.SIGTERM)
                if output:
                    self.assertEqual(output.read_bytes(), b'partial')

    def test_timeout_keeps_lock_notices_out_of_buffered_stderr(self) -> None:
        script = ('import os, signal; '
                  r'os.write(2,b"rbox: waiting for lock fixture\nerror tail\n"); signal.pause()')
        with contextlib.redirect_stderr(io.StringIO()) as notices:
            with self.assertRaises(runner.CommandTimeout) as caught:
                runner.pipeline([[sys.executable, '-c', script]], timeout=0.5,
                                data=b'waiting for lock')
        self.assertEqual(caught.exception.result.stderr, b'error tail\n')
        self.assertIn('rbox: waiting for lock fixture', notices.getvalue())

    def test_stop_shares_one_grace_period_for_term_ignoring_stages(self) -> None:
        children: list[subprocess.Popen[bytes]] = []
        script = ('import os, signal; signal.signal(signal.SIGTERM, signal.SIG_IGN); '
                  r'os.write(1,b"ready\n"); signal.pause()')
        try:
            for _ in range(3):
                child = subprocess.Popen([sys.executable, '-c', script], stdout=subprocess.PIPE,
                                         start_new_session=True)
                children.append(child)
                self.assertEqual(child.stdout.readline(), b'ready\n')
            start = time.monotonic()
            runner.stop(children)
            elapsed = time.monotonic() - start
            self.assertGreaterEqual(elapsed, 0.8)
            self.assertLess(elapsed, 1.5)
            for child in children:
                self.assertEqual(child.returncode, -signal.SIGKILL)
                with self.assertRaises(ProcessLookupError):
                    os.kill(child.pid, 0)
        finally:
            for child in children:
                if child.poll() is None:
                    child.kill()
                child.wait()
                child.stdout.close()
