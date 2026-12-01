# Bounded observation retry and age regressions against a durable synthetic task journal.
# Uses a simulated clock and fake Remote; no task delivery, replay or cancellation is allowed.
import time
import unittest
from unittest.mock import patch

from rbox import runner
from rbox.tasks import client
import test_task_observation

KEY = test_task_observation.KEY


class ObservationRetryTests(unittest.TestCase):
    setUp = test_task_observation.TaskObservationTests.setUp
    journal = test_task_observation.TaskObservationTests.journal
    verified = test_task_observation.TaskObservationTests.verified
    response = test_task_observation.TaskObservationTests.response

    def test_full_inspection_timeout_leaves_room_for_retry_in_short_window(self) -> None:
        clock = [0.0]
        budgets: list[float] = []

        def inspect(*args: object, timeout: float, **kwargs: object) -> runner.Result:
            budgets.append(timeout)
            if len(budgets) == 1:
                clock[0] += timeout
                raise runner.CommandTimeout("ssh", timeout, runner.Result(-9))
            return self.response("SUCCEEDED", 0)

        self.remote.execute.side_effect = inspect
        with patch.object(client.time, "monotonic", side_effect=lambda: clock[0]), patch.object(
                client, "Event") as event:
            event.return_value.wait.side_effect = lambda seconds: clock.__setitem__(0, clock[0] + seconds)
            receipt, code = client.observe(KEY, True, 10)
        self.assertEqual((receipt["state"], code), ("SUCCEEDED", 0))
        self.assertEqual(len(budgets), 2)
        self.assertLess(sum(budgets[:1]), 10)
        self.assertLess(clock[0], 10)
        self.remote.transfer.assert_not_called()

    def test_simular_bad_poll_retries_without_replay(self) -> None:
        self.remote.execute.side_effect = [
            RuntimeError("simular: stream truncated"),
            RuntimeError("simular: transport unavailable"),
            RuntimeError("Simular MCP request failed"),
            self.response("SUCCEEDED", 0)]
        with patch.object(client, "Event"):
            receipt, code = client.observe(KEY, True, 10)
        self.assertEqual((receipt["state"], code), ("SUCCEEDED", 0))
        self.assertEqual(self.remote.execute.call_count, 4)
        self.remote.transfer.assert_not_called()

    def test_unreachable_reports_age_of_last_success_without_refreshing_it(self) -> None:
        self.remote.execute.side_effect = runner.CommandTimeout("ssh", 1, runner.Result(-9))
        with patch.object(time, "time", return_value=150):
            receipt, code = client.observe(KEY, False, 10)
        self.assertEqual(code, 75)
        self.assertEqual(receipt["observed_at"], 100)
        self.assertEqual(receipt["observation_age_s"], 50)
        self.assertEqual(self.journal().get(KEY).observed_at, 100)
        self.remote.transfer.assert_not_called()

    def test_repeated_failures_back_off_and_stop_at_original_deadline(self) -> None:
        clock = [0.0]
        self.remote.execute.side_effect = RuntimeError("Connection refused")
        with patch.object(client.time, "monotonic", side_effect=lambda: clock[0]), patch.object(
                client, "Event") as event, patch.object(time, "time", side_effect=lambda: 150 + clock[0]):
            event.return_value.wait.side_effect = lambda seconds: clock.__setitem__(0, clock[0] + seconds)
            receipt, code = client.observe(KEY, True, 20)
        waits = [call.args[0] for call in event.return_value.wait.call_args_list]
        self.assertEqual(waits, [1, 2, 4, 5, 5, 3])
        self.assertEqual(clock[0], 20)
        self.assertEqual(code, 124)
        self.assertEqual(receipt["state"], "RUNNING")
        self.assertEqual(receipt["observation_age_s"], 70)
        self.assertEqual(self.journal().get(KEY).observed_at, 100)
        self.assertEqual(self.remote.execute.call_count, 6)
        self.remote.transfer.assert_not_called()


if __name__ == "__main__":
    unittest.main()
