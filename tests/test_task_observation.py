# Hermetic observation regressions for transport diagnostics and successful verification times.
# Exercises client queries and a reopened SQLite journal with synthetic transport failures only.
from __future__ import annotations

import errno
import io
import json
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from typing import TYPE_CHECKING, cast
from unittest.mock import Mock, patch

from rbox import cli, runner
from rbox.remote import Remote
from rbox.tasks import client, store
from rbox.tasks.model import Record, Spec

if TYPE_CHECKING:
    from rbox.tasks.model import ObservationError

KEY = "a" * 32
HASH = "b" * 64
CASES = (
    ("timeout", runner.CommandTimeout("box-a", 10, runner.Result(-9))),
    ("connection reset", RuntimeError("Connection reset by peer: example.ts.net")),
    ("connection reset", RuntimeError("Connection closed by example.ts.net port 22")),
    ("connection reset", RuntimeError("kex_exchange_identification: Connection closed")),
    ("timeout", RuntimeError("tailscale: context deadline exceeded: example.ts.net")),
    ("unreachable", RuntimeError("Temporary failure in name resolution: example.ts.net")),
    ("unreachable", RuntimeError("Could not resolve hostname example.ts.net")),
    ("offline", RuntimeError("box-a: offline")),
    ("unreachable", RuntimeError("Network is unreachable: example.ts.net")),
    ("transport error", RuntimeError("Command exited 255: example.ts.net")),
)


class TaskObservationTests(unittest.TestCase):
    def setUp(self) -> None:
        configuration = patch("rbox.config.load", return_value=[])
        configuration.start()
        self.addCleanup(configuration.stop)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "tasks.sqlite"
        spec = Spec(KEY, "box-a", "builder", "demo", "c" * 40, ("true",), (), 1, HASH, 0, 1)
        self.journal().accept(spec, HASH, "LOCAL_PENDING")
        self.journal().bind(KEY, json.dumps(["fixture-node", "fixture-key"]), "boot-a")
        self.remote = Mock(spec=Remote)
        for target, name, options in (
                (client, "journal", {"side_effect": self.journal}),
                (client, "task_directory", {"return_value": self.path.parent}),
                (client, "remote_for", {"return_value": self.remote}),
                (client, "Event", {})):
            mock = patch.object(target, name, **options)
            mock.start()
            self.addCleanup(mock.stop)
        self.verified()

    def journal(self) -> store.Store:
        return store.Store(self.path)

    def verified(self) -> Record:
        with patch.object(time, "time", return_value=100):
            return self.journal().observed(KEY, "RUNNING", None, "Original execution detail")

    def response(self, state: str = "RUNNING", code: int | None = None) -> runner.Result:
        raw = self.journal().get(KEY).receipt()
        raw.update(state=state, command_exit=code)
        return runner.Result(0, json.dumps(raw).encode())

    def failed(self, error: BaseException, wait: bool) -> tuple[dict[str, object], int]:
        self.remote.execute.side_effect = error
        with patch.object(client.time, "monotonic", side_effect=(0, 0, 10, 10)):
            return client.observe(KEY, wait, 10)

    def assert_failure(self, receipt: dict[str, object], classification: str) -> None:
        diagnostic = self.diagnostic(receipt)
        self.assertEqual(diagnostic["classification"], classification)
        self.assertIn("retry observation with the same task ID", diagnostic["message"])
        self.assertNotIn("\n", diagnostic["message"])
        self.assertEqual(receipt["observation"], "unreachable")
        self.assertEqual(receipt["observed_at"], 100)
        self.assertEqual(receipt["state"], "RUNNING")
        self.assertIsNone(receipt["command_exit"])
        self.assertEqual(receipt["detail"], "Original execution detail")
        for field in ("observation_error", "observed_at", "state", "command_exit", "detail"):
            self.assertEqual(self.journal().get(KEY).receipt()[field], receipt[field])
        self.remote.transfer.assert_not_called()

    def diagnostic(self, receipt: dict[str, object]) -> ObservationError:
        value = receipt["observation_error"]
        self.assertIsInstance(value, dict)
        return cast("ObservationError", value)

    def test_immediate_inspection_retains_each_failure_classification(self) -> None:
        for classification, error in CASES:
            with self.subTest(classification=classification):
                self.verified()
                receipt, code = self.failed(error, False)
                self.assertEqual(code, 75)
                self.assert_failure(receipt, classification)

    def test_bounded_wait_exhaustion_retains_each_failure_classification(self) -> None:
        for classification, error in CASES:
            with self.subTest(classification=classification):
                self.verified()
                receipt, code = self.failed(error, True)
                self.assertEqual(code, 124)
                self.assert_failure(receipt, classification)

    def test_success_clears_each_error_and_advances_verification_time(self) -> None:
        for classification, error in CASES:
            with self.subTest(classification=classification):
                receipt, _ = self.failed(error, False)
                self.assertIsNotNone(receipt.get("observation_error"))
                self.remote.execute.side_effect = None
                self.remote.execute.return_value = self.response()
                with patch.object(time, "time", return_value=200):
                    receipt, code = client.observe(KEY, False, 10)
                self.assertEqual(code, 0)
                self.assertEqual(receipt["observation"], "reachable")
                self.assertIsNone(receipt["observation_error"])
                self.assertEqual(receipt["observed_at"], 200)
                self.assertEqual(receipt["detail"], "Original execution detail")
                self.assertIsNone(self.journal().get(KEY).observation_error)
                self.assertEqual(self.journal().get(KEY).observed_at, 200)
                self.remote.transfer.assert_not_called()

    def test_raw_transport_output_never_enters_receipt_or_journal(self) -> None:
        private = "box-a example.ts.net 192.0.2.1 [2001:db8::1] token=fixture-secret"
        endpoint = "https://example.ts.net/path?token=fixture-secret"
        for classification, error in CASES:
            with self.subTest(classification=classification):
                text = "Connection timed out" if isinstance(error, runner.CommandTimeout) else str(error)
                receipt, _ = self.failed(RuntimeError(f"{text}\n{private} {endpoint}\x1b[31m"), False)
                self.assertEqual(self.diagnostic(receipt)["classification"], classification)
                for value in ("example.ts.net", "192.0.2.1", "2001:db8::1", "fixture-secret", "https://"):
                    self.assertNotIn(value, json.dumps(receipt))
                    self.assertNotIn(value.encode(), self.path.read_bytes())

    def test_wait_recovers_after_each_failure_without_replaying_the_command(self) -> None:
        for classification, error in CASES:
            with self.subTest(classification=classification):
                self.journal().update(KEY, state="RUNNING", command_exit=None)
                self.remote.execute.reset_mock()
                self.remote.execute.side_effect = [error, self.response("FAILED", 75)]
                with patch.object(client.time, "monotonic", side_effect=(0, 0, 1, 1)), \
                        patch.object(time, "time", return_value=200):
                    receipt, code = client.observe(KEY, True, 10)
                self.assertEqual(code, 75)
                self.assertEqual(receipt["state"], "FAILED")
                self.assertEqual(receipt["command_exit"], 75)
                self.assertEqual(receipt["observation"], "reachable")
                self.assertIsNone(receipt["observation_error"])
                self.assertEqual(receipt["observed_at"], 200)
                self.assertEqual(self.remote.execute.call_count, 2)
                self.remote.transfer.assert_not_called()

    def test_os_errors_and_timeout_text_receive_specific_diagnostics(self) -> None:
        cases = ((TimeoutError(), "timeout"), (RuntimeError("Connection timed out"), "timeout"),
                 (OSError(errno.ETIMEDOUT, "fixture"), "timeout"),
                 (OSError(errno.ECONNRESET, "fixture"), "connection reset"),
                 (OSError(errno.ENETUNREACH, "fixture"), "unreachable"),
                 (OSError(errno.EHOSTUNREACH, "fixture"), "unreachable"),
                 (OSError(errno.ECONNREFUSED, "fixture"), "unreachable"),
                 (RuntimeError("No route to host"), "unreachable"),
                 (OSError(errno.EPIPE, "fixture"), "connection reset"))
        for error, classification in cases:
            with self.subTest(error=error):
                receipt, code = self.failed(error, False)
                self.assertEqual(code, 75)
                self.assert_failure(receipt, classification)

    def test_no_successful_remote_verification_leaves_timestamp_null(self) -> None:
        spec = self.journal().get(KEY).spec
        self.path.unlink()
        self.journal().accept(spec, HASH, "LOCAL_PENDING")
        self.journal().bind(KEY, json.dumps(["fixture-node", "fixture-key"]), "boot-a")
        receipt, code = self.failed(RuntimeError("box-a: offline"), False)
        self.assertEqual(code, 75)
        self.assertIsNone(receipt["observed_at"])
        self.assertEqual(receipt["state"], "LOCAL_PENDING")
        self.assertEqual(receipt["detail"], "")

    def test_last_success_within_wait_is_preserved_after_failed_retries(self) -> None:
        self.remote.execute.side_effect = [self.response(), RuntimeError("Connection reset by peer"),
                                           RuntimeError("box-a: offline")]
        with patch.object(client.time, "monotonic", side_effect=(0, 0, 1, 1, 2, 2, 10, 10)), \
                patch.object(time, "time", return_value=200):
            receipt, code = client.observe(KEY, True, 10)
        self.assertEqual(code, 124)
        self.assertEqual(receipt["observed_at"], 200)
        self.assertEqual(self.diagnostic(receipt)["classification"], "offline")
        self.assertEqual(self.remote.execute.call_count, 3)

    def test_transport_failure_preserves_every_last_known_execution_state(self) -> None:
        for state in ("LOCAL_PENDING", "QUEUED", "PREPARING", "STARTING", "RUNNING", "UNKNOWN"):
            with self.subTest(state=state):
                self.journal().update(KEY, state=state, command_exit=17)
                receipt, code = self.failed(RuntimeError("Connection reset by peer"), False)
                self.assertEqual(code, 75)
                self.assertEqual(receipt["state"], state)
                self.assertEqual(receipt["command_exit"], 17)
                self.assertEqual(receipt["detail"], "Original execution detail")
                self.assertEqual(self.journal().get(KEY).attempts, 0)
                self.remote.transfer.assert_not_called()

    def test_local_completion_does_not_refresh_verification_time(self) -> None:
        self.failed(RuntimeError("box-a: offline"), False)
        with patch.object(time, "time", return_value=200):
            self.journal().observed(KEY, "FAILED", 7, "Original execution detail")
        with patch.object(time, "time", return_value=300):
            receipt, code = client.observe(KEY, True, 10)
        self.assertEqual(code, 7)
        self.assertEqual(receipt["observed_at"], 200)
        self.assertIsNone(receipt["observation_error"])

    def test_completion_during_failed_query_supersedes_transport_error(self) -> None:
        def disconnected(*args: object, **kwargs: object) -> runner.Result:
            self.journal().observed(KEY, "FAILED", 7, "Original execution detail")
            raise RuntimeError("Connection reset by peer")

        self.remote.execute.side_effect = disconnected
        receipt, code = client.observe(KEY, False, 10)
        self.assertEqual((code, receipt["observation"]), (0, "local"))
        self.assertEqual(receipt["state"], "FAILED")
        self.assertEqual(receipt["command_exit"], 7)
        self.assertIsNone(receipt["observation_error"])

    def test_permanent_error_does_not_replace_observation_metadata(self) -> None:
        self.failed(RuntimeError("box-a: offline"), False)
        before = self.journal().get(KEY).receipt()
        self.remote.execute.side_effect = RuntimeError("Permission denied by policy")
        with self.assertRaisesRegex(RuntimeError, "Permission denied"):
            client.observe(KEY, False, 10)
        self.assertEqual(self.journal().get(KEY).receipt(), before)

    def test_cli_sanitizes_transport_failures_for_inspection_and_wait(self) -> None:
        for classification, error in CASES:
            for wait in (False, True):
                with self.subTest(error=error, wait=wait):
                    self.verified()
                    self.remote.execute.side_effect = None
                    text = "Connection timed out" if isinstance(error, runner.CommandTimeout) else str(error)
                    self.remote.execute.return_value = runner.Result(
                        255, b"", f"{text}\nexample.ts.net transport-marker".encode())
                    output, errors = io.StringIO(), io.StringIO()
                    arguments = ["task", KEY, "--timeout", "10"] + (["--wait"] if wait else [])
                    with redirect_stdout(output), redirect_stderr(errors), \
                            patch.object(client.time, "monotonic", side_effect=(0, 0, 10, 10)):
                        code = cli.main(arguments)
                    self.assertEqual(code, 124 if wait else 75)
                    self.assertEqual(errors.getvalue(), "")
                    self.assertNotIn("example.ts.net", output.getvalue())
                    self.assertNotIn("transport-marker", output.getvalue())
                    self.assertNotIn(str(error), output.getvalue())
                    self.assert_failure(json.loads(output.getvalue()), classification)

    def test_permanent_failures_override_transient_words_for_inspection_and_wait(self) -> None:
        for message in ("Permission denied (publickey)", "tailnet policy does not permit"):
            for wait in (False, True):
                with self.subTest(message=message, wait=wait):
                    self.verified()
                    before = self.journal().get(KEY).receipt()
                    self.remote.execute.side_effect = None
                    self.remote.execute.return_value = runner.Result(
                        255, b"", f"{message}: connection closed; context deadline exceeded".encode())
                    output, errors = io.StringIO(), io.StringIO()
                    arguments = ["task", KEY, "--timeout", "10"] + (["--wait"] if wait else [])
                    with redirect_stdout(output), redirect_stderr(errors):
                        code = cli.main(arguments)
                    self.assertEqual(code, 1)
                    self.assertEqual(output.getvalue(), "")
                    self.assertIn(message, errors.getvalue())
                    self.assertEqual(self.journal().get(KEY).receipt(), before)
                    self.remote.transfer.assert_not_called()

    def test_existing_journal_migrates_without_fabricating_a_verification(self) -> None:
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute("ALTER TABLE tasks DROP COLUMN observation_error")
            connection.execute("ALTER TABLE tasks DROP COLUMN observed_at")
        migrated = self.journal().get(KEY).receipt()
        self.assertIsNone(migrated["observation_error"])
        self.assertIsNone(migrated["observed_at"])
        self.assertEqual(migrated["state"], "RUNNING")
        self.assertEqual(migrated["detail"], "Original execution detail")
        receipt, code = self.failed(RuntimeError("box-a: offline"), False)
        self.assertEqual(code, 75)
        self.assertEqual(self.diagnostic(receipt)["classification"], "offline")


if __name__ == "__main__":
    unittest.main()
