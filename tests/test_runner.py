# Timeout and pipeline failure regression tests at the subprocess boundary.
# Uses mocked Popen objects only; no local E2E commands are launched.
import subprocess
import signal
import unittest
from unittest.mock import MagicMock, patch

from rbox import runner


class RunnerTests(unittest.TestCase):
    def test_timeout_terminates_process_group_and_reaps(self) -> None:
        process = MagicMock()
        process.pid = 123
        process.returncode = -9
        process.communicate.side_effect = [subprocess.TimeoutExpired("ssh", 1),
                                          (b"partial output", b"error tail")]
        with patch.object(subprocess, "Popen") as popen, patch.object(runner.os, "killpg") as kill:
            popen.return_value.__enter__.return_value = process
            with self.assertRaisesRegex(runner.CommandTimeout, "timed out") as error:
                runner.run(["ssh"], timeout=1)
        self.assertEqual(error.exception.result, runner.Result(-9, b"partial output", b"error tail"))
        kill.assert_called_once_with(123, signal.SIGTERM)
        self.assertEqual(process.communicate.call_count, 2)

    def test_timeout_escalates_term_survivor_to_kill_after_grace(self) -> None:
        process = MagicMock()
        process.pid = 123
        process.returncode = -9
        process.communicate.side_effect = [subprocess.TimeoutExpired("bash", 1),
                                          subprocess.TimeoutExpired("bash", 1), (b"", b"")]
        with patch.object(subprocess, "Popen") as popen, patch.object(runner.os, "killpg") as kill:
            popen.return_value.__enter__.return_value = process
            with self.assertRaises(runner.CommandTimeout):
                runner.run(["bash"], timeout=1)
        self.assertEqual([call.args for call in kill.call_args_list],
                         [(123, signal.SIGTERM), (123, signal.SIGKILL)])
        self.assertEqual(process.communicate.call_args_list[1].kwargs, {"timeout": 1})

    def test_pipeline_reports_producer_failure_even_if_consumer_succeeds(self) -> None:
        producer, consumer = MagicMock(), MagicMock()
        producer.returncode, consumer.returncode = 2, 0
        with patch.object(subprocess, "Popen", side_effect=[producer, consumer]):
            result = runner.pipeline([["git"], ["tar"]])
        self.assertEqual(result.code, 2)
        producer.stdout.close.assert_called()

    def test_pipeline_timeout_kills_all_stages(self) -> None:
        producer, consumer = MagicMock(), MagicMock()
        consumer.wait.side_effect = [subprocess.TimeoutExpired("tar", 1), 0, 0]
        with patch.object(subprocess, "Popen", side_effect=[producer, consumer]), \
                patch.object(runner.os, "killpg") as kill:
            with self.assertRaisesRegex(runner.CommandTimeout, "timed out"):
                runner.pipeline([["git"], ["tar"]], timeout=1)
        self.assertEqual([call.args for call in kill.call_args_list],
                         [(producer.pid, signal.SIGTERM), (consumer.pid, signal.SIGTERM),
                          (producer.pid, signal.SIGKILL), (consumer.pid, signal.SIGKILL)])
