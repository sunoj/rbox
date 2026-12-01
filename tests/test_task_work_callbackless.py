# Hermetic retention and pressure coverage for tasks without result callbacks.
# Uses generated cleanup scripts, temporary journals and existing task fixtures.
import fcntl
import time
from pathlib import Path
from unittest.mock import patch

from clean_support import CleanFixture
from rbox.clean import task_work
from rbox.tasks.store import Store
import test_task_work_clean
import test_task_work_pressure


class CallbacklessTests(CleanFixture):
    disk = test_task_work_pressure.TaskWorkPressureTests.disk
    run_reclamation = test_task_work_pressure.TaskWorkPressureTests.run_reclamation

    def task(self, number: int, state: str = "SUCCEEDED") -> Path:
        path = test_task_work_clean.TaskWorkCleanTests.task(self, number, state)
        directory = self.root / "inbox/objects" / path.name
        for name in ("callback.json", "result.json", "result-delivery.json"):
            (directory / name).unlink()
        return path

    def test_terminal_work_removed_with_log_and_journal_preserved(self) -> None:
        paths = [self.task(n, state) for n, state in
                 enumerate(("SUCCEEDED", "FAILED", "NOT_STARTED"), 1)]
        result = self.execute(repo="demo")
        self.assertEqual(result.returncode, 0, result.stderr)
        for path in paths:
            self.assertFalse(path.exists())
            self.assertEqual((self.root / "inbox/objects" / path.name / "log").read_text(),
                             "finished\n")
            self.assertIsNotNone(Store(self.root / "inbox/tasks.sqlite").get(path.name))

    def test_active_fresh_locked_and_wrong_scope_work_retained(self) -> None:
        paths = [self.task(1, "RUNNING"), self.task(2, "UNKNOWN"),
                 self.task(3), self.task(4), self.task(5)]
        self.age(paths[2], int(time.time()))
        self.age(self.root / "inbox/objects" / paths[3].name / "log", int(time.time()))
        with (self.root / "inbox/objects" / paths[4].name / "log").open() as lease:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = self.execute()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(all(path.exists() for path in paths))
        scoped = self.task(6)
        result = self.execute(repo="other")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(scoped.exists())

    def test_callback_symlink_directory_missing_result_and_unacked_retained(self) -> None:
        paths = [self.task(1), self.task(2), self.task(3)]
        callbacks = [self.root / "inbox/objects" / path.name / "callback.json" for path in paths]
        callbacks[0].symlink_to("missing")
        callbacks[1].mkdir()
        callbacks[2].write_text("{}")
        paths.append(test_task_work_clean.TaskWorkCleanTests.task(self, 4, acked=False))
        result = self.execute()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(all(path.exists() for path in paths))

    def test_dry_run_reports_state_and_preserves_everything(self) -> None:
        path = self.task(1, "FAILED")
        before = self.snapshot()
        result = self.execute(dry_run=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertRegex(result.stdout, r"would remove task-work/" + path.name +
                         r" \(\d+\.\d GiB, FAILED\)")
        self.assertEqual(self.snapshot(), before)

    def test_pressure_uses_newest_work_or_log_age_until_target(self) -> None:
        paths = [self.task(n) for n in (1, 2, 3)]
        now = int(time.time())
        for n, path in enumerate(paths):
            self.age(path, now - (n + 1) * 60)
            self.age(self.root / "inbox/objects" / path.name / "log", now - (n + 1) * 60)
        self.age(self.root / "inbox/objects" / paths[2].name / "log", now)
        self.assertEqual(task_work.oldest(self.root, paths[2]), (now, paths[2].name))
        self.disk(paths)
        result = self.run_reclamation()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(paths[1].exists())
        self.assertFalse(paths[0].exists())
        self.assertTrue(paths[2].exists())
        self.assertLess(result.stdout.index(paths[1].name), result.stdout.index(paths[0].name))

    def test_quarantine_leftover_is_reprobed_and_removed(self) -> None:
        path = self.task(1)
        private = path.parent / (task_work.QUARANTINE_PREFIX + "crash")
        private.mkdir(mode=0o700)
        path.rename(private / path.name)
        result = self.execute()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(private.exists())
        self.assertTrue((self.root / "inbox/objects" / path.name / "log").exists())

    def test_callback_probe_error_retains_work(self) -> None:
        path = self.task(1)
        original = task_work.os.stat

        def denied(name: object, *args: object, **kwargs: object) -> object:
            if name == "callback.json":
                raise PermissionError("callback probe denied")
            return original(name, *args, **kwargs)

        with patch.object(task_work.os, "stat", side_effect=denied):
            task_work.clean(self.root, time.time() - 86400, "", False, "box-a")
        self.assertTrue(path.exists())

    def test_callback_added_during_validation_retains_work(self) -> None:
        path = self.task(1)
        original = task_work.subprocess.check_output

        def add_callback(*args: object, **kwargs: object) -> bytes:
            (self.root / "inbox/objects" / path.name / "callback.json").write_text("{}")
            return original(*args, **kwargs)

        with patch.object(task_work.subprocess, "check_output", side_effect=add_callback):
            task_work.clean(self.root, time.time() - 86400, "", False, "box-a")
        self.assertTrue(path.exists())
