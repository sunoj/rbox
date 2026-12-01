# Task-log transport regressions through a substituted subprocess runner.
# Exercises the CLI and durable journal with a simulated timeout clock.
import base64
import contextlib
import io
import json
import unittest
from unittest.mock import patch

from rbox import cli, runner
from rbox.tasks import client, snapshot
import test_core
import test_task_client

KEY = test_task_client.KEY


class TaskLogRetryTests(unittest.TestCase):
    setUp = test_task_client.TaskClientTests.setUp

    def run_log(self, failures: list[BaseException | runner.Result]) -> tuple[int, bytes, str]:
        snapshot.journal().bind(KEY, json.dumps(self.peers[0].identity), "boot-a")
        snapshot.journal().update(KEY, state="SUCCEEDED", command_exit=0)
        clock = [0.0]
        self.budgets: list[float] = []
        receipt = snapshot.journal().get(KEY).receipt()
        receipt.update(log=base64.b64encode(b"complete log\n").decode(), offset=0, next_offset=13)

        def run(argv: list[str], *, timeout: float, **kwargs: object) -> runner.Result:
            if argv[1:3] == ["ssh", "--help"]:
                return runner.Result(0)
            if argv[1] == "status":
                return runner.Result(0, test_core.FIXTURE.read_bytes())
            self.budgets.append(timeout)
            if failures:
                failure = failures.pop(0)
                clock[0] += timeout
                if isinstance(failure, BaseException):
                    raise failure
                return failure
            return runner.Result(0, json.dumps(receipt).encode())

        output = io.TextIOWrapper(io.BytesIO())
        errors = io.StringIO()
        with patch.object(runner, "run", side_effect=run), \
                patch.object(client.time, "monotonic", side_effect=lambda: clock[0]), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            code = cli.main(["task-log", KEY])
        output.flush()
        return code, output.buffer.getvalue(), errors.getvalue()

    def test_timeout_then_success(self) -> None:
        result = self.run_log([runner.CommandTimeout("tailscale", 20, runner.Result(-9, b"partial"))])
        self.assertEqual(result, (0, b"complete log\n",
                                  "rbox: SUCCEEDED; exit code 0; log complete with 13 bytes\n"))
        self.assertEqual(len(self.budgets), 2)

    def test_all_transport_attempts_fail_with_empty_stdout_and_bounded_budget(self) -> None:
        for message in ("offline", "Connection reset by peer", "Network is unreachable", "timed out",
                        "simular: stream truncated", "simular: transport unavailable",
                        "Simular MCP request failed"):
            with self.subTest(message=message):
                code, output, errors = self.run_log([runner.Result(255, b"partial", message.encode())] * 3)
                self.assertEqual(code, 75)
                self.assertEqual(output, b"")
                self.assertIn("log not fetched:", errors)
                self.assertIn(f"; retry rbox task-log {KEY}", errors)
                self.assertEqual(len(self.budgets), 3)
                self.assertLessEqual(sum(self.budgets), runner.POLL_TIMEOUT)
                self.assertEqual(self.budgets[0], runner.POLL_TIMEOUT / 2)

    def test_all_timeouts_share_one_budget_and_discard_partial_output(self) -> None:
        failure = runner.CommandTimeout("tailscale", 20, runner.Result(-9, b"partial"))
        code, output, errors = self.run_log([failure] * 3)
        self.assertEqual((code, output), (75, b""))
        self.assertEqual(errors, f"log not fetched: timeout; retry rbox task-log {KEY}\n")
        self.assertEqual(len(self.budgets), 3)
        self.assertEqual(sum(self.budgets), runner.POLL_TIMEOUT)
        self.assertEqual(self.budgets, [30.0, 15.0, 15.0])

    def test_permission_failure_is_not_retried(self) -> None:
        code, output, errors = self.run_log([runner.Result(255, b"partial", b"Permission denied")])
        self.assertEqual((code, output), (1, b""))
        self.assertIn("Permission denied", errors)
        self.assertEqual(len(self.budgets), 1)

    def test_missing_transport_executable_is_not_retried(self) -> None:
        code, output, errors = self.run_log([FileNotFoundError("Missing executable")])
        self.assertEqual((code, output), (1, b""))
        self.assertIn("Missing executable", errors)
        self.assertEqual(len(self.budgets), 1)

    def test_slow_healthy_chunks_each_get_the_full_budget(self) -> None:
        snapshot.journal().bind(KEY, json.dumps(self.peers[0].identity), "boot-a")
        snapshot.journal().update(KEY, state="SUCCEEDED", command_exit=0)
        clock = [0.0]
        chunks = [b"a" * 65536] * 4 + [b"tail\n"]

        def run(argv: list[str], *, timeout: float, **kwargs: object) -> runner.Result:
            if argv[1:3] == ["ssh", "--help"]:
                return runner.Result(0)
            if argv[1] == "status":
                return runner.Result(0, test_core.FIXTURE.read_bytes())
            clock[0] += 15.0
            offset = 65536 * (5 - len(chunks))
            data = chunks.pop(0)
            receipt = snapshot.journal().get(KEY).receipt()
            receipt.update(log=base64.b64encode(data).decode(), offset=offset,
                           next_offset=offset + len(data))
            return runner.Result(0, json.dumps(receipt).encode())

        output = io.TextIOWrapper(io.BytesIO())
        with patch.object(runner, "run", side_effect=run), \
                patch.object(client.time, "monotonic", side_effect=lambda: clock[0]), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
            code = cli.main(["task-log", KEY])
        output.flush()
        self.assertEqual((code, output.buffer.getvalue()), (0, b"a" * 65536 * 4 + b"tail\n"))
