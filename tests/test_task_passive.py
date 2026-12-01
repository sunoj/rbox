# Passive attempt provenance across retries, rollback observations and legacy receipts.
# Exercises SQLite and client reconciliation without execution or identity enforcement.
import contextlib
import io
import unittest
from rbox.tasks import client
import test_task_rollback

A = test_task_rollback.A


class PassiveTests(unittest.TestCase):
    setUp = test_task_rollback.RollbackTests.setUp

    def observe(self, state: str, token: str, attempts: int) -> dict[str, object]:
        record = self.local.get(A)
        return client.remember(record, {**record.receipt(), "state": state, "token": token,
                                       "attempts": attempts, "seq": 1, "instance": "store-a",
                                       "launch": "launch-a"})

    def test_known_count_survives_without_an_attempt_token(self) -> None:
        from dataclasses import replace
        self.assertEqual(replace(self.record, attempts=2).receipt().get("attempts"), 2)

    def test_changed_token_warns_once_and_updates_without_blocking(self) -> None:
        self.observe("RUNNING", "attempt-a", 1)
        output = io.StringIO()
        with contextlib.redirect_stderr(output):
            self.observe("RUNNING", "attempt-b", 2)
            receipt = self.observe("RUNNING", "attempt-b", 2)
        self.assertEqual(receipt.get("token"), "attempt-b")
        self.assertEqual(receipt.get("attempts"), 2)
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(receipt.get("attempt_change"), "attempt changed: attempt-a → attempt-b; "
                         "the command may have run more than once")

    def test_preparing_retry_and_legacy_observation_remain_usable(self) -> None:
        self.observe("PREPARING", "attempt-a", 1)
        self.observe("QUEUED", "", 1)
        self.assertEqual(self.observe("PREPARING", "attempt-b", 2)["state"], "PREPARING")
        raw = self.local.get(A).receipt()
        raw.pop("token", None)
        raw.pop("attempts", None)
        raw.update(state="SUCCEEDED", command_exit=0)
        self.assertEqual(client.remember(self.local.get(A), raw)["state"], "SUCCEEDED")
        self.assertEqual(self.local.get(A).token, "attempt-b")

    def test_real_token_rollback_observation_reaches_unknown(self) -> None:
        self.observe("RUNNING", "attempt-a", 1)
        receipt = self.observe("QUEUED", "", 0)
        self.assertEqual(receipt["state"], "UNKNOWN")
        self.assertEqual(self.local.get(A).token, "")


class MixedRuntimeTests(unittest.TestCase):
    from test_task_results import ResultTests
    setUp = ResultTests.setUp
    body = ResultTests.body
    accept = ResultTests.accept

    def test_legacy_partial_push_then_known_observation_then_completion(self) -> None:
        import json
        data = b"prefix and tail"
        first = json.loads(self.body(data, 0, b"prefix"))
        first["receipt"].pop("token", None)
        first["receipt"].pop("attempts", None)
        self.assertFalse(self.accept(json.dumps(first).encode())["complete"])
        self.inbox.database.observed(A, "RUNNING", None, "", markers={"token": "attempt-a", "attempts": 1})
        tail = json.loads(self.body(data, 6, data[6:]))
        tail["receipt"].pop("token", None)
        tail["receipt"].pop("attempts", None)
        self.assertTrue(self.accept(json.dumps(tail).encode())["complete"])
        self.assertEqual(self.inbox.database.get(A).token, "attempt-a")
        self.assertEqual((self.directory / "collected.log").read_bytes(), data)
        self.assertFalse((self.directory / "collected-identity.json").exists())

    def test_completion_push_retains_known_metadata(self) -> None:
        from dataclasses import replace
        self.remote = replace(self.remote, token="attempt-a", attempts=2,
                              seq=7, instance="store-a", launch="launch-a")
        self.assertTrue(self.accept(self.body(b"done"))["complete"])
        receipt = self.inbox.database.get(A).receipt()
        self.assertEqual((receipt.get("token"), receipt.get("attempts"), receipt.get("seq")),
                         ("attempt-a", 2, 7))
        self.assertEqual((receipt.get("instance"), receipt.get("launch")), ("store-a", "launch-a"))
