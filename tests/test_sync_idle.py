# Regression flows for legacy sync idle, backpressure, EOF and signal cleanup.
# Runs generated checkout and real waiter scripts locally with standard-library fixtures.
import io
import os
import signal
import tarfile
import time

from rbox import scheduling
from sync_idle_support import SyncFixture


def archive() -> bytes:
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode='w:gz') as stream:
        data = b'fixture' * 100
        item = tarfile.TarInfo('file')
        item.size = len(data)
        stream.addfile(item, io.BytesIO(data))
    return output.getvalue()


class SyncIdleTests(SyncFixture):
    def test_open_stalled_writer_releases_real_waiter_and_holder(self) -> None:
        receiver = self.checkout()
        assert receiver.stdin is not None
        receiver.stdin.write(archive()[:20])
        receiver.stdin.flush()
        self.await_path(self.tar_pid)
        ready = self.home / 'waiter-ready'
        waiter = self.start_script('set -eu\nexec 9>"$HOME/.rbox/lock"\n' +
                                   scheduling.acquire(3, 'b' * 32, 'demo') +
                                   f'echo ready > "{ready}"\n')
        self.await_path(self.root / 'queue' / ('b' * 32))
        self.assertIsNone(receiver.poll())
        self.assertFalse(ready.exists())
        self.assertEqual(receiver.wait(timeout=3), 124)
        self.assertFalse(receiver.stdin.closed)
        self.assertEqual(waiter.wait(timeout=3), 0)
        self.assertTrue(ready.exists())
        assert receiver.stderr is not None
        self.assertEqual(receiver.stderr.read().count(b'sync stream idle for 0.6 s; slot released'), 1)
        self.assert_tar_gone()

    def test_steady_trickle_longer_than_idle_succeeds(self) -> None:
        receiver = self.checkout(idle=0.4)
        assert receiver.stdin is not None
        data = archive()
        started = time.monotonic()
        for offset in range(0, len(data), 10):
            receiver.stdin.write(data[offset:offset + 10])
            receiver.stdin.flush()
            time.sleep(0.1)
        receiver.stdin.close()
        self.assertGreater(time.monotonic() - started, 0.4)
        self.assertEqual(receiver.wait(timeout=3), 0)
        self.assert_tar_gone()

    def test_clean_eof_and_invalid_archives_reap_tar(self) -> None:
        for data, success in ((archive(), True), (archive()[:30], False), (b'corrupt', False)):
            with self.subTest(success=success, size=len(data)):
                self.tar_pid.unlink(missing_ok=True)
                receiver = self.checkout()
                _, errors = receiver.communicate(data, timeout=3)
                self.assertEqual(receiver.returncode == 0, success, errors)
                self.assertNotIn(b'stream idle', errors)
                self.assert_tar_gone()

    def test_blocked_tar_pipe_cannot_hide_idle(self) -> None:
        self.tool('tar', f'echo $$ > "{self.tar_pid}"\nexec python3 -c "import time; time.sleep(30)"')
        receiver = self.checkout()
        assert receiver.stdin is not None
        os.set_blocking(receiver.stdin.fileno(), False)
        self.await_path(self.tar_pid)
        deadline = time.monotonic() + 0.3
        while time.monotonic() < deadline:
            try:
                os.write(receiver.stdin.fileno(), b'x' * 65536)
            except BlockingIOError:
                time.sleep(0.01)
        self.assertEqual(receiver.wait(timeout=3), 124)
        self.assert_tar_gone()

    def test_shell_cancellation_reaps_tar_and_releases_holder(self) -> None:
        receiver = self.checkout()
        self.await_path(self.tar_pid)
        receiver.send_signal(signal.SIGTERM)
        self.assertEqual(receiver.wait(timeout=3), 143)
        self.assert_tar_gone()

    def test_overall_deadline_survives_continuous_progress(self) -> None:
        receiver = self.checkout(idle=2, overall=0.5)
        assert receiver.stdin is not None
        self.await_path(self.tar_pid)
        for byte in archive()[:6]:
            try:
                receiver.stdin.write(bytes([byte]))
                receiver.stdin.flush()
            except BrokenPipeError:
                break
            time.sleep(0.1)
        self.assertEqual(receiver.wait(timeout=3), 125)
        self.assert_tar_gone()
