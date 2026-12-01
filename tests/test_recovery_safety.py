# Recovery safety regressions with isolated state and fake remote transport.
# Covers launch acknowledgements, original job probes and changed identities.
import contextlib
import io
from dataclasses import replace
from unittest.mock import Mock, patch

import test_core
from rbox import ensure, job_records, jobs, recovery, runner, transfer
from rbox.remote import Remote

JOB = "a" * 32
NEXT = "b" * 32


class RecoverySafetyTests(test_core.unittest.TestCase):
    setUp = test_core.CoreTests.setUp

    def recorded(self) -> Remote:
        remote = Remote(self.box)
        remote.peer = self.peers[0]
        remote.state.contact(remote.peer)
        remote.state.ensured(ensure.stamp(self.box))
        job_records.remember_job(remote, JOB)
        return remote

    def observe(self, remote: Remote, reader: Mock, state: str = "lost") -> tuple[int, Mock, Mock]:
        changed = replace(self.peers[0], identity=("changed", "nodekey:changed"))
        with patch.object(recovery, "status", return_value=[changed]), patch.object(
                recovery, "original_state", return_value=state) as probe, patch.object(
                transfer, "sync", return_value="~/tree") as sync, patch.object(
                jobs, "start", return_value=NEXT) as start, contextlib.redirect_stderr(io.StringIO()):
            code = recovery.observe(remote, JOB, 10, reader)
        probe.assert_called_once()
        return code, sync, start

    def test_identity_rotation_with_live_job_never_replays(self) -> None:
        remote = self.recorded()
        code, sync, start = self.observe(remote, Mock(side_effect=[RuntimeError("changed"), 7]), "running")
        self.assertEqual(code, 7)
        sync.assert_not_called()
        start.assert_not_called()

    def test_real_reader_probes_rotated_identity_without_ensuring_live_job(self) -> None:
        remote = self.recorded()
        changed = replace(self.peers[0], identity=("changed", "nodekey:changed"))
        commands: list[str] = []
        def run(argv: list[str], **kwargs: object) -> runner.Result:
            commands.append(argv[-1])
            if argv[-1] == "--help":
                return runner.Result(0)
            if "echo uncertain" in argv[-1]:
                return runner.Result(0, b"running\n")
            return runner.Result(0, b"7\n")
        with patch("rbox.remote.status", return_value=[changed]), patch.object(
                recovery, "status", return_value=[changed]), patch.object(runner, "run", side_effect=run):
            with patch.object(ensure, "ensure") as heal, patch.object(jobs, "start") as start:
                with contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(jobs.wait(remote, JOB, 10), 7)
        self.assertTrue(any("echo uncertain" in command for command in commands))
        heal.assert_not_called()
        start.assert_not_called()

    def test_acknowledged_launch_returns_id_when_recording_fails(self) -> None:
        remote = self.recorded()
        for failure in (OSError("read-only state"), KeyError("head"), RuntimeError("record failed")):
            with self.subTest(error=type(failure).__name__), patch.object(jobs, "require", return_value="stamp"):
                with patch.object(remote, "execute", return_value=runner.Result(0, NEXT.encode())), patch.object(
                        jobs.uuid, "uuid4") as identifier, patch.object(job_records, "remember_job", side_effect=failure):
                    identifier.return_value.hex = NEXT
                    with contextlib.redirect_stderr(io.StringIO()) as warning:
                        self.assertEqual(jobs.start(remote, ["true"]), NEXT)
                self.assertIn("is running", warning.getvalue())
                self.assertIn(NEXT, warning.getvalue())

    def test_value_error_during_original_discovery_is_infrastructure(self) -> None:
        remote = self.recorded()
        code, sync, start = self.observe(remote, Mock(side_effect=ValueError("no matching peer")))
        self.assertEqual(code, 76)
        sync.assert_not_called()
        start.assert_not_called()

    def test_existing_job_without_live_pid_is_never_confirmed_lost(self) -> None:
        remote = self.recorded()
        with patch.object(remote, "execute", return_value=runner.Result(0, b"uncertain\n")) as execute:
            with self.assertRaisesRegex(RuntimeError, "cannot confirm loss"):
                recovery.original_state(remote, JOB)
        self.assertIn("[ ! -d", execute.call_args.args[0])

    def test_lost_job_returns_76_and_never_syncs_ensures_or_launches(self) -> None:
        remote = self.recorded()
        reader = Mock(side_effect=RuntimeError("changed"))
        changed = replace(self.peers[0], identity=("changed", "nodekey:changed"))
        with patch.object(recovery, "status", return_value=[changed]), patch.object(
                recovery, "original_state", return_value="lost"), patch.object(
                transfer, "sync") as sync, patch.object(jobs, "start") as start:
            with patch.object(ensure, "ensure") as heal, contextlib.redirect_stderr(io.StringIO()) as output:
                self.assertEqual(recovery.observe(remote, JOB, 10, reader), 76)
        reader.assert_called_once_with(remote, JOB, 10)
        sync.assert_not_called()
        start.assert_not_called()
        heal.assert_not_called()
        self.assertIn("box lost mid-job; job state unknown or lost; NOT rerun — "
                      "re-run the command if it is safe to repeat", output.getvalue())

    def test_unreadable_or_uncertain_original_returns_76_without_ensure(self) -> None:
        remote = self.recorded()
        changed = replace(self.peers[0], identity=("changed", "nodekey:changed"))
        for result in (runner.Result(1, stderr=b"Permission denied"),
                       runner.Result(0, b"uncertain\n"), runner.Result(0, b"bad\n")):
            with self.subTest(result=result), patch.object(recovery, "status", return_value=[changed]):
                with patch.object(Remote, "execute", return_value=result) as execute, patch.object(
                        ensure, "ensure") as heal, patch.object(jobs, "start") as start:
                    with contextlib.redirect_stderr(io.StringIO()) as output:
                        self.assertEqual(recovery.observe(remote, JOB, 10,
                                         Mock(side_effect=RuntimeError("offline"))), 76)
            self.assertTrue(execute.call_args.args[0].startswith("if [ ! -d"))
            heal.assert_not_called()
            start.assert_not_called()
            self.assertIn("job state unknown or lost; NOT rerun", output.getvalue())

    def test_log_reads_only_original_job(self) -> None:
        remote = self.recorded()
        with patch.object(remote, "execute", return_value=runner.Result(0, b"original log\n")) as execute:
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(jobs.log(remote, JOB), 0)
        self.assertIn(JOB, execute.call_args.args[0])
        self.assertEqual(remote.expected_identity, self.peers[0].identity)
        self.assertEqual(output.getvalue(), "original log\n")

    def test_cli_wait_returns_76_for_lost_original_job(self) -> None:
        from rbox import cli
        self.recorded()
        changed = replace(self.peers[0], identity=("changed", "nodekey:changed"))
        with patch.object(Remote, "execute", side_effect=RuntimeError("offline")), patch.object(
                recovery, "status", return_value=[changed]), patch.object(
                recovery, "original_state", return_value="lost"), patch.object(jobs, "start") as start:
            with contextlib.redirect_stderr(io.StringIO()) as output:
                self.assertEqual(cli.main(["wait", "box-a", JOB]), 76)
        start.assert_not_called()
        self.assertIn("NOT rerun", output.getvalue())
