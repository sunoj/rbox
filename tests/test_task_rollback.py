# Accepted-task loss diagnostics and durable receipt markers across local and remote journals.
# Uses private SQLite stores, injectable launch files and mocked transport; no remote execution.
import json
import shlex
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from rbox import store_identity
from rbox.delivery.admission import publish
from rbox.observation_state import rollback_observation, state_behind
from rbox.tasks import client, receive
from rbox.tasks.model import Spec
from rbox.tasks.store import Store

A, B = (letter * 32 for letter in "ab")
HASH = "d" * 64
OPERATOR = "; re-verifying with a fresh submit is the operator's decision"


class RollbackTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.local = Store(self.root / "local/tasks.sqlite")
        self.inbox = self.root / "remote/inbox"
        self.remote = Store(self.inbox / "tasks.sqlite")
        self.spec = Spec(A, "box-a", "builder", "demo", "e" * 40, ("true",), (), 1, HASH, 0, 1)
        self.record = self.local.accept(self.spec, HASH, "LOCAL_PENDING")
        self.launch = self.root / "launch-id"
        self.launch.write_text("launch-a\n")
        journal = patch.object(client, "journal", return_value=self.local)
        journal.start()
        self.addCleanup(journal.stop)

    def accepted(self) -> None:
        raw = self.record.receipt()
        raw.update(state="QUEUED", seq=7, instance="instance-a", launch="launch-a")
        client.remember(self.record, raw)
        self.record = self.local.get(A)

    def missing(self, **markers: object) -> dict[str, object]:
        raw = {"id": A, "state": "MISSING", "seq": 7,
               "instance": "instance-a", "launch": "launch-a", "seq_owner": ""}
        raw.update(markers)
        return client.remember(self.record, raw)

    def assert_unknown(self, receipt: dict[str, object], detail: str) -> None:
        self.assertEqual(receipt["state"], "UNKNOWN")
        self.assertIsNone(receipt["command_exit"])
        self.assertEqual(receipt["detail"], detail + OPERATOR)
        self.assertEqual(self.local.get(A).detail, receipt["detail"])

    def test_launch_change_takes_precedence_over_instance_and_sequence(self) -> None:
        self.accepted()
        self.assert_unknown(self.missing(launch="launch-b", instance="instance-b", seq_owner=B),
                            "box rolled back after acceptance (launch launch-a -> launch-b); "
                            "command was not rerun")

    def test_instance_change_takes_precedence_over_sequence(self) -> None:
        self.accepted()
        self.assert_unknown(self.missing(instance="instance-b", seq_owner=B),
                            "box task store replaced after acceptance (instance changed); "
                            "command was not rerun")

    def test_reused_sequence_names_the_other_task(self) -> None:
        self.accepted()
        self.assert_unknown(self.missing(seq_owner=B),
                            f"box state diverged (fork or rollback): seq 7 now belongs to task {B}; "
                            "command was not rerun")

    def test_same_markers_or_same_sequence_owner_keep_generic_detail(self) -> None:
        self.accepted()
        for owner in ("", A):
            with self.subTest(owner=owner):
                self.assert_unknown(self.missing(seq_owner=owner),
                                    "Original task is missing; command was not rerun")

    def test_unaccepted_missing_task_remains_pending(self) -> None:
        receipt = self.missing(launch="launch-b", instance="instance-b", seq_owner=B)
        self.assertEqual(receipt["state"], "LOCAL_PENDING")
        self.assertEqual(receipt["detail"], "")

    def test_receipt_markers_persist_and_track_latest_observation(self) -> None:
        self.accepted()
        reopened = Store(self.local.path)
        self.assertEqual((reopened.get(A).seq, reopened.get(A).instance, reopened.get(A).launch),
                         (7, "instance-a", "launch-a"))
        raw = self.record.receipt()
        raw.update(seq=8, instance="instance-b", launch="launch-b")
        client.remember(self.record, raw)
        self.assertEqual((self.local.get(A).seq, self.local.get(A).instance, self.local.get(A).launch),
                         (8, "instance-b", "launch-b"))

    def test_query_sends_recorded_remote_sequence_without_replaying(self) -> None:
        self.accepted()
        remote = Mock()
        raw = b'{"id":"' + A.encode() + b'","state":"MISSING"}'
        remote.execute.return_value.check.return_value.stdout = raw
        client.query(remote, self.record)
        arguments = shlex.split(remote.execute.call_args.args[0])
        self.assertEqual(arguments[3:], ["inspect", A, HASH, "0", "7", "QUEUED", "kick"])
        remote.execute.assert_called_once()

    def publish(self, key: str = A) -> dict[str, object]:
        staging = self.root / ("upload-" + key)
        (staging / "runtime").mkdir(parents=True)
        (staging / "payload.tar.gz").write_bytes(b"fixture")
        (self.inbox / "objects").mkdir(exist_ok=True)
        return publish(self.inbox, staging, replace(self.spec, id=key), HASH, "boot-a", self.launch)

    def test_remote_acceptance_and_inspection_carry_markers(self) -> None:
        receipt = self.publish()
        self.assertEqual(receipt["seq"], 1)
        self.assertEqual(receipt["instance"], self.remote.instance)
        self.assertEqual(receipt["launch"], "launch-a")
        with patch.object(receive, "kick"):
            observed = receive.inspect(self.inbox, A, HASH, 0, 1, self.launch)
        for field in ("seq", "instance", "launch"):
            self.assertEqual(observed[field], receipt[field])
        self.assertEqual(self.publish()["seq"], 1)

    def test_missing_inspection_reports_current_markers_and_sequence_owner(self) -> None:
        self.publish(B)
        self.launch.write_text("launch-b\n")
        missing = receive.inspect(self.inbox, A, HASH, 0, 1, self.launch)
        self.assertEqual(missing["state"], "MISSING")
        self.assertEqual(missing["seq_owner"], B)
        self.assertEqual(missing["instance"], self.remote.instance)
        self.assertEqual(missing["launch"], "launch-b")

    def test_missing_database_still_reports_launch_and_no_sequence_owner(self) -> None:
        missing = receive.inspect(self.root / "absent", A, HASH, 0, 7, self.launch)
        self.assertEqual(missing, {"id": A, "state": "MISSING", "seq": 7, "seq_owner": "",
                                   "instance": "", "launch": "launch-a", "rollback_prone": True})

    def test_absent_launch_marker_is_empty(self) -> None:
        self.launch.unlink()
        self.assertEqual(self.publish()["launch"], "")

    def test_store_instance_persists_is_private_and_differs_between_stores(self) -> None:
        instance = self.remote.instance
        self.assertEqual(Store(self.remote.path).instance, instance)
        self.assertNotEqual(self.local.instance, instance)
        path = self.remote.path.with_name("tasks.sqlite.instance")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_existing_journal_migrates_receipt_columns_without_changing_task(self) -> None:
        with self.local.transaction() as connection:
            for column in ("receipt_seq", "receipt_instance", "receipt_launch"):
                connection.execute(f"ALTER TABLE tasks DROP COLUMN {column}")
        restored = Store(self.local.path).get(A)
        self.assertEqual(restored.spec, self.record.spec)
        self.assertEqual(restored.state, "LOCAL_PENDING")
        self.assertEqual((restored.seq, restored.instance, restored.launch), (None, "", ""))

    def test_missing_row_with_surviving_runtime_is_missing_not_a_conflict(self) -> None:
        self.publish()
        with self.remote.transaction() as connection:
            connection.execute("DELETE FROM tasks WHERE id=?", (A,))
        missing = receive.inspect(self.inbox, A, HASH, 0, 1, self.launch)
        self.assertEqual(missing["state"], "MISSING")
        self.assertEqual(missing["seq_owner"], "")

    def test_receiver_does_not_kick_a_row_behind_the_observed_state(self) -> None:
        self.publish()
        with patch.object(receive, "kick") as kick:
            raw = receive.inspect(self.inbox, A, HASH, 0, 1, self.launch, observed="RUNNING")
        self.assertEqual(raw["state"], "QUEUED")
        kick.assert_not_called()

    def test_requeued_startup_retry_is_not_a_rollback(self) -> None:
        # The worker moves an unlaunched PREPARING attempt back to QUEUED; it must still be kicked.
        self.publish()
        with patch.object(receive, "kick") as kick:
            raw = receive.inspect(self.inbox, A, HASH, 0, 1, self.launch, observed="PREPARING")
        self.assertEqual(raw["state"], "QUEUED")
        kick.assert_called_once()
        self.assertFalse(state_behind("PREPARING", "QUEUED"))

    def test_receiver_kicks_running_row_at_the_observed_state(self) -> None:
        self.publish()
        self.remote.update(A, state="RUNNING")
        with patch.object(receive, "kick") as kick:
            receive.inspect(self.inbox, A, HASH, 0, 1, self.launch, observed="RUNNING")
        kick.assert_called_once()

    def test_identity_changed_inspection_never_kicks_and_opens_database_read_only(self) -> None:
        self.publish()
        connect = receive.sqlite3.connect
        with patch.object(receive, "kick") as kick, \
                patch.object(receive.sqlite3, "connect", wraps=connect) as opened:
            receive.inspect(self.inbox, A, HASH, 0, 1, self.launch,
                            observed="LOCAL_PENDING", no_kick=True)
        kick.assert_not_called()
        self.assertTrue(opened.call_args.kwargs["uri"])
        self.assertTrue(opened.call_args.args[0].endswith("?mode=ro"))

    def test_client_reports_rolled_back_row_as_unknown_without_regressing_journal(self) -> None:
        self.accepted()
        self.record = self.local.observed(A, "RUNNING", None, "")
        remote = Mock()
        remote.execute.return_value.check.return_value.stdout = self.queued_response()
        receipt = client.remember(self.record, client.query(remote, self.record))
        self.assert_unknown(receipt, "box state rolled back after observation "
                            "(journal RUNNING, box QUEUED); command was not rerun")
        self.assertEqual(self.local.get(A).state, "UNKNOWN")
        arguments = shlex.split(remote.execute.call_args.args[0])
        self.assertEqual(arguments[3:], ["inspect", A, HASH, "0", "7", "RUNNING", "kick"])

    def queued_response(self) -> bytes:
        return json.dumps({**self.record.receipt(), "state": "QUEUED"}).encode()

    def test_late_observation_checks_current_journal_state_inside_transaction(self) -> None:
        self.accepted()
        stale = self.record
        self.local.observed(A, "RUNNING", None, "")
        current = self.local.get(A)
        receipt = client.remember(stale, {**stale.receipt(), "state": "QUEUED"})
        self.assertEqual(receipt["state"], "RUNNING")
        self.assertEqual(self.local.get(A), current)

    def test_state_order_fences_each_regression_and_allows_terminal_resolution(self) -> None:
        stages = [("QUEUED", "PREPARING"), ("STARTING",), ("RUNNING",),
                  ("SUCCEEDED", "FAILED", "NOT_STARTED", "UNKNOWN")]
        for observed_rank, observed_states in enumerate(stages):
            for actual_rank, actual_states in enumerate(stages):
                for observed in observed_states:
                    for actual in actual_states:
                        with self.subTest(observed=observed, actual=actual):
                            self.assertEqual(state_behind(observed, actual), actual_rank < observed_rank)
        raw = {**self.record.receipt(), "state": "SUCCEEDED", "command_exit": 0}
        record = self.local.observed(A, "UNKNOWN", None, "uncertain")
        self.assertEqual(rollback_observation(record, raw), raw)

    def test_read_only_inspection_does_not_create_a_missing_instance_file(self) -> None:
        self.publish()
        path = self.remote.path.with_name("tasks.sqlite.instance")
        path.unlink()
        with patch.object(receive, "kick") as kick:
            raw = receive.inspect(self.inbox, A, HASH, 0, 1, self.launch, no_kick=True)
        self.assertEqual(raw["instance"], "")
        self.assertFalse(path.exists())
        kick.assert_not_called()

    def test_instance_symlink_is_refused_even_after_initial_check(self) -> None:
        target = self.root / "target-instance"
        target.write_text("a" * 32)
        path = self.remote.path.with_name("tasks.sqlite.instance")
        path.unlink()
        path.symlink_to(target)
        with self.assertRaisesRegex(ValueError, "symlink"):
            store_identity.store_instance(self.remote.path)
        with patch.object(Path, "is_symlink", return_value=False), self.assertRaises(OSError):
            store_identity.store_instance(self.remote.path)
