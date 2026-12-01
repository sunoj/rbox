# Real runner deadlines through Simular's bridge with a local vendor substitute.
# Checks PID reaping, blocked upload cleanup and healthy commands beyond the old alarm.
import os
import shlex
import signal
import sys
import time
import unittest
from unittest.mock import patch

from rbox import config, runner
from rbox.remote import Remote
from rbox.simular import settings, transport
import test_simular_bridge as fixtures


class TimeoutTests(unittest.TestCase):
    setUp = fixtures.BridgeTests.setUp

    def argv(self, command: str | None, timeout: float) -> list[str]:
        box = config.parse_box(dict(name='box-d', via='simular', machine='cb-000000000000',
                                    user='builder', trust='low', repos=['demo']))
        with patch.object(transport, 'load', return_value=settings.Settings(self.key, self.fake)), \
                patch.object(transport, 'check_cli', return_value=str(self.node)):
            remote = Remote(box)
            args = remote.transport(remote.peer, time.monotonic() + timeout)
        return args + ([command] if command is not None else [])

    def test_healthy_command_outlives_removed_bridge_alarm(self) -> None:
        line = shlex.join([sys.executable, '-c', 'import time; time.sleep(0.4); print("done")'])
        result = runner.run(self.argv(line, 2), timeout=2, env=self.env)
        self.assertEqual((result.code, result.stdout, result.stderr), (0, b'done\n', b''))

    def test_missing_or_corrupt_stream_is_one_sanitized_transport_error(self) -> None:
        for source in ('pass', 'import os; os.write(1, b"private-body\\n")'):
            with self.subTest(source=source):
                self.fake.write_text(source)
                result = runner.run(self.argv('true', 2), timeout=2, env=self.env)
                self.assertEqual((result.code, result.stdout, result.stderr),
                                 (255, b'', b'simular: stream truncated\n'))

    def exercise_timeout(self, interactive: bool, command: str | None) -> None:
        marker = self.root / 'vendor.pid'
        self.fake.write_text(
            'import os, signal\n'
            'signal.signal(signal.SIGTERM, signal.SIG_IGN)\n'
            f'open({str(marker)!r}, "w").write(str(os.getpid()))\n'
            'while True: signal.pause()\n')
        args = self.argv(command, 3)
        start = time.monotonic()
        try:
            with self.assertRaises(runner.CommandTimeout) as caught:
                runner.run(args, timeout=3, interactive=interactive, env=self.env,
                           data=None if interactive else b'x' * (4 * 1024 * 1024))
            self.assertNotIn(b'stream truncated', caught.exception.result.stderr)
            self.assertLess(time.monotonic() - start, 4)
            self.assertTrue(marker.exists())
            with self.assertRaises(ProcessLookupError):
                os.kill(int(marker.read_text()), 0)
        finally:
            if marker.exists():
                try:
                    os.kill(int(marker.read_text()), signal.SIGKILL)
                except ProcessLookupError:
                    pass

    def test_pipeline_timeout_reaps_vendor_and_producer(self) -> None:
        vendor_pid, producer_pid = self.root / 'vendor.pid', self.root / 'producer.pid'
        terminated = self.root / 'producer.terminated'
        self.fake.write_text(
            'import os, signal\n'
            'signal.signal(signal.SIGTERM, signal.SIG_IGN)\n'
            f'open({str(vendor_pid)!r}, "w").write(str(os.getpid()))\n'
            'while True: signal.pause()\n')
        producer = ('import os, signal; '
                    f'open({str(producer_pid)!r}, "w").write(str(os.getpid())); '
                    'signal.signal(signal.SIGTERM, lambda *_: '
                    f'(open({str(terminated)!r}, "w").write("term"), exit(0))); '
                    'os.write(2, b"producer diagnostic"); signal.pause()')
        start = time.monotonic()
        try:
            with self.assertRaises(RuntimeError) as caught:
                runner.pipeline([[sys.executable, '-c', producer], self.argv('sleep 30', 2)],
                                timeout=2, env=self.env)
            for marker in (vendor_pid, producer_pid):
                self.assertTrue(marker.exists())
                with self.subTest(pid=marker.name), self.assertRaises(ProcessLookupError):
                    os.kill(int(marker.read_text()), 0)
            self.assertTrue(terminated.exists(), 'producer never received graceful termination')
            self.assertIsInstance(caught.exception, runner.CommandTimeout)
            self.assertEqual(caught.exception.result.stdout, b'')
            self.assertEqual(caught.exception.result.stderr, b'producer diagnostic')
            self.assertLess(time.monotonic() - start, 3.5)
        finally:
            for marker in (vendor_pid, producer_pid):
                if marker.exists():
                    try:
                        os.kill(int(marker.read_text()), signal.SIGKILL)
                    except ProcessLookupError:
                        pass

    def test_noninteractive_timeout_reaps_vendor_with_blocked_upload(self) -> None:
        self.exercise_timeout(False, 'sleep 30')

    def test_interactive_command_timeout_reaps_term_ignoring_vendor(self) -> None:
        self.exercise_timeout(True, 'sleep 30')

    def test_interactive_shell_timeout_reaps_term_ignoring_vendor(self) -> None:
        self.exercise_timeout(True, None)
