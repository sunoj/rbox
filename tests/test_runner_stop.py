# Process-group shutdown of real children that exited before stop, as an HTTPS tunnel's child does.
# Launches one short local Python child; macOS reports EPERM for such a group until it is reaped.
import os
import signal
import subprocess
import sys
import unittest
from unittest.mock import MagicMock, patch

from rbox import runner


class RunnerStopTests(unittest.TestCase):
    def test_stop_accepts_a_group_that_exited_but_is_not_reaped(self) -> None:
        child = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
        # Wait for the exit without reaping, the state a quick `tailscale nc` child is in at close.
        os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)
        runner.stop([child])
        self.assertEqual(child.returncode, 0)

    def test_permission_refused_for_a_live_group_is_still_raised(self) -> None:
        process = MagicMock()
        process.wait.side_effect = subprocess.TimeoutExpired("child", runner.EXIT_GRACE)
        with patch.object(runner.os, "killpg", side_effect=PermissionError("refused")):
            with self.assertRaises(PermissionError):
                runner.signal_group(process, signal.SIGTERM)


if __name__ == "__main__":
    unittest.main()
