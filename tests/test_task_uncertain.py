# Acceptance ambiguity regressions through the real journal and resume path.
# Transport and upload are substituted; polling still uses real observation logic.
import json
import unittest
from unittest.mock import patch
from rbox import runner
from rbox.tasks import client, snapshot
from rbox.delivery import selection
import test_task_delivery

KEY = test_task_delivery.KEY


class UncertainTests(unittest.TestCase):
    setUp = test_task_delivery.DeliveryTests.setUp

    def execute(self, command: str, **kwargs: object) -> runner.Result:
        return runner.Result(0, b"boot-a")

    def seed(self, attempted: int, sent: int | None) -> None:
        with snapshot.journal().transaction() as connection:
            connection.execute("UPDATE tasks SET delivery_attempted=?, accept_sent=? WHERE id=?",
                               (attempted, sent, KEY))

    def resume(self, rollback: bool | None) -> dict[str, object]:
        raw = {"id": KEY, "state": "MISSING", "rollback_prone": rollback}
        def inspect(*args: object) -> tuple[dict[str, object], dict[str, object]]:
            return raw, client.remember(snapshot.journal().get(KEY), raw)
        accepted = {**self.record.receipt(), "state": "QUEUED"}
        with patch.object(client, "remote_for", return_value=self.remote), \
                patch.object(client, "inspect_and_remember", side_effect=inspect), \
                patch.object(client, "require_frozen") as stamp, \
                patch.object(selection, "deliver_payload", return_value=accepted) as upload:
            result = client.resume(KEY)
        self.uploaded, self.stamped = upload.called, stamp.called
        return result

    def test_uncertain_missing_settles_before_stamp_without_upload(self) -> None:
        for sent in (1, None):
            for rollback in (True, None):
                with self.subTest(sent=sent, rollback=rollback):
                    snapshot.journal().update(KEY, state="LOCAL_PENDING")
                    self.seed(1, sent)
                    self.assertEqual(self.resume(rollback)["state"], "UNKNOWN")
                    self.assertFalse(self.uploaded or self.stamped)

    def test_safe_missing_delivers(self) -> None:
        for attempted, sent, rollback in ((0, None, True), (0, 1, True), (0, 0, True),
                                          (1, 0, True), (1, 1, False)):
            with self.subTest(attempted=attempted, sent=sent, rollback=rollback):
                with snapshot.journal().transaction() as connection:
                    connection.execute("UPDATE tasks SET state='LOCAL_PENDING', receipt_received=0")
                self.seed(attempted, sent)
                self.assertEqual(self.resume(rollback)["state"], "QUEUED")
                self.assertTrue(self.uploaded)

    def test_not_started_returns_without_transport(self) -> None:
        snapshot.journal().update(KEY, state="NOT_STARTED")
        with patch.object(client, "remote_for", side_effect=AssertionError("transport used")):
            self.assertEqual(client.resume(KEY)["state"], "NOT_STARTED")

    def test_poll_during_accept_does_not_settle_uncertainty(self) -> None:
        self.seed(1, 1)
        raw = {"id": KEY, "state": "MISSING", "rollback_prone": True}
        self.assertEqual(client.remember(snapshot.journal().get(KEY), raw)["state"], "LOCAL_PENDING")
        result = client.remember(snapshot.journal().get(KEY),
                                 {**self.record.receipt(), "state": "QUEUED"})
        self.assertEqual(result["state"], "QUEUED")

    def test_never_attempted_row_remains_retryable_after_upload_failure(self) -> None:
        for sent in (0, 1, None):
            self.seed(0, sent)
            raw = {"id": KEY, "state": "MISSING", "rollback_prone": True}
            failure = ConnectionResetError("upload lost")
            with patch.object(client, "remote_for", return_value=self.remote), \
                    patch.object(client, "inspect_and_remember", return_value=(raw, {})), \
                    patch.object(client, "require_frozen"), \
                    patch.object(selection, "deliver_payload", side_effect=failure), \
                    self.assertRaises(ConnectionResetError):
                client.resume(KEY)
            self.assertIs(snapshot.journal().get(KEY).accept_sent, False)
