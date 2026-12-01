# Immediate client lock-wait notices through the runner's buffered transport seam.
# A gated stdlib child proves stderr reaches the caller before the command completes.
import contextlib
import io
import shlex
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

from rbox import runner


class SlotStreams(unittest.TestCase):
    def test_notice_reaches_client_while_transport_is_still_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            gate = Path(temporary) / 'release'
            source = ('from pathlib import Path; from threading import Event; '
                      f'p=Path({str(gate)!r}); '
                      "exec('while not p.exists(): Event().wait(.02)')")
            script = ("printf 'rbox: waiting for lock (timeout 5 s); "
                      "Lock holder: task fixture; repo repo-a\\n' >&2\n"
                      + shlex.join([sys.executable, '-c', source]) + '\n')
            output = io.StringIO()
            with contextlib.redirect_stderr(output), ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(runner.run, ['/bin/bash'], data=script.encode(), timeout=10)
                try:
                    deadline = time.monotonic() + 5
                    while not output.getvalue():
                        if time.monotonic() >= deadline:
                            self.fail('Lock notice did not reach client before release')
                        Event().wait(0.02)
                    self.assertFalse(future.done())
                    self.assertIn('task fixture; repo repo-a', output.getvalue())
                finally:
                    gate.touch()
                result = future.result(timeout=10)
            self.assertEqual(result.code, 0)
            self.assertNotIn(b"waiting for lock", result.stderr)
            self.assertEqual(output.getvalue().count('waiting for lock'), 1)

    def test_timeout_preserves_buffered_errors_after_streaming_the_notice(self) -> None:
        script = "printf 'rbox: waiting for lock (timeout 5 s); holder fixture\\n' >&2\n"
        script += "printf 'error detail\\n' >&2\n"
        script += shlex.join([sys.executable, '-c', 'from threading import Event; Event().wait(10)'])
        output = io.StringIO()
        with contextlib.redirect_stderr(output), self.assertRaises(runner.CommandTimeout) as caught:
            runner.run(['/bin/bash'], data=script.encode(), timeout=0.2)
        self.assertEqual(caught.exception.result.stderr, b'error detail\n')
        self.assertEqual(output.getvalue().count('waiting for lock'), 1)
