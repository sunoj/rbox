# Hermetic regressions for legacy signal completion, launch handoff and metadata retention.
# Runs generated Bash and stdlib scheduling helpers against isolated fixture directories.
import contextlib
import errno
import io
import os
import shlex
import tempfile
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from rbox import config, exec_result, job_cancel, jobs, runner, scheduling
from rbox.scheduling import cancellation, records
from shell_support import run_script

KEY = "a" * 32


class CancelRegressions(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.home = Path(self.temporary.name)
        self.root = self.home / ".rbox"
        self.job = self.root / "jobs" / KEY
        self.job.mkdir(parents=True)
        (self.job / "client").write_text("box-a\n")

    def test_repeated_term_at_completion_entry_never_aborts_publication(self) -> None:
        for code in (23, 143):
            with self.subTest(code=code):
                (self.job / "state").unlink(missing_ok=True)
                (self.job / "cancel").touch()
                source = jobs.worker(KEY, "~", ["true"], repo="demo")
                traps = source[source.index("rbox_cancel_signal=0"):source.index('rbox_record identity')]
                completion = scheduling.completion(KEY, "demo").replace(
                    "complete_job() {\n", "complete_job() {\n    kill -TERM $$\n    kill -TERM $$\n")
                script = f"job={shlex.quote(str(self.job))}\n" + traps
                script += ('rbox_stop_command() { touch "$job/drained"; }\n'
                           'rbox_close_leases() { test -f "$job/drained"; }\n'
                           'rbox_record() { touch "$job/finished"; }\n')
                result = run_script(script + completion + f"\nexit {code}\n")
                self.assertEqual(result.code, code, result.stderr)
                self.assertEqual((self.job / "exit").read_text(), f"{code}\n")
                self.assertTrue((self.job / "finished").exists())
                self.assertEqual((self.job / "state").exists(), code == 143)

    def test_worker_consumes_request_before_command_and_publishes_pid_atomically(self) -> None:
        (self.job / "cancel").touch()
        source = jobs.worker(KEY, "~", ["touch", str(self.home / "unexpected")], repo="demo")
        source = source.replace(scheduling.record_tool(), 'rbox_record() { :; }\n')
        result = run_script(source, env=dict(os.environ, HOME=str(self.home)))
        self.assertEqual(result.code, 143, result.stderr)
        self.assertFalse((self.home / "unexpected").exists())
        self.assertTrue((self.job / "pid").read_text().strip().isdigit())
        self.assertFalse((self.job / "pid.tmp").exists())
        self.assertIn('mv "$job/pid.tmp" "$job/pid"', source)
        self.assertEqual((self.job / "state").read_text(), "cancelled\n")

    def test_acquire_unsets_wait_job_before_sync_and_agent_commands(self) -> None:
        source = scheduling.acquire(1, KEY, "demo")
        self.assertIn('rbox_slot=$(python3 -c ', source)
        self.assertNotIn('rbox_waiter=$!', source)
        self.assertIn("unset RBOX_WAIT_JOB", source)
        self.assertGreater(source.index("unset RBOX_WAIT_JOB"), source.index("export RBOX_WAIT_JOB="))

    def test_request_without_pid_is_recorded(self) -> None:
        with patch.object(cancellation, "terminate") as terminate:
            self.assertIsNone(cancellation.request(self.root, KEY, "box-a"))
        self.assertTrue((self.job / "cancel").is_file())
        terminate.assert_not_called()

    def test_unknown_and_unavailable_pidfd_have_no_traceback_or_signal(self) -> None:
        for unknown in (True, False):
            with self.subTest(unknown=unknown):
                key = "b" * 32 if unknown else KEY
                (self.job / "pid").write_text("42\n")
                (self.job / "identity").write_text("start\n")
                with patch.object(cancellation.Path, "home", return_value=self.home), \
                        patch.object(cancellation.os, "pidfd_open", create=True,
                                     side_effect=OSError(errno.ENOSYS, "pidfd unavailable")), \
                        patch.object(cancellation.signal, "pidfd_send_signal", create=True) as send, \
                        contextlib.redirect_stderr(io.StringIO()) as output:
                    self.assertEqual(cancellation.cancel_main(key, "box-a", 1), 1)
                self.assertIn("Unknown job" if unknown else "pidfd unavailable", output.getvalue())
                self.assertNotIn("Traceback", output.getvalue())
                send.assert_not_called()

    def test_queued_launch_maps_79_to_cancelled_result(self) -> None:
        remote = Mock(box=config.Box(config.BoxName("box-a")))
        remote.execute.return_value = runner.Result(79)
        outcome = exec_result.Outcome()
        token = exec_result.CURRENT.set(outcome)
        self.addCleanup(exec_result.CURRENT.reset, token)
        with patch.object(jobs, "require", return_value="fixture"), \
                patch.object(jobs.uuid, "uuid4") as identifier:
            identifier.return_value.hex = KEY
            with self.assertRaisesRegex(jobs.JobCancelled, f"job {KEY} cancelled before start"):
                jobs.start(remote, ["true"], repo="demo")
        self.assertEqual((outcome.phase, outcome.reason, outcome.job), ("cancelled", "cancelled", KEY))
        source = remote.execute.call_args.kwargs["data"].decode()
        self.assertLess(source.index("trap ':' TERM INT"), source.index('nohup env -i'))
        self.assertNotIn("cancel-locks/", source)


    def test_admission_is_streamed_without_a_large_bash_argument_or_placeholder(self) -> None:
        remote = Mock(box=config.Box(config.BoxName("box-a")))
        source = jobs.launch_script(remote, KEY, "demo", "fixture", "", "~", 1, 1)
        self.assertIn("rbox_run /bin/bash <<'RBOX_", source)
        self.assertNotIn("rbox_run /bin/bash -c", source)
        self.assertLess(source.index("disk_free()"), source.index('mkdir -p "$HOME/.rbox/jobs"'))
