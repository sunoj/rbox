# Generated queue and worker scripts exercised through the runner on fake homes.
# Uses clean_support adapters and a record stub; no SSH or end-to-end execution.
from shell_support import run_script
import fcntl
import shutil
from unittest.mock import patch

from clean_support import CleanFixture
from rbox import jobs, runner, scheduling

RECORD_STUB = 'rbox_record() { printf "%s\\n" "$*" >> "$HOME/events"; }\n'


class QueueScriptTests(CleanFixture):
    def acquire(self) -> str:
        with patch.object(scheduling, "record_tool", return_value=RECORD_STUB):
            return scheduling.acquire(0, "a" * 32, "demo")

    def test_waiter_registration_precedes_acquisition_and_exit_removes_holder(self) -> None:
        script = 'set -e\nexec 9>"$HOME/.rbox/lock"\n' + self.acquire()
        result = run_script(script, env=self.env)
        self.assertEqual(result.code, 0, result.stderr)
        events = (self.home / "events").read_text().splitlines()
        self.assertTrue(events[0].startswith("register waiter " + "a" * 32 + " demo "))
        self.assertTrue(events[1].startswith("register holder " + "a" * 32 + " demo "))
        self.assertEqual(events[2], "dequeue " + "a" * 32)
        self.assertEqual(events[3], "remove " + "a" * 32)

    def test_timed_out_waiter_is_removed_and_never_becomes_holder(self) -> None:
        script = 'set -e\nexec 9>"$HOME/.rbox/lock"\n' + self.acquire()
        with (self.root / "lock").open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = run_script(script, env=self.env)
        self.assertEqual(result.code, 75)
        events = (self.home / "events").read_text().splitlines()
        self.assertEqual(len(events), 3)
        self.assertEqual(events[1], "lock-holder")
        self.assertEqual(events[-1], "remove " + "a" * 32)

    def worker(self, command: list[str], directory: str) -> tuple[runner.Result, str]:
        job = self.job(1)
        executable = shutil.which("mv")
        assert executable is not None
        (self.bin / "mv").symlink_to(executable)
        with patch.object(scheduling, "record_tool", return_value=RECORD_STUB):
            script = jobs.worker(job.name, directory, command, repo="demo")
        result = run_script(script, env=self.env)
        return result, (job / "exit").read_text().strip()

    def test_worker_preserves_literal_argv_and_reports_success_after_completion(self) -> None:
        values = ["a b", "$(touch escaped)", "; false", "'quoted'"]
        result, code = self.worker(["printf", "%s\\n", *values], str(self.home))
        self.assertEqual(result.code, 0, result.stderr)
        self.assertEqual(result.stdout.decode().splitlines(), values)
        self.assertEqual(code, "0")
        self.assertFalse((self.home / "escaped").exists())
        self.assertIn("finish " + f"{1:032x}" + " demo 0", (self.home / "events").read_text())

    def test_worker_keeps_nonzero_exit_and_chdir_failure_status(self) -> None:
        result, code = self.worker(["/bin/bash", "-c", "exit 17"], str(self.home))
        self.assertEqual((result.code, code), (17, "17"))

    def test_worker_skips_source_touch_outside_git_checkout(self) -> None:
        self.tool("git", "exit 128\n")
        self.tool("xargs", "exit 99\n")
        self.tool("touch", "exit 99\n")
        result, code = self.worker(["printf", "user command ran"], str(self.home))
        self.assertEqual((result.code, code), (0, "0"), result.stderr)
        self.assertEqual(result.stdout, b"user command ran")

    def test_missing_working_directory_still_publishes_exit(self) -> None:
        result, code = self.worker(["true"], str(self.home / "missing directory"))
        self.assertEqual((result.code, code), (1, "1"))
