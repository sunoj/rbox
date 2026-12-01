# Original job recovery, bounded reconnection and no-rerun regressions.
# Uses recorded local plans and fake transport/status; never contacts boxes.
import contextlib
import io
import unittest
from dataclasses import replace
from unittest.mock import Mock, patch

from rbox import cli, ensure, job_records, jobs, recovery, runner, transfer
from rbox.remote import Remote
import test_core

JOB = "a" * 32
REPLACEMENT = "b" * 32


class RecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        test_core.CoreTests.setUp(self)

    def recorded(self) -> Remote:
        remote = Remote(self.box)
        remote.peer = self.peers[0]
        remote.state.contact(remote.peer)
        remote.state.ensured(ensure.stamp(self.box))
        job_records.remember_job(remote, JOB)
        return remote

    def test_original_completion_after_offline_is_read_without_rerun(self) -> None:
        remote = self.recorded()
        reader = Mock(side_effect=[RuntimeError("offline"), 7])
        offline = replace(self.peers[0], online=False)
        with patch.object(recovery, "status", side_effect=[[offline], self.peers]), patch.object(
                Remote, "execute", return_value=runner.Result(0, b"completed\n")), patch.object(
                transfer, "sync") as sync, patch.object(jobs, "start") as start:
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(recovery.observe(remote, JOB, 10, reader), 7)
        sync.assert_not_called()
        start.assert_not_called()

    def test_running_original_is_resumed_without_duplicate(self) -> None:
        remote = self.recorded()
        offline = replace(self.peers[0], online=False)
        with patch.object(recovery, "status", side_effect=[[offline], self.peers]), patch.object(
                Remote, "execute", return_value=runner.Result(0, b"running\n")), patch.object(
                jobs, "start") as start, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(recovery.observe(remote, JOB, 10,
                                             Mock(side_effect=[RuntimeError("offline"), 0])), 0)
        start.assert_not_called()

    def test_completed_job_never_checks_recovery_or_replays(self) -> None:
        remote = self.recorded()
        with patch.object(remote, "execute", return_value=runner.Result(0, b"0\n")), patch.object(
                recovery, "status") as status, patch.object(jobs, "start") as start:
            self.assertEqual(jobs.wait(remote, JOB), 0)
        status.assert_not_called()
        start.assert_not_called()

    def test_poll_error_with_unchanged_online_identity_is_not_job_loss(self) -> None:
        remote = self.recorded()
        with patch.object(recovery, "status", return_value=self.peers), patch.object(
                jobs, "start") as start:
            with self.assertRaisesRegex(RuntimeError, "Permission denied"):
                recovery.observe(remote, JOB, 10, Mock(side_effect=RuntimeError("Permission denied")))
        start.assert_not_called()

    def test_reconnect_backoff_is_bounded_at_deadline(self) -> None:
        offline = replace(self.peers[0], online=False)
        with patch.object(recovery, "status", return_value=[offline]) as status, patch.object(
                recovery.time, "monotonic", side_effect=[0, 0, 0, 1, 1, 3]), patch.object(
                recovery.time, "sleep") as sleep:
            with self.assertRaisesRegex(RuntimeError, "within 3 s"):
                recovery.reconnect(Remote(self.box), 3)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [1, 2])
        self.assertEqual(status.call_count, 2)

    def test_reconnect_expiration_and_missing_job_are_infrastructure(self) -> None:
        for missing in (True, False):
            remote = self.recorded()
            changed = replace(self.peers[0], identity=("replacement", "nodekey:replacement"))
            effect = None if missing else RuntimeError("box did not return within 900 s")
            with patch.object(recovery, "original_state", return_value="lost"), patch.object(recovery, "status", return_value=[changed]), patch.object(
                    recovery, "reconnect", return_value=changed, side_effect=effect), patch.object(
                    jobs, "start") as start, contextlib.redirect_stderr(io.StringIO()) as output:
                self.assertEqual(recovery.observe(remote, JOB, 10,
                                                 Mock(side_effect=RuntimeError("offline"))), 76)
            start.assert_not_called()
            self.assertIn("infrastructure: box lost mid-job;", output.getvalue())

    def test_wait_new_process_binds_to_launch_identity_before_contact(self) -> None:
        remote = self.recorded()
        changed = replace(self.peers[0], identity=("replacement", "nodekey:replacement"))
        with patch.object(recovery, "original_state", return_value="lost"), patch("rbox.remote.status", return_value=[changed]), patch.object(
                recovery, "status", return_value=[changed]), patch.object(
                jobs, "start") as start, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(jobs.wait(Remote(self.box), JOB), 76)
        start.assert_not_called()

    def test_run_start_persists_identity_for_later_wait(self) -> None:
        remote = self.recorded()
        with patch.object(jobs, "require", return_value="stamp"), patch.object(
                remote, "execute", return_value=runner.Result(0, REPLACEMENT.encode())), patch.object(
                jobs.uuid, "uuid4") as identifier:
            identifier.return_value.hex = REPLACEMENT
            self.assertEqual(jobs.start(remote, ["true"], "~/tree/crate"), REPLACEMENT)
        plan = job_records.load(REPLACEMENT, Remote(self.box))
        self.assertEqual(plan.identity, self.peers[0].identity)

    def test_original_job_code_is_retained_for_cli_wait(self) -> None:
        self.recorded()
        with patch.object(Remote, "execute", return_value=runner.Result(0, b"17\n")):
            self.assertEqual(cli.main(["wait", "box-a", JOB]), 17)

    def test_recovery_records_reject_wrong_box_or_malformed_identity(self) -> None:
        remote = self.recorded()
        record = job_records.job_state(JOB)
        for field, value in (("box", "box-b"), ("identity", ["one"]),
                             ("identity", "nodekey:bad")):
            with self.subTest(field=field):
                saved = record.data[field]
                record.data[field] = value
                record.save()
                with self.assertRaisesRegex(ValueError, "Invalid local job recovery record"):
                    job_records.load(JOB, remote)
                record.data[field] = saved
