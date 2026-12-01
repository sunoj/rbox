# Shared reclamation triggers, CLI scopes and completion shell against fake homes.
# Uses clean_support Linux adapters and callback stubs; no installation or host access.
from shell_support import run_script
import contextlib
import fcntl
import io
import os
import shutil
from dataclasses import replace
from unittest.mock import patch

from clean_support import CleanFixture
from rbox import clean, cli, config, jobs, runner, scheduling
from rbox.clean import reclamation, timer
from rbox.scheduling import records
from rbox.tasks import agent
from rbox.tasks.model import Record, Spec


class GcScriptTests(CleanFixture):
    def run_script(self, source: str) -> runner.Result:
        return run_script(source, env=self.env)

    def test_unscoped_cli_safe_and_cache_cover_all_repositories(self) -> None:
        for level in ("safe", "cache"):
            for name in ("demo", "other"):
                self.directory(f"work/{name}/old", checkout=True)
                if level == "cache":
                    self.directory(f"target/{name}")
            with patch.object(cli, "load", return_value=[config.parse_box({"name": "box-a"})]), \
                 patch.object(clean, "run", return_value=0) as run:
                self.assertEqual(cli.main(["clean", "box-a", "--level", level]), 0)
            self.assertIsNone(run.call_args.kwargs["repo"])
            result = self.execute(level=level)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse((self.root / "work/demo/old").exists())
            self.assertFalse((self.root / "work/other/old").exists())
            if level == "cache":
                self.assertFalse((self.root / "target/demo").exists())
                self.assertFalse((self.root / "target/other").exists())

    def test_expired_only_preserves_jobs_checkouts_and_pressure_targets_with_dry_run(self) -> None:
        job = self.job(1, exited=True)
        checkout = self.directory("work/demo/old", checkout=True)
        expired = self.directory("target/demo")
        fresh = self.directory("target/other")
        self.age(fresh, int(self.old + 10 * 86400))
        before = self.snapshot()
        result = self.run_script(clean.script("box-a", expired=True, dry_run=True))
        self.assertEqual(result.code, 0, result.stderr)
        self.assertIn(b"expired", result.stdout)
        self.assertEqual(self.snapshot(), before)
        result = self.run_script(clean.script("box-a", expired=True))
        self.assertEqual(result.code, 0, result.stderr)
        self.assertFalse(expired.exists())
        self.assertTrue(job.exists() and checkout.exists() and fresh.exists())

    def test_expired_cli_routes_and_conflicting_options_fail_before_transport(self) -> None:
        box = config.parse_box({"name": "box-a"})
        with patch.object(cli, "load", return_value=[box]), patch.object(clean, "run", return_value=0) as run:
            self.assertEqual(cli.main(["clean", "box-a", "--expired", "--dry-run"]), 0)
        self.assertTrue(run.call_args.kwargs["expired"])
        self.assertTrue(run.call_args.kwargs["dry_run"])
        for options in ({"repo": "demo"}, {"level": "cache"}, {"targets": ["demo"]}):
            with self.assertRaises(ValueError):
                clean.script("box-a", expired=True, **options)

    def test_admission_expires_other_repo_at_healthy_floor_and_preserves_current_repo(self) -> None:
        protected = self.directory("target/demo")
        stale = self.directory("target/other")
        box = replace(config.parse_box({"name": "box-a"}), min_free_gib=0)
        result = self.run_script('set -eu\nexec 9>"$HOME/.rbox/lock"\n' +
                                 scheduling.admission(box, "demo", "~/current"))
        self.assertEqual(result.code, 0, result.stderr)
        self.assertFalse(stale.exists())
        self.assertTrue(protected.exists())
        self.assertIn(b", expired)", result.stderr)

    def test_busy_timer_skips_both_locks_successfully_without_removal(self) -> None:
        self.directory("target/demo")
        source = reclamation.script("box-a", 0, skip_busy=True, lock_timeout=0)
        before = self.snapshot()
        for path in (self.root, self.root / "lock"):
            descriptor = os.open(path, os.O_RDONLY)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                result = self.run_script(source)
            finally:
                os.close(descriptor)
            self.assertEqual(result.code, 0, result.stderr)
            self.assertEqual(self.snapshot(), before)

    def test_live_or_uncertain_jobs_protect_expiry_and_pressure(self) -> None:
        target = self.directory("target/demo")
        job = self.job(1, pid=str(os.getpid()))
        (job / "directory").write_text(str(self.home / "custom"))
        (job / "repo").write_text("demo")
        source = reclamation.script("box-a", 0)
        self.assertEqual(self.run_script(source).code, 0)
        self.assertTrue(target.exists())
        (job / "repo").unlink()
        self.assertEqual(self.run_script(source).code, 0)
        self.assertTrue(target.exists())
        (job / "repo").write_text("demo")
        (job / "pid").write_text("uncertain")
        (job / "directory").unlink()
        (job / "repo").unlink()
        self.assertEqual(self.run_script(source).code, 0)
        self.assertTrue(target.exists())

    def test_legacy_job_workers_remove_tmp_before_exit_record_on_success_and_failure(self) -> None:
        executable = shutil.which("mv")
        assert executable is not None
        (self.bin / "mv").symlink_to(executable)
        self.tool("git", "exit 128\n")
        for number, code in enumerate((0, 17, 143, 1), start=1):
            job = self.job(number)
            if code == 1:
                (job / "pid").mkdir()
            source = jobs.worker(job.name, str(self.home), ["/bin/bash", "-c", f"exit {code}"],
                                 repo="demo", cache_ttl=3600)
            result = self.run_script(source)
            self.assertEqual(result.code, code, result.stderr)
            self.assertFalse((job / "tmp").exists())
            self.assertEqual((job / "exit").read_text().strip(), str(code))
            self.assertTrue((job / "log").exists() and (job / "pid").exists())
            self.assertGreater(records.read(self.root / "warm/demo")["expires"], self.old)

    def test_durable_task_shell_removes_tmp_before_terminal_callback_on_any_exit(self) -> None:
        for name in ("mkdir", "env", "od"):
            executable = shutil.which(name)
            assert executable is not None
            (self.bin / name).symlink_to(executable)
        (self.root / "stamp").write_text("c" * 64)
        for number, code in enumerate((0, 17, 1), start=1):
            job = self.job(number)
            if code == 1:
                (job / "pid").mkdir()
            spec = Spec(job.name, "box-a", "builder", "demo", "b" * 40,
                        ("/bin/bash", "-c", f"exit {code}"), (), 1, "c" * 64, 0, 1024,
                        cache_ttl=7200)
            record = Record(spec, "d" * 64, "PREPARING", token="attempt")
            with patch.object(agent, "callback", side_effect=lambda action, rec: "task_callback " + action), \
                 patch.object(agent.transfer, "apply_payload", return_value='cd "$HOME"\n'), \
                 patch.object(scheduling, "maintenance", return_value=""), \
                 patch.object(scheduling, "admission", return_value=""):
                source = agent.script(record)
            callback = '''task_callback() {
    if [[ "$1" == finish ]]; then
        test ! -e "$job/tmp" || exit 99
        printf '%s\\n' "$2" > "$job/exit"
    fi
}
'''
            result = self.run_script(callback + source)
            self.assertEqual(result.code, code, result.stderr)
            self.assertFalse((job / "tmp").exists())
            self.assertEqual((job / "exit").read_text().strip(), str(code))
            self.assertTrue((job / "log").exists())

    def test_shell_generation_parses_with_bash_n(self) -> None:
        box = config.parse_box({"name": "box-a", "min_free_gib": 3})
        for source in (reclamation.script("box-a", 3 * 1024 ** 2),
                       clean.script("box-a", expired=True), timer.worker(box),
                       timer.install(box).decode(), agent.script(Record(
                           Spec("a" * 32, "box-a", "builder", "demo", "b" * 40,
                                ("true",), (), 1, "c" * 64, 0, 1024), "d" * 64, "PREPARING"))):
            result = runner.run(["/bin/bash", "-n"], data=source.encode(), env=self.env)
            self.assertEqual(result.code, 0, result.stderr)

    def test_durable_preparation_record_allows_admission_to_reclaim_other_repos(self) -> None:
        for name in ("mkdir", "env", "od"):
            executable = shutil.which(name)
            assert executable is not None
            (self.bin / name).symlink_to(executable)
        job = self.job(1)
        protected = self.directory("target/demo")
        stale = self.directory("target/other")
        (self.root / "stamp").write_text("c" * 64)
        spec = Spec(job.name, "box-a", "builder", "demo", "b" * 40,
                    ("true",), (), 1, "c" * 64, 0, 1024 ** 3)
        record = Record(spec, "d" * 64, "PREPARING", token="attempt")
        with patch.object(agent, "callback", return_value="true"), \
             patch.object(agent.transfer, "apply_payload", return_value='cd "$HOME"\n'), \
             patch.object(scheduling, "maintenance", return_value=""):
            source = agent.script(record)
        result = self.run_script(source)
        self.assertEqual(result.code, 0, result.stderr)
        self.assertTrue(protected.exists())
        self.assertFalse(stale.exists())
        self.assertIn(b", expired)", result.stderr)
        self.assertFalse((job / "tmp").exists())
