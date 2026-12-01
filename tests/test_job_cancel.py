# Hermetic legacy cancellation protocol, authorization and completion-race regressions.
# Uses fixture roots and mocked identities/signals; real process groups run in remote E2E.
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from rbox import commands, config, exec_result, job_cancel, jobs, runner
from rbox.scheduling import cancellation, records
from rbox import scheduling
from shell_support import run_script

KEY = "a" * 32


class CancelTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.job = self.root / "jobs" / KEY
        self.job.mkdir(parents=True)
        (self.job / "client").write_text("box-a\n")
        (self.job / "pid").write_text("42\n")
        (self.job / "identity").write_text("start\n")

    def test_other_client_and_unknown_owner_are_refused_without_request(self) -> None:
        for owner in ("box-b", None):
            if owner is None:
                (self.job / "client").unlink()
            else:
                (self.job / "client").write_text(owner)
            with contextlib.redirect_stderr(io.StringIO()) as output, \
                    patch.object(cancellation, "terminate") as terminate:
                self.assertEqual(cancellation.request(self.root, KEY, "box-a"), 77)
            self.assertIn(owner or "unknown", output.getvalue())
            self.assertIn("age", output.getvalue())
            terminate.assert_not_called()
            self.assertFalse((self.job / "cancel").exists())

    def test_legacy_running_job_without_client_stays_refused_with_live_holder(self) -> None:
        (self.job / "client").unlink()
        records.write(self.root, self.root / "holder",
                      {"job": KEY, "pid": 42, "identity": "start", "client_host": "box-a"})
        with patch.object(cancellation, "alive", side_effect=bool), \
                patch.object(cancellation, "terminate") as terminate, \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cancellation.request(self.root, KEY, "box-a"), 77)
        terminate.assert_not_called()
        self.assertFalse((self.job / "cancel").exists())

    def test_repeat_request_resends_term_and_preserves_first_request(self) -> None:
        with patch.object(cancellation, "terminate", return_value=True) as terminate:
            self.assertIsNone(cancellation.request(self.root, KEY, "box-a"))
            first = (self.job / "cancel").read_bytes()
            self.assertIsNone(cancellation.request(self.root, KEY, "box-a"))
        self.assertEqual(terminate.call_count, 2)
        terminate.assert_called_with(42, "start")
        self.assertEqual((self.job / "cancel").read_bytes(), first)

    def test_natural_finish_before_term_preserves_its_exit_on_repeated_cancel(self) -> None:
        def complete(pid: int, identity: str) -> bool:
            (self.job / "exit").write_text("23\n")
            return False
        with patch.object(cancellation, "terminate", side_effect=complete), \
                contextlib.redirect_stdout(io.StringIO()):
            cancellation.request(self.root, KEY, "box-a")
            self.assertEqual(cancellation.request(self.root, KEY, "box-a"), 23)
            self.assertEqual(cancellation.request(self.root, KEY, "box-b"), 23)
        self.assertFalse((self.job / "state").exists())
        self.assertEqual((self.job / "exit").read_text(), "23\n")

    def test_pid_identity_mismatch_never_signals_recycled_pid(self) -> None:
        with patch.object(cancellation.os, "pidfd_open", return_value=5, create=True), \
                patch.object(cancellation.os, "close"), \
                patch.object(cancellation, "identity", return_value="different"), \
                patch.object(cancellation.signal, "pidfd_send_signal", create=True) as send:
            self.assertFalse(cancellation.terminate(42, "start"))
        send.assert_not_called()

    def test_cancelled_wait_and_exec_result_are_distinct_from_exit_143(self) -> None:
        remote = unittest.mock.Mock()
        remote.execute.return_value = runner.Result(0, b"cancelled:box-a\n")
        with patch("rbox.recovery.observe", side_effect=lambda r, j, t, fn: fn(r, j, t)), \
                contextlib.redirect_stderr(io.StringIO()) as output:
            self.assertEqual(jobs.wait(remote, KEY, 1), 79)
        self.assertIn("cancelled by box-a", output.getvalue())
        result = exec_result.Outcome()
        token = exec_result.CURRENT.set(result)
        self.addCleanup(exec_result.CURRENT.reset, token)
        remote.execute.return_value = runner.Result(0, b"cancelled:box-a\nlast log\n")
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(jobs._follow(remote, KEY, 1), 79)
        self.assertEqual((result.phase, result.command_exit), ("cancelled", 143))

    def test_cancelled_finish_refreshes_expiry_without_duration_estimate(self) -> None:
        (self.job / "directory").write_text(str(self.root))
        (self.job / "state").write_text("cancelled\n")
        records.finish(self.root, KEY, "demo", 143)
        warm = json.loads((self.root / "warm/demo").read_text())
        self.assertGreater(warm["expires"], warm["finished"])
        self.assertNotIn("duration", warm)

    def test_cancelled_finish_preserves_an_existing_estimate(self) -> None:
        (self.job / "directory").write_text(str(self.root))
        records.write(self.root, self.root / "warm/demo", {"duration": 123, "expires": 1})
        (self.job / "state").write_text("cancelled\n")
        records.finish(self.root, KEY, "demo", 143)
        self.assertEqual(json.loads((self.root / "warm/demo").read_text())["duration"], 123)

    def test_completion_requires_term_trap_and_request_and_preserves_natural_code(self) -> None:
        import shlex
        for flagged, requested, code in ((1, True, 143), (0, True, 23), (1, True, 23), (1, False, 143)):
            with self.subTest(flagged=flagged, requested=requested):
                (self.job / "state").unlink(missing_ok=True)
                (self.job / "cancel").unlink(missing_ok=True)
                if requested:
                    (self.job / "cancel").touch()
                script = f'job={shlex.quote(str(self.job))}\nrbox_cancel_signal={flagged}\n'
                script += 'rbox_record() { :; }\nrbox_stop_command() { :; }\nrbox_close_leases() { :; }\n'
                script += scheduling.completion(KEY, "demo") + f'\nexit {code}\n'
                result = run_script(script)
                self.assertEqual(result.code, code, result.stderr)
                self.assertEqual((self.job / "exit").read_text(), f"{code}\n")
                self.assertEqual((self.job / "state").exists(), bool(flagged and requested and code == 143))

    def test_timeout_keeps_request_and_never_releases_leases(self) -> None:
        pending = self.root / ".rbox/jobs" / KEY
        pending.mkdir(parents=True)
        (pending / "cancel").touch()
        with patch.object(cancellation.Path, "home", return_value=self.root), \
                patch.object(cancellation, "request", return_value=None), \
                patch.object(cancellation.time, "monotonic", side_effect=[0, 2]), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cancellation.cancel_main(KEY, "box-a", 1), 75)
        self.assertIn("cancel requested", output.getvalue())

    def test_invalid_cancel_arguments_never_contact_remote(self) -> None:
        remote = unittest.mock.Mock()
        for key, timeout in (("bad", 1), (KEY, 0), (KEY, float("nan"))):
            with self.assertRaises(ValueError):
                job_cancel.cancel(remote, key, timeout)
        remote.execute.assert_not_called()

    def test_drain_continues_group_before_first_term(self) -> None:
        import signal
        child = unittest.mock.Mock(pid=42)
        with patch.object(commands, "signal_group") as send, \
                patch.object(commands.os, "killpg", side_effect=ProcessLookupError):
            commands.drain(child)
        self.assertEqual(send.call_args_list[:2],
                         [unittest.mock.call(42, signal.SIGCONT), unittest.mock.call(42, signal.SIGTERM)])

    def test_launch_publishes_client_before_worker_is_detached(self) -> None:
        remote = unittest.mock.Mock(box=config.Box(config.BoxName("box-a")))
        remote.execute.return_value = runner.Result(0, KEY.encode())
        with patch.object(jobs, "require", return_value="fixture"), \
                patch.object(jobs.uuid, "uuid4") as identifier, \
                patch.object(scheduling, "client_host", return_value="box-b"), \
                patch("rbox.job_records.remember_job"):
            identifier.return_value.hex = KEY
            jobs.start(remote, ["true"], repo="demo")
        source = remote.execute.call_args.kwargs["data"].decode()
        owner = f'printf \'%s\\n\' box-b > "$HOME/.rbox/jobs/{KEY}"/client'
        self.assertIn(owner, source)
        self.assertLess(source.index(owner), source.index("nohup env -i"))

    def test_log_reports_cancelled_without_changing_log_bytes_or_second_request(self) -> None:
        remote = unittest.mock.Mock()
        remote.execute.return_value = runner.Result(0, b"original log\n", b"cancelled by box-a\n")
        with patch("rbox.job_records.load", return_value=None), \
                contextlib.redirect_stdout(io.StringIO()) as output, \
                contextlib.redirect_stderr(io.StringIO()) as error:
            self.assertEqual(jobs.log(remote, KEY, 2), 0)
        remote.execute.assert_called_once()
        self.assertEqual(output.getvalue(), "original log\n")
        self.assertIn("cancelled by box-a", error.getvalue())
        self.assertIn("/state", remote.execute.call_args.args[0])
