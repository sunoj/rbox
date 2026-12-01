# Hermetic durable-journal tests for acceptance, stale attempts and outcome reconciliation.
# Uses stdlib SQLite and temporary paths; no transport or remote subprocesses.
import tempfile
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from rbox.tasks.model import Spec
from rbox.tasks.store import Store
from rbox.tasks.worker import reconcile

KEY = "a" * 32
HASH = "b" * 64


class TaskStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.database = Store(Path(temporary.name) / "tasks.sqlite")
        self.spec = Spec(KEY, "box-a", "builder", "demo", "c" * 40, ("true",), (), 1, HASH, 0, 1024)

    def accepted(self) -> None:
        with patch("rbox.tasks.store.boot_id", return_value="boot-a"):
            self.database.accept(self.spec, HASH, "QUEUED", "boot-a")

    def test_acceptance_survives_reopen_and_deduplicates_without_losing_outcome(self) -> None:
        self.accepted()
        self.database.update(KEY, state="FAILED", command_exit=7)
        reopened = Store(self.database.path)
        duplicate = reopened.accept(self.spec, HASH, "QUEUED", "new-boot")
        self.assertEqual(duplicate.state, "FAILED")
        self.assertEqual(duplicate.command_exit, 7)
        self.assertEqual(reopened.path.stat().st_mode & 0o777, 0o600)

    def test_same_id_with_different_payload_is_rejected(self) -> None:
        self.accepted()
        with self.assertRaisesRegex(ValueError, "conflicts"):
            self.database.accept(self.spec, "d" * 64, "QUEUED", "boot-a")

    def test_transaction_flushes_journal_unlink_and_darwin_drive_cache(self) -> None:
        with self.database.transaction() as connection:
            self.assertEqual(connection.execute("PRAGMA journal_mode").fetchone()[0], "delete")
            self.assertEqual(connection.execute("PRAGMA synchronous").fetchone()[0], 3)
            self.assertEqual(connection.execute("PRAGMA fullfsync").fetchone()[0],
                             int(sys.platform == "darwin"))
        with patch("sys.platform", "darwin"), self.database.transaction() as connection:
            self.assertEqual(connection.execute("PRAGMA fullfsync").fetchone()[0], 1)

    def test_changed_generation_cannot_accept_new_work(self) -> None:
        with patch("rbox.tasks.store.boot_id", return_value="boot-b"):
            with self.assertRaisesRegex(ValueError, "generation changed"):
                self.database.accept(self.spec, HASH, "QUEUED", "boot-a")
        self.assertEqual(self.database.active(), [])

    def test_dead_preparation_gets_new_claim_and_stale_token_cannot_start(self) -> None:
        self.accepted()
        self.database.transition(KEY, "", ("QUEUED",), "PREPARING", token="old")
        with patch("rbox.tasks.worker.alive", return_value=False):
            reconcile(self.database, self.database.get(KEY))
        self.assertEqual(self.database.get(KEY).state, "QUEUED")
        self.assertFalse(self.database.transition(KEY, "old", ("PREPARING",), "STARTING"))
        self.assertTrue(self.database.transition(KEY, "", ("QUEUED",), "PREPARING", token="new"))
        self.assertFalse(self.database.transition(KEY, "old", ("PREPARING",), "STARTING"))

    def test_dead_launch_is_unknown_and_original_result_can_still_complete(self) -> None:
        self.accepted()
        self.database.update(KEY, state="STARTING", token="original")
        with patch("rbox.tasks.worker.alive", return_value=False):
            reconcile(self.database, self.database.get(KEY))
        self.assertEqual(self.database.get(KEY).state, "UNKNOWN")
        self.assertFalse(self.database.transition(KEY, "original", ("QUEUED",), "PREPARING"))
        self.assertTrue(self.database.transition(KEY, "original", ("UNKNOWN",), "FAILED", command_exit=17))
        self.assertEqual(self.database.get(KEY).command_exit, 17)

    def test_live_original_is_never_requeued(self) -> None:
        self.accepted()
        self.database.update(KEY, state="RUNNING", token="original", pid=123)
        with patch("rbox.tasks.worker.alive", return_value=True):
            reconcile(self.database, self.database.get(KEY))
        self.assertEqual(self.database.get(KEY).state, "RUNNING")


if __name__ == "__main__":
    unittest.main()
