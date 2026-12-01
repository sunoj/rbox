# Typed synchronous exec outcomes exercised through the substituted transport runner.
# Uses hermetic configuration and protocol responses; no remote commands are executed.
import contextlib
import io
import json
import itertools
from pathlib import Path
import unittest
from unittest.mock import patch

from rbox import cli, exec_result, jobs, runner, transfer
from rbox.remote import Remote
import test_core

JOB = "a" * 32


class ExecResultTests(unittest.TestCase):
    setUp = test_core.CoreTests.setUp

    def invoke(self, responses: list[object], *, sync_error: Exception | None = None,
               timeout: bool = False, destination: str | None = None,
               real_sync: bool = False, box_lost: bool = False) -> tuple[int, dict, str]:
        path = self.root / "outcome.json"
        path.write_text(json.dumps(dict(version=1, phase="not_started", reason="lock_timeout",
                                        job=None, command_exit=None, detail="previous run")))
        with contextlib.ExitStack() as stack:
            if not real_sync:
                stack.enter_context(patch.object(transfer, "sync", side_effect=sync_error,
                                                return_value="~/tree"))
            stack.enter_context(patch.object(jobs, "require", return_value="stamp"))
            stack.enter_context(patch("rbox.scheduling.repo_key", return_value="demo"))
            identifier = stack.enter_context(patch.object(jobs.uuid, "uuid4"))
            identifier.return_value.hex = JOB
            stack.enter_context(patch.object(Remote, "prepare", return_value=["ssh", "box-a"]))
            stack.enter_context(patch.object(runner, "run", side_effect=responses))
            if box_lost:
                from rbox.job_records import Plan
                stack.enter_context(patch("rbox.recovery.load", return_value=Plan("box-a", ("id", "key"))))
                stack.enter_context(patch("rbox.recovery.lost", return_value=True))
                stack.enter_context(patch("rbox.recovery.reconnect", return_value=self.peers[0]))
                stack.enter_context(patch("rbox.recovery.original_state", return_value="lost"))
            else:
                stack.enter_context(patch("rbox.recovery.load", return_value=None))
            if timeout:
                stack.enter_context(patch.object(jobs.time, "monotonic", side_effect=itertools.count(0, 5)))
            errors = stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            code = cli.main(["exec", "box-a", str(self.root), "--timeout", "5",
                             "--lock-timeout", "1", "--result-file", destination or str(path),
                             "--", "true"])
        return code, json.loads(path.read_text()), errors.getvalue()

    def assert_outcome(self, value: dict, phase: str, reason: str,
                       job: str | None = None, code: int | None = None) -> None:
        self.assertEqual(value, dict(version=1, phase=phase, reason=reason, job=job,
                                     command_exit=code, detail=value["detail"]))
        self.assertNotIn("\n", value["detail"])

    def test_completion_codes_are_command_results_even_when_reserved(self) -> None:
        for status in (0, 75, 69, 124, 76):
            with self.subTest(status=status):
                code, result, _ = self.invoke([runner.Result(0, JOB.encode()),
                                               runner.Result(0, f"{status}\n".encode())])
                self.assertEqual(code, status)
                self.assert_outcome(result, "completed", "completed", JOB, status)

    def test_lock_timeout_before_start(self) -> None:
        code, result, _ = self.invoke([], sync_error=jobs.LockTimeout("lock\nholder"))
        self.assertEqual(code, 75)
        self.assert_outcome(result, "not_started", "lock_timeout")

    def test_sync_failure(self) -> None:
        code, result, _ = self.invoke([runner.Result(1, stderr=b"git sync input failed")], real_sync=True)
        self.assertEqual(code, 1)
        self.assert_outcome(result, "not_started", "sync_failed")

    def test_follow_timeout(self) -> None:
        code, result, _ = self.invoke([runner.Result(0, JOB.encode())], timeout=True)
        self.assertEqual(code, 124)
        self.assert_outcome(result, "timed_out", "follow_timeout", JOB)

    def test_transport_loss_after_start(self) -> None:
        code, result, _ = self.invoke([runner.Result(0, JOB.encode()), runner.Result(255)])
        self.assertEqual(code, 1)
        self.assert_outcome(result, "unknown", "transport_lost", JOB)

    def test_missing_acknowledgement_and_launch_transport_loss_are_unknown(self) -> None:
        for response in (runner.Result(0), runner.Result(255), OSError("connection lost")):
            with self.subTest(response=response):
                code, result, _ = self.invoke([response])
                self.assertEqual(code, 1)
                self.assert_outcome(result, "unknown", "transport_lost")

    def test_explicit_launch_refusals(self) -> None:
        for response, code, reason in (
            (runner.Result(75, stderr=b"Box lock not acquired within 1 s\n"), 75, "lock_timeout"),
            (runner.Result(69, stderr=b"disk full"), 69, "disk_refused"),
            (runner.Result(1, stderr=b"refused"), 1, "launch_error"),
        ):
            with self.subTest(reason=reason):
                actual, result, _ = self.invoke([response])
                self.assertEqual(actual, code)
                self.assert_outcome(result, "not_started", reason)

    def test_interrupt_and_unexpected_error_after_start(self) -> None:
        code, result, _ = self.invoke([runner.Result(0, JOB.encode()), KeyboardInterrupt()])
        self.assertEqual(code, 130)
        self.assert_outcome(result, "unknown", "interrupted", JOB)
        code, result, _ = self.invoke([runner.Result(0, JOB.encode()), runner.Result(0, b"bad\n")])
        self.assertEqual(code, 1)
        self.assert_outcome(result, "unknown", "internal_error", JOB)
        with self.assertRaises(TypeError):
            self.invoke([runner.Result(0, JOB.encode()), TypeError("unexpected")])
        result = json.loads((self.root / "outcome.json").read_text())
        self.assert_outcome(result, "unknown", "internal_error", JOB)

    def test_write_failure_keeps_command_exit(self) -> None:
        replace = exec_result.os.replace
        calls = 0

        def fail_final(source: str, destination: Path) -> None:
            nonlocal calls
            calls += 1
            if calls == 2:
                raise PermissionError("final replacement refused")
            replace(source, destination)

        with patch.object(exec_result.os, "replace", side_effect=fail_final):
            code, result, errors = self.invoke([runner.Result(0, JOB.encode()), runner.Result(0, b"75\n")])
        self.assertEqual(code, 75)
        self.assert_outcome(result, "unknown", "interrupted")
        self.assertIn("cannot write result file", errors)
        self.assertEqual(list(self.root.glob(".rbox-result-*")), [])

    def test_atomic_replace_uses_same_directory(self) -> None:
        path = self.root / "result"
        path.write_text("old")
        with patch.object(exec_result.os, "replace", wraps=exec_result.os.replace) as replace:
            exec_result.write(str(path), exec_result.Outcome())
        self.assertEqual(str(self.root), str(Path(replace.call_args.args[0]).parent))
        self.assertEqual(json.loads(path.read_text())["version"], 1)

    def test_box_loss_recovery_is_unknown(self) -> None:
        code, result, _ = self.invoke([runner.Result(0, JOB.encode()), runner.Result(255)], box_lost=True)
        self.assertEqual(code, 76)
        self.assert_outcome(result, "unknown", "box_lost", JOB)

    def test_offline_before_launch(self) -> None:
        with patch.object(Remote, "prepare", side_effect=RuntimeError("box-a: offline")):
            with exec_result.session(str(self.root / "offline.json")):
                exec_result.mark("not_started", "launch_error")
                try:
                    Remote(self.box).execute("true")
                except RuntimeError as error:
                    exec_result.failure(error)
        result = json.loads((self.root / "offline.json").read_text())
        self.assert_outcome(result, "not_started", "offline")

    def test_ensure_and_stamp_reasons_survive_outer_preparation_error(self) -> None:
        for reason in ("ensure_failed", "stamp_mismatch"):
            with self.subTest(reason=reason), exec_result.session(str(self.root / "preflight.json")):
                exec_result.mark("not_started", "launch_error")
                try:
                    with exec_result.reason_on_error("offline"):
                        with exec_result.reason_on_error(reason):
                            raise RuntimeError("preflight failed")
                except RuntimeError as error:
                    exec_result.failure(error)
            result = json.loads((self.root / "preflight.json").read_text())
            self.assert_outcome(result, "not_started", reason)

    def test_failure_after_launch_boundary_is_unknown(self) -> None:
        code, result, _ = self.invoke([runner.Result(1, b"rbox-launch-starting\n", b"launch interrupted")])
        self.assertEqual(code, 1)
        self.assert_outcome(result, "unknown", "transport_lost")

    def test_launch_marker_preserves_commands_containing_nohup(self) -> None:
        with exec_result.session(str(self.root / "launch.json")), patch.object(
            jobs, "require", return_value="stamp"
        ), patch.object(jobs.uuid, "uuid4") as identifier, patch.object(
            Remote, "prepare", return_value=["ssh", "box-a"]
        ), patch.object(runner, "run", return_value=runner.Result(0, JOB.encode())) as run:
            identifier.return_value.hex = JOB
            jobs.start(Remote(self.box), ["nohup", "env", "-i", "true"])
        script = run.call_args.kwargs["data"].decode()
        self.assertIn("rbox_run nohup env -i true", script)
        self.assertIn("printf 'rbox-launch-starting\\n'\nnohup env -i ", script)

    def test_local_sync_io_error_is_not_classified_as_an_offline_box(self) -> None:
        code, result, _ = self.invoke([FileNotFoundError("local input missing")], real_sync=True)
        self.assertEqual(code, 1)
        self.assert_outcome(result, "not_started", "sync_failed")

    def test_stdout_broken_pipe_after_start_keeps_unknown_job(self) -> None:
        errors, output = io.StringIO(), io.StringIO()
        with patch.object(output, "write", side_effect=BrokenPipeError("closed pipe")), patch.object(
            io, "StringIO", side_effect=[errors, output]
        ):
            code, result, _ = self.invoke([runner.Result(0, JOB.encode()),
                                           runner.Result(0, b"\npartial log\n")])
        self.assertEqual(code, 1)
        self.assert_outcome(result, "unknown", "internal_error", JOB)

    def test_provisional_outcome_replaces_previous_run_before_work(self) -> None:
        path = self.root / "result.json"
        path.write_text('{"phase":"not_started","reason":"lock_timeout"}')
        with exec_result.session(str(path)):
            self.assertEqual(json.loads(path.read_text())["phase"], "unknown")
            self.assert_outcome(json.loads(path.read_text()), "unknown", "interrupted")

    def test_provisional_write_failure_prevents_remote_work(self) -> None:
        with patch.object(exec_result.tempfile, "NamedTemporaryFile", side_effect=PermissionError(
            "parent is unwritable"
        )), patch.object(transfer, "sync") as sync, patch.object(runner, "run") as run, \
                patch.object(jobs, "start", side_effect=RuntimeError("launch must not run")) as start, \
                contextlib.redirect_stderr(io.StringIO()) as errors:
            code = cli.main(["exec", "box-a", str(self.root), "--result-file",
                             str(self.root / "result.json"), "--", "true"])
        self.assertEqual(code, 1)
        sync.assert_not_called()
        start.assert_not_called()
        run.assert_not_called()
        self.assertFalse((self.root / "result.json").exists())
        self.assertIn("cannot write result file", errors.getvalue())

    def test_result_file_preserves_existing_mode_or_defaults_to_0644(self) -> None:
        path = self.root / "result.json"
        for mode in (None, 0o640, 0o664):
            with self.subTest(mode=mode):
                if mode is not None:
                    path.chmod(mode)
                with exec_result.session(str(path)):
                    self.assertEqual(path.stat().st_mode & 0o777, mode or 0o644)
                self.assertEqual(path.stat().st_mode & 0o777, mode or 0o644)

    def test_launch_preparation_ensure_failure_is_not_started(self) -> None:
        remote = Remote(self.box)

        def prepare(*args: object, **kwargs: object) -> list[str]:
            if not remote.automatic_ensure:
                remote.heal()
            return ["ssh", "box-a"]

        def ensure(*args: object, **kwargs: object) -> None:
            remote.execute("ensure", admin=True).check()

        path = self.root / "result.json"
        with exec_result.session(str(path)), patch.object(remote, "prepare", side_effect=prepare), \
                patch.object(remote, "check_automatic"), patch("rbox.ensure.ensure", side_effect=ensure), \
                patch.object(runner, "run", return_value=runner.Result(1, stderr=b"ensure failed")) as run:
            exec_result.mark("not_started", "launch_error")
            try:
                exec_result.launch(remote, "launch", 5)
            except RuntimeError as error:
                exec_result.failure(error)
            else:
                self.fail("ensure should fail before launch")
            run.assert_called_once()
            self.assertEqual(run.call_args.args[0][-1], "ensure")
        self.assert_outcome(json.loads(path.read_text()), "not_started", "ensure_failed")
