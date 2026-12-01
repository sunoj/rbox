# Full and delta acceptance refusal, transport ambiguity and polling race regressions.
# Uses real resume and isolated receiver subprocesses; no remote command execution.
import json
import shlex
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from rbox import runner
from rbox.remote import Remote
from rbox.tasks import client, snapshot
import test_task_client
import test_task_delta
import test_task_admission_regressions

KEY = test_task_client.KEY


class AcceptBoundaryTests(unittest.TestCase):
    setUp = test_task_client.TaskClientTests.setUp

    def deliver(self, outcome: object) -> None:
        self.remote.execute.side_effect = [runner.Result(0, b"boot-a"),
            runner.Result(0, json.dumps({"id": KEY, "state": "MISSING"}).encode()),
            runner.Result(0, self.record.spec.stamp.encode()), outcome]
        with patch.object(client, "remote_for", return_value=self.remote):
            client.resume(KEY)

    def test_explicit_receiver_refusal_clears_accept_sent(self) -> None:
        response = runner.Result(0, b'{"accept_refused":true,"error":"fixture refusal"}')
        with self.assertRaises(ValueError):
            self.deliver(response)
        self.assertIs(snapshot.journal().get(KEY).accept_sent, False)

    def test_transport_timeout_and_unstructured_error_remain_uncertain(self) -> None:
        for outcome in (runner.CommandTimeout("ssh", 60, runner.Result(-9)),
                        runner.Result(1, b"", b"fixture refusal")):
            with self.subTest(outcome=outcome), self.assertRaises(RuntimeError):
                self.deliver(outcome)
            self.assertIs(snapshot.journal().get(KEY).accept_sent, True)
            with snapshot.journal().transaction() as connection:
                connection.execute("UPDATE tasks SET accept_sent=0")

    def test_real_prepare_failure_before_accept_clears_accept_sent(self) -> None:
        def execute(command: str, **kwargs: object) -> runner.Result:
            if command.startswith("python3 -c") and shlex.split(command)[3] == "accept":
                remote = Remote(self.box)
                with patch.object(remote, "prepare", side_effect=RuntimeError("fixture prepare failure")):
                    return remote.execute(command)
            return next(responses)
        responses = iter([runner.Result(0, b"boot-a"), runner.Result(0,
            json.dumps({"id": KEY, "state": "MISSING"}).encode()),
            runner.Result(0, self.record.spec.stamp.encode())])
        self.remote.execute.side_effect = execute
        with patch.object(client, "remote_for", return_value=self.remote), \
                self.assertRaisesRegex(RuntimeError, "fixture prepare failure"):
            client.resume(KEY)
        self.assertIs(snapshot.journal().get(KEY).accept_sent, False)

    def test_poll_while_accept_is_in_flight_allows_receipt(self) -> None:
        def execute(command: str, **kwargs: object) -> runner.Result:
            if command == "cat /proc/sys/kernel/random/boot_id":
                return runner.Result(0, b"boot-a")
            if command.startswith("cat "):
                return runner.Result(0, self.record.spec.stamp.encode())
            if shlex.split(command)[3] == "inspect":
                return runner.Result(0, json.dumps({"id": KEY, "state": "MISSING",
                                                    "rollback_prone": True}).encode())
            self.assertIs(snapshot.journal().get(KEY).accept_sent, True)
            with ThreadPoolExecutor(max_workers=1) as pool:
                for wait in (False, True):
                    receipt, _ = pool.submit(client.observe, KEY, wait, 1).result(timeout=5)
                    self.assertEqual(receipt["state"], "LOCAL_PENDING")
                with self.assertRaisesRegex(ValueError, "remote task is missing"):
                    pool.submit(client.collect, KEY).result(timeout=5)
            self.assertEqual(snapshot.journal().get(KEY).state, "LOCAL_PENDING")
            return runner.Result(0, json.dumps({**self.record.receipt(), "state": "QUEUED"}).encode())
        self.remote.execute.side_effect = execute
        with patch.object(client, "remote_for", return_value=self.remote):
            self.assertEqual(client.resume(KEY)["state"], "QUEUED")


class DeltaBoundaryTests(unittest.TestCase):
    setUp = test_task_delta.DeltaProtocolTests.setUp
    freeze = test_task_delta.DeltaProtocolTests.freeze
    prepare = test_task_delta.DeltaProtocolTests.prepare
    execute = test_task_delta.DeltaProtocolTests.execute

    def test_delta_refusal_clears_accept_sent(self) -> None:
        key, _, _ = self.prepare()
        original = self.execute
        def execute(command: str, **kwargs: object) -> runner.Result:
            if command.startswith("python3 -c") and shlex.split(command)[3] == "delta-accept":
                return runner.Result(0, b'{"accept_refused":true,"error":"fixture refusal"}')
            return original(command, **kwargs)
        self.remote.execute.side_effect = execute
        with patch.object(client, "remote_for", return_value=self.remote), self.assertRaises(ValueError):
            client.resume(key)
        self.assertIs(snapshot.journal().get(key).accept_sent, False)

    def test_delta_unavailable_then_full_upload_failure_is_safe_to_retry(self) -> None:
        key, _, _ = self.prepare()
        self.evict = True
        original = self.execute
        def execute(command: str, **kwargs: object) -> runner.Result:
            if command.startswith("python3 -c") and shlex.split(command)[3] == "offset":
                raise ConnectionResetError("fixture full upload lost")
            return original(command, **kwargs)
        self.remote.execute.side_effect = execute
        with patch.object(client, "remote_for", return_value=self.remote), \
                self.assertRaises(ConnectionResetError):
            client.resume(key)
        self.assertIs(snapshot.journal().get(key).accept_sent, False)


class ReceiverBoundaryTests(unittest.TestCase):
    setUp = test_task_admission_regressions.AdmissionRegressionTests.setUp
    freeze = test_task_admission_regressions.AdmissionRegressionTests.freeze
    stage = test_task_admission_regressions.AdmissionRegressionTests.stage
    request = test_task_admission_regressions.AdmissionRegressionTests.request

    def test_failure_after_publish_is_never_reported_as_refusal(self) -> None:
        original = client.endpoint
        def endpoint(*args: object) -> str:
            command = shlex.split(original(*args))
            command[2] = command[2].replace('result["spec_digest"] = spec_digest(spec.encode())',
                'raise ValueError("fixture after publication")')
            return shlex.join(command)
        with patch.object(client, "endpoint", side_effect=endpoint):
            result = self.request("accept")
        self.assertNotEqual(result.code, 0)
        self.assertNotIn(b'"accept_refused": true', result.stdout)
        self.assertIn(b"fixture after publication", result.stderr)

    def test_full_and_delta_prepublication_refusals_are_structured(self) -> None:
        key, _ = self.freeze()
        record = snapshot.journal().get(key)
        for operation, arguments in (("accept", ("0", "boot-a")),
                ("delta-accept", ("0", "e" * 64, "f" * 64, "0", "boot-a"))):
            with self.subTest(operation=operation):
                command = shlex.split(client.endpoint(operation, record, *arguments))
                result = runner.run([sys.executable, "-I", *command[1:]])
                self.assertEqual(result.code, 1, result.stderr)
                self.assertTrue(result.stdout, "receiver omitted structured refusal")
                self.assertIs(json.loads(result.stdout).get("accept_refused"), True)


class PublicationBoundaryTests(unittest.TestCase):
    from test_task_rollback import RollbackTests
    setUp = RollbackTests.setUp
    publish = RollbackTests.publish

    def test_full_queue_before_publication_is_explicit_refusal(self) -> None:
        with self.remote.transaction() as connection:
            for index in range(100):
                connection.execute("INSERT INTO tasks(id,spec,digest,state) VALUES(?,?,?,'QUEUED')",
                                   (f"{index:032x}", self.spec.encode(), self.record.digest))
        with self.assertRaises(ValueError) as caught:
            self.publish()
        self.assertIs(getattr(caught.exception, "accept_refused", None), True)
        self.assertFalse((self.inbox / "objects" / self.spec.id).exists())

    def test_failure_after_object_rename_is_never_refusal(self) -> None:
        from rbox.tasks import files
        original = files.flush_directory
        destination = self.inbox / "objects" / self.spec.id
        def flush(path: object) -> None:
            if path == destination:
                raise OSError("fixture post-publication flush failure")
            original(path)
        with patch.object(files, "flush_directory", side_effect=flush), self.assertRaises(OSError) as caught:
            self.publish()
        self.assertTrue(destination.exists())
        self.assertIsNot(getattr(caught.exception, "accept_refused", None), True)
