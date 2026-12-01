# Real bridge/wrapper E2E against a relay that loses queued output on process exit.
# A test control socket imposes deterministic backpressure without inspecting output bytes.
import os
import shlex
import socket
import subprocess
import sys
import threading
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import BinaryIO

from rbox import runner
import test_simular_bridge as fixtures


class ExitRelayTests(unittest.TestCase):
    def setUp(self) -> None:
        fixtures.BridgeTests.setUp(self)
        socket_home = tempfile.TemporaryDirectory(dir='/tmp')
        self.addCleanup(socket_home.cleanup)
        self.socket_path = Path(socket_home.name) / 'control.sock'
        self.fake = Path(__file__).with_name('simular_exit_relay.py')
        self.node.write_text('#!/bin/bash\nexec ' + shlex.quote(sys.executable) +
                            ' "$1" ' + shlex.quote(str(self.socket_path)) + ' "${@:2}"\n')

    def command(self, code: int) -> str:
        script = ('import os; p=bytes(range(256))*(20*1024+1); '
                  f'os.write(1,p); os.write(2,p); exit({code})')
        return shlex.join([sys.executable, '-c', script])

    @staticmethod
    def slow_read(source: BinaryIO) -> bytes:
        chunks: list[bytes] = []
        throttle = threading.Event()
        while data := os.read(source.fileno(), 4096):
            chunks.append(data)
            throttle.wait(0.0005)  # Sink throttling only; never used to establish completeness.
        return b''.join(chunks)

    def exercise(self, *, wrapped: bool, force_exit: bool = False) -> runner.Result:
        line = self.command(37 if wrapped else 0)
        argv = (fixtures.BridgeTests.argv(self, line) if wrapped else
                [str(self.node), str(self.fake), 'rsh', '--box', 'cb-000000000000', '--', line])
        with socket.socket(socket.AF_UNIX) as server:
            server.bind(str(self.socket_path))
            server.listen(1)
            server.settimeout(10)
            with subprocess.Popen(argv, env=self.env, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  start_new_session=True) as child:
                try:
                    with server.accept()[0] as control:
                        control.settimeout(10)
                        self.release(control, wrapped, force_exit)
                        assert child.stdout is not None and child.stderr is not None
                        with ThreadPoolExecutor(max_workers=2) as readers:
                            stdout = readers.submit(self.slow_read, child.stdout)
                            stderr = readers.submit(self.slow_read, child.stderr)
                            try:
                                code = child.wait(timeout=15)
                            finally:
                                if child.poll() is None:
                                    runner.stop([child])
                            return runner.Result(code, stdout.result(timeout=2), stderr.result(timeout=2))
                finally:
                    if child.poll() is None:
                        runner.stop([child])

    def release(self, control: socket.socket, wrapped: bool, force_exit: bool) -> None:
        # Unwrapped: hold the sink until actual exit. Wrapped: release after both raw byte
        # queues exceed 4 MiB. No frame, marker, newline or exit trailer is recognized.
        expected = b'queued\n' if wrapped else b'exited\n'
        with control.makefile('rb') as events:
            while (event := events.readline()) != expected:
                self.assertTrue(event, 'relay ended before the expected lifecycle event')
                if wrapped:
                    self.assertNotEqual(event, b'exited\n', 'wrapper exited before ACK')
            if wrapped:
                control.sendall(b'K' if force_exit else b'G')

    def test_unwrapped_binary_loses_tail_but_vendor_returns_zero(self) -> None:
        result = self.exercise(wrapped=False)
        self.assertEqual(result.code, 0)
        self.assertLess(len(result.stdout), len(fixtures.PAYLOAD))
        self.assertLess(len(result.stderr), len(fixtures.PAYLOAD))
        self.assertEqual(result.stdout, fixtures.PAYLOAD[:len(result.stdout)])
        self.assertEqual(result.stderr, fixtures.PAYLOAD[:len(result.stderr)])

    def test_ack_keeps_same_relay_alive_until_both_binary_streams_arrive(self) -> None:
        result = self.exercise(wrapped=True)
        self.assertEqual(result.code, 37)
        self.assertEqual(result.stdout, fixtures.PAYLOAD)
        self.assertEqual(result.stderr, fixtures.PAYLOAD)

    def test_forced_wrapper_exit_with_queued_output_reports_truncation(self) -> None:
        result = self.exercise(wrapped=True, force_exit=True)
        self.assertEqual(result.code, 255)
        self.assertIn(b'simular: stream truncated\n', result.stderr)
        self.assertLess(len(result.stdout), len(fixtures.PAYLOAD))
