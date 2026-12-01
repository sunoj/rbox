# Bounded command-group drain: TERM-responsive groups end early, TERM survivors are killed.
# Runs real local process groups; no remote box or shell harness involved.
import os
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from rbox import commands


def group(source: str) -> subprocess.Popen[bytes]:
    return subprocess.Popen([sys.executable, "-c", source], start_new_session=True)


def alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    return True


class CommandDrainTests(unittest.TestCase):
    def test_term_responsive_group_returns_before_grace(self) -> None:
        child = group("import time; time.sleep(60)")
        time.sleep(0.2)
        started = time.monotonic()
        commands.drain(child)
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertFalse(alive(child.pid))

    def test_term_survivor_is_killed_after_grace(self) -> None:
        source = ("import signal, subprocess, sys, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                  "print('ready', flush=True); time.sleep(60)")
        child = subprocess.Popen([sys.executable, "-c", source], start_new_session=True,
                                 stdout=subprocess.PIPE)
        assert child.stdout is not None
        self.assertEqual(child.stdout.readline().strip(), b"ready")
        started = time.monotonic()
        with patch.object(commands, "GRACE", 0.5):
            commands.drain(child)
        elapsed = time.monotonic() - started
        child.stdout.close()
        self.assertGreaterEqual(elapsed, 0.4)
        self.assertLess(elapsed, 3.0)
        self.assertFalse(alive(child.pid))


if __name__ == "__main__":
    unittest.main()
