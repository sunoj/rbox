# Real held-open pipe regressions for full and delta task staging locks.
# Uses isolated inlined receiver subprocesses; no network or worker is started.
import fcntl
import hashlib
import json
import shlex
import subprocess
import sys
import time
import unittest

import test_task_delivery
from rbox.tasks import client, receive

CHUNK = 4 * 1024 * 1024


class IdleReceiverTests(unittest.TestCase):
    setUp = test_task_delivery.DeliveryTests.setUp
    execute = test_task_delivery.DeliveryTests.execute

    def command(self, mode: str, operation: str, size: int, *args: str) -> list[str]:
        metadata = ['d' * 64] if mode else []
        command = shlex.split(client.endpoint(mode + operation, self.record, str(size),
                                              *metadata, *args))
        command[0] = sys.executable
        command.insert(1, '-I')
        command[3] = command[3].replace('CHUNK_IDLE_TIMEOUT = 60.0', 'CHUNK_IDLE_TIMEOUT = 0.4')
        return command

    def request(self, mode: str, operation: str, size: int, *args: str,
                data: bytes = b'') -> dict[str, object]:
        result = subprocess.run(self.command(mode, operation, size, *args),
                                input=data, capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        return json.loads(result.stdout)

    def await_staging_lock(self, mode: str) -> None:
        root = self.root / '.rbox'
        name = (f'sync.task-delta-{self.record.spec.id}-{"d" * 64}' if mode else
                f'sync.task-{self.record.spec.id}-{self.record.digest}')
        with (root / name / 'lock').open('a') as lock:
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(lock, fcntl.LOCK_UN)
                except BlockingIOError:
                    return
                time.sleep(0.01)
        self.fail('chunk receiver never acquired its staging lock')

    def test_stalled_second_chunk_releases_lock_and_preserves_first_full_and_delta(self) -> None:
        for mode in ('', 'delta-'):
            with self.subTest(mode=mode):
                first = b'a' * CHUNK
                self.assertEqual(self.request(mode, 'chunk', CHUNK + 8, '0', str(CHUNK),
                                              data=first), {'offset': CHUNK})
                process = subprocess.Popen(self.command(mode, 'chunk', CHUNK + 8, str(CHUNK), '8'),
                                           stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                           stderr=subprocess.PIPE)
                try:
                    process.stdin.write(b'ab')
                    process.stdin.flush()
                    self.await_staging_lock(mode)
                    # A second process must recover while the first writer remains open.
                    self.assertEqual(self.request(mode, 'offset', CHUNK + 8), {'offset': CHUNK})
                    self.assertNotEqual(process.wait(timeout=2), 0)
                    self.assertIn(b'idle timeout', process.stderr.read())
                    self.assertEqual(self.request(mode, 'chunk', CHUNK + 8, str(CHUNK), '8',
                                                  data=b'abcdefgh'), {'offset': CHUNK + 8})
                    root = self.root / '.rbox'
                    staging = (root / f'sync.task-delta-{self.record.spec.id}-{"d" * 64}/delta'
                               if mode else root /
                               f'sync.task-{self.record.spec.id}-{self.record.digest}/payload.tar.gz')
                    expected = hashlib.sha256(first + b'abcdefgh').hexdigest()
                    receive.receive(staging, CHUNK + 8, expected)
                finally:
                    if process.poll() is None:
                        process.kill()
                    process.wait()
                    for stream in (process.stdin, process.stdout, process.stderr):
                        stream.close()

    def test_slow_trickle_survives_multiple_idle_intervals_full_and_delta(self) -> None:
        for mode in ('', 'delta-'):
            with self.subTest(mode=mode):
                process = subprocess.Popen(self.command(mode, 'chunk', 8, '0', '8'),
                                           stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                           stderr=subprocess.PIPE)
                try:
                    for _ in range(8):
                        process.stdin.write(b'x')
                        process.stdin.flush()
                        time.sleep(0.1)
                    process.stdin.close()
                    process.stdin = None
                    output, error = process.communicate(timeout=3)
                    self.assertEqual(process.returncode, 0, error.decode())
                    self.assertEqual(json.loads(output), {'offset': 8})
                finally:
                    if process.poll() is None:
                        process.kill()
                    process.wait()

    def test_eof_and_extra_bytes_never_append_full_and_delta(self) -> None:
        for mode in ('', 'delta-'):
            for data in (b'abc', b'abcdefghi'):
                with self.subTest(mode=mode, length=len(data)):
                    result = subprocess.run(self.command(mode, 'chunk', 8, '0', '8'),
                                            input=data, capture_output=True, timeout=3)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(self.request(mode, 'offset', 8), {'offset': 0})
