# Real-process SIGTERM regressions for inbox and result service entry points.
# Private homes, trace-gated wait windows and random signal bursts use stdlib only.
import os
import random
import signal
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from threading import Event
from unittest.mock import patch

from process_support import stop_home, waitfor
from rbox.launcher import stop

HARNESS = Path(__file__).with_name("signal_support.py")


class SignalTests(unittest.TestCase):
    def exercise(self, operation: str, iteration: int) -> None:
        home = Path(tempfile.mkdtemp(prefix="rbox-signal-test-"))
        process = subprocess.Popen([sys.executable, str(HARNESS), operation],
                                   env={**os.environ, "HOME": str(home)},
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            self.assertTrue(waitfor(lambda: (home / "waiting").exists() or process.poll() is not None,
                                    30, 0.05), "service did not reach its wait window")
            self.assertIsNone(process.poll(), "service exited before waiting")
            timing = random.Random(f"{operation}-{iteration}")
            for _ in range(8):
                Event().wait(timing.uniform(0.001, 0.04))
                process.send_signal(signal.SIGTERM)
            (home / "release").touch()
            try:
                _, error = process.communicate(timeout=15)
            except subprocess.TimeoutExpired:
                self.fail(f"{operation} did not stop on SIGTERM within 15 seconds")
            self.assertEqual(process.returncode, 0, error.decode())
            self.assertTrue((home / "returned").exists(), "normal stop path did not return")
            if operation in ("launcher", "supervise"):
                self.assertTrue((home / "child-stopped").exists(), "supervisor did not stop its child")
        finally:
            # Escalation is fixture recovery only: the timeout above has already failed the test.
            (home / "release").touch()
            stop_home(home, (process,))
            process.communicate(timeout=30)
            shutil.rmtree(home)

    def exercise_many(self, operation: str) -> None:
        for iteration in range(20):
            self.exercise(operation, iteration)

    def test_coordinator_wait_stops_normally_under_repeated_sigterm(self) -> None:
        self.exercise_many("coordinate")

    def test_launcher_wait_stops_normally_and_terminates_child(self) -> None:
        self.exercise_many("launcher")

    def test_sender_wait_stops_normally_under_repeated_sigterm(self) -> None:
        self.exercise_many("send")

    def test_result_supervisor_wait_stops_normally_and_terminates_child(self) -> None:
        self.exercise_many("supervise")


class PauseTests(unittest.TestCase):
    def test_pause_preserves_deadline_and_caps_every_sleep_slice(self) -> None:
        clock = [0.0]
        slices: list[float] = []

        def sleep(seconds: float) -> None:
            slices.append(seconds)
            clock[0] += seconds

        with patch.object(stop, "_stopped", False), \
                patch.object(stop.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(stop.time, "sleep", side_effect=sleep):
            self.assertFalse(stop.pause(2))
        self.assertTrue(slices)
        self.assertTrue(all(0 < seconds <= 0.2 for seconds in slices))
        self.assertAlmostEqual(sum(slices), 2)

    def test_signal_during_pause_returns_early_and_future_pauses_do_not_sleep(self) -> None:
        with patch.object(stop, "_stopped", False), \
                patch.object(stop.time, "sleep", side_effect=lambda _: stop.request_stop(15, None)) as sleep:
            self.assertTrue(stop.pause(30))
            self.assertTrue(stop.stopped())
            self.assertTrue(stop.pause(30))
        sleep.assert_called_once()
