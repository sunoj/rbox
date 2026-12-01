# Hermetic task-client tests for lost acknowledgements, source identity and transport outcomes.
# Mocks the authenticated transport while exercising the persistent local SQLite journal.
import json
import argparse
import runpy
import shlex
import unittest
from unittest.mock import Mock, patch

from rbox import runner
from rbox.remote import Remote
from rbox.state import State
from rbox.tasks import client, snapshot
from rbox import tasks
from rbox.tasks.files import digest, durable_write
from rbox.tasks.model import Spec
import test_core

KEY = "a" * 32


class TaskClientTests(unittest.TestCase):
    def setUp(self) -> None:
        test_core.CoreTests.setUp(self)
        package = snapshot.task_directory(KEY) / "payload.tar.gz"
        durable_write(package, b"frozen fixture")
        spec = Spec(KEY, "box-a", "builder", "demo", "b" * 40, ("true",), (), 1, "c" * 64, 0, 1)
        self.record = snapshot.journal().accept(spec, digest(package), "LOCAL_PENDING")
        self.remote = Mock(spec=Remote)
        self.remote.box = self.box
        self.remote.state = State(self.box.name)
        self.remote.peer = self.peers[0]
        upload = patch("rbox.delivery.upload.upload", return_value=None)
        upload.start()
        self.addCleanup(upload.stop)

    def response(self, state: str, code: int | None = None) -> runner.Result:
        receipt = self.record.receipt()
        receipt.update(state=state, command_exit=code)
        return runner.Result(0, json.dumps(receipt).encode())

    def test_lost_acceptance_response_keeps_binding_and_reconciles_same_id(self) -> None:
        self.remote.execute.side_effect = [runner.Result(0, b"boot-a\n"),
                                          runner.Result(0, json.dumps(
                                              {"id": KEY, "state": "MISSING"}).encode()),
                                          runner.Result(0, self.record.spec.stamp.encode()),
                                          runner.CommandTimeout("ssh", 60, runner.Result(-9))]
        with patch.object(client, "remote_for", return_value=self.remote):
            with self.assertRaises(runner.CommandTimeout):
                client.resume(KEY)
            stored = snapshot.journal().get(KEY)
            self.assertTrue(stored.binding)
            self.assertEqual(stored.generation, "boot-a")
            self.remote.execute.side_effect = [runner.Result(0, b"boot-a\n"), self.response("FAILED", 7)]
            receipt = client.resume(KEY)
        self.assertEqual(receipt["command_exit"], 7)
        self.assertEqual(self.remote.execute.call_count, 6)
        self.assertEqual(snapshot.journal().get(KEY).state, "FAILED")

    def test_missing_original_on_changed_generation_never_reuploads(self) -> None:
        snapshot.journal().update(KEY, binding=json.dumps(self.peers[0].identity), generation="boot-a")
        self.remote.execute.side_effect = [runner.Result(0, b"boot-b\n"),
                                          runner.Result(0, json.dumps(
                                              {"id": KEY, "state": "MISSING"}).encode())]
        with patch.object(client, "remote_for", return_value=self.remote):
            with self.assertRaisesRegex(RuntimeError, "not rerun"):
                client.resume(KEY)
        self.remote.transfer.assert_not_called()

    def test_completed_original_with_wrong_source_is_rejected(self) -> None:
        response = self.record.receipt()
        response.update(state="SUCCEEDED", command_exit=0, head="d" * 40)
        with self.assertRaisesRegex(ValueError, "source identity mismatch"):
            client.validate(self.record, response)

    def test_missing_result_after_observed_acceptance_is_unknown(self) -> None:
        snapshot.journal().update(KEY, state="QUEUED")
        receipt = client.remember(snapshot.journal().get(KEY), {"id": KEY, "state": "MISSING"})
        self.assertEqual(receipt["state"], "UNKNOWN")
        self.assertIsNone(receipt["command_exit"])

    def test_permission_errors_are_not_transient_but_connection_resets_are(self) -> None:
        self.assertFalse(client.transient(RuntimeError("Permission denied")))
        self.assertTrue(client.transient(RuntimeError("Connection reset by peer")))

    def test_wait_for_bound_but_unaccepted_task_reports_pending(self) -> None:
        snapshot.journal().bind(KEY, json.dumps(self.peers[0].identity), "boot-a")
        self.remote.execute.return_value = runner.Result(
            0, json.dumps({"id": KEY, "state": "MISSING"}).encode())
        with patch.object(client, "remote_for", return_value=self.remote):
            receipt, code = client.observe(KEY, True, 1)
        self.assertEqual(code, 75)
        self.assertEqual(receipt["state"], "LOCAL_PENDING")

    def test_concurrent_first_binding_cannot_replace_original_identity(self) -> None:
        snapshot.journal().bind(KEY, json.dumps(self.peers[0].identity), "boot-a")
        with self.assertRaisesRegex(ValueError, "not rerun"):
            snapshot.journal().bind(KEY, json.dumps(self.peers[1].identity), "boot-b")
        self.assertEqual(snapshot.journal().get(KEY).generation, "boot-a")

    def test_registration_imports_when_argparse_types_are_not_runtime_generics(self) -> None:
        with patch.object(argparse, "_SubParsersAction", object):
            namespace = runpy.run_path(tasks.__file__)
            self.assertIsInstance(namespace["add_commands"].__annotations__["commands"], str)
        self.assertTrue(callable(namespace["add_commands"]))

    def test_known_original_completion_is_available_without_remote_connectivity(self) -> None:
        snapshot.journal().update(KEY, state="FAILED", command_exit=7)
        with patch.object(client, "remote_for", side_effect=AssertionError("No transport needed")):
            receipt, code = client.observe(KEY, True, 1)
        self.assertEqual(code, 7)
        self.assertEqual(receipt["observation"], "local")

    def test_not_started_wait_uses_125_only_when_no_original_exit_exists(self) -> None:
        with patch.object(client, "remote_for", side_effect=AssertionError("No transport needed")):
            for original, expected in ((None, 125), (0, 0), (7, 7), (75, 75)):
                snapshot.journal().update(KEY, state="NOT_STARTED", command_exit=original)
                receipt, code = client.observe(KEY, True, 1)
                self.assertEqual(receipt["command_exit"], original)
                self.assertEqual(code, expected)

    def test_late_acceptance_ack_cannot_overwrite_a_pushed_completion(self) -> None:
        def accepted(*args: object, **kwargs: object) -> runner.Result:
            snapshot.journal().update(KEY, state="FAILED", command_exit=7)
            return self.response("QUEUED")

        def execute(command: str, **kwargs: object) -> runner.Result:
            if command == "cat /proc/sys/kernel/random/boot_id":
                return runner.Result(0, b"boot-a\n")
            if command == 'cat "$HOME/.rbox/stamp" 2>/dev/null || true':
                return runner.Result(0, self.record.spec.stamp.encode())
            if shlex.split(command)[3] == "inspect":
                return runner.Result(0, json.dumps({"id": KEY, "state": "MISSING"}).encode())
            return accepted()

        self.remote.execute.side_effect = execute
        with patch.object(client, "remote_for", return_value=self.remote):
            receipt = client.resume(KEY)
        self.assertEqual(receipt["state"], "FAILED")
        self.assertEqual(receipt["command_exit"], 7)
        self.assertEqual(snapshot.journal().get(KEY).state, "FAILED")

    def test_wait_returns_pushed_completion_after_unreachable_query(self) -> None:
        snapshot.journal().bind(KEY, json.dumps(self.peers[0].identity), "boot-a")

        def disconnected(*args: object, **kwargs: object) -> runner.Result:
            snapshot.journal().observed(KEY, "FAILED", 7, "")
            raise RuntimeError("Connection reset by peer")

        self.remote.execute.side_effect = disconnected
        with patch.object(client, "remote_for", return_value=self.remote), \
                patch.object(client.time, "monotonic", side_effect=(0, 0, 0, 0.001)), \
                patch.object(client, "Event") as event:
            receipt, code = client.observe(KEY, True, 0.001)
        self.remote.execute.assert_called_once()
        event.return_value.wait.assert_not_called()
        self.assertEqual(code, 7)
        self.assertEqual(receipt["observation"], "local")


if __name__ == "__main__":
    unittest.main()
