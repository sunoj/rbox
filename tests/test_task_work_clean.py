# Hermetic generated-clean coverage for durable task checkout reclamation.
# Uses box-side journal and result fixtures; never contacts a build box.
import fcntl
import json
import time
from unittest.mock import patch
from pathlib import Path

from clean_support import CleanFixture
from rbox.tasks.model import Spec
from rbox.tasks.store import Store
from rbox.clean import task_work


class TaskWorkCleanTests(CleanFixture):
    def task(self, number: int, state: str = "SUCCEEDED", *, acked: bool = True) -> Path:
        key = f"{number:032x}"
        database = Store(self.root / "inbox/tasks.sqlite")
        spec = Spec(key, "box-a", "builder", "demo", "a" * 40, ("true",), (), 1,
                    "b" * 64, 0, 0)
        with database.transaction() as connection:
            connection.execute("INSERT INTO tasks(id,spec,digest,state,command_exit) VALUES(?,?,?,?,?)",
                               (key, spec.encode(), "c" * 64, state,
                                None if state == "NOT_STARTED" else 0))
        directory = self.root / "inbox/objects" / key
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "log").write_text("finished\n")
        (directory / "callback.json").write_text("{}")
        record = database.get(key)
        (directory / "result.json").write_text(json.dumps({"receipt": record.receipt(), "log_size": 9}))
        (directory / "result-delivery.json").write_text(json.dumps({"acked": acked, "offset": 9}))
        self.age(directory)
        return self.directory("task-work/" + key)

    def test_only_old_completed_acknowledged_unlocked_work_is_removed(self) -> None:
        removed = self.task(1)
        kept = [self.task(2, "RUNNING"), self.task(3, "UNKNOWN"), self.task(4),
                self.task(5, acked=False), self.task(6)]
        self.age(self.root / "inbox/objects" / kept[2].name, int(time.time()))
        unknown = self.directory("task-work/" + "f" * 32)
        with (self.root / "inbox/objects" / kept[-1].name / "log").open() as lease:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = self.execute()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(removed.exists())
        self.assertTrue((self.root / "inbox/objects" / removed.name / "log").exists())
        self.assertTrue(all(path.exists() for path in [*kept, unknown]))

    def test_dry_run_lists_path_size_and_state_and_preserves_work_and_results(self) -> None:
        path = self.task(1, "FAILED")
        result = self.execute(dry_run=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(path.exists())
        self.assertTrue((self.root / "inbox/objects" / path.name / "log").exists())
        self.assertRegex(result.stdout, r"would remove task-work/" + path.name +
                         r" \(\d+\.\d GiB, FAILED\)")

    def test_pre_execution_rows_are_retained(self) -> None:
        paths = [self.task(number, state) for number, state in
                 enumerate(("QUEUED", "PREPARING", "STARTING"), 1)]
        result = self.execute()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(all(path.exists() for path in paths))

    def test_directory_replaced_after_validation_is_retained(self) -> None:
        path = self.task(1)
        original = task_work.subprocess.check_output

        def replace(*args: object, **kwargs: object) -> bytes:
            path.rename(path.with_name("saved"))
            path.mkdir()
            (path / "active").write_text("active")
            return original(*args, **kwargs)

        with patch.object(task_work.subprocess, "check_output", side_effect=replace):
            task_work.clean(self.root, time.time() - 86400, "", False, "box-a")
        self.assertTrue((path / "active").exists())
        self.assertTrue(path.with_name("saved").exists())

    def test_replacement_at_rename_is_restored(self) -> None:
        path = self.task(1)
        original = task_work.os.rename

        def replace(source: str, target: str, **kwargs: object) -> None:
            if not path.with_name("saved").exists():
                original(path, path.with_name("saved"))
                path.mkdir()
                (path / "active").write_text("active")
            original(source, target, **kwargs)

        with patch.object(task_work.os, "rename", side_effect=replace):
            task_work.clean(self.root, time.time() - 86400, "", False, "box-a")
        self.assertTrue((path / "active").exists())
        self.assertTrue(path.with_name("saved").exists())

    def test_original_name_replacement_after_rename_survives(self) -> None:
        path = self.task(1)
        original = task_work.os.rename

        def replace(source: str, target: str, **kwargs: object) -> None:
            original(source, target, **kwargs)
            path.mkdir()
            (path / "active").write_text("active")
            private = next(path.parent.glob(task_work.QUARANTINE_PREFIX + "*"))
            self.assertEqual(private.stat().st_mode & 0o777, 0o700)

        with patch.object(task_work.os, "rename", side_effect=replace):
            task_work.clean(self.root, time.time() - 86400, "", False, "box-a")
        self.assertTrue((path / "active").exists())

    def test_crash_quarantine_is_removed_only_when_all_entries_are_eligible(self) -> None:
        first, second = self.task(1), self.task(2, "RUNNING")
        private = first.parent / (task_work.QUARANTINE_PREFIX + "crash")
        private.mkdir(mode=0o700)
        first.rename(private / first.name)
        second.rename(private / second.name)
        task_work.clean(self.root, time.time() - 86400, "", False, "box-a")
        self.assertTrue((private / first.name).exists())
        self.assertTrue((private / second.name).exists())
        (private / second.name).rename(second)
        task_work.clean(self.root, time.time() - 86400, "", True, "box-a")
        self.assertTrue(private.exists())
        task_work.clean(self.root, time.time() - 86400, "", False, "box-a")
        self.assertFalse(private.exists())

    def test_log_replaced_after_locking_is_retained(self) -> None:
        path = self.task(1)
        log = self.root / "inbox/objects" / path.name / "log"
        original = task_work.fcntl.flock

        def replace(fd: int, operation: int) -> None:
            original(fd, operation)
            log.rename(log.with_name("saved-log"))
            log.write_text("finished\n")
            self.age(log)

        with patch.object(task_work.fcntl, "flock", side_effect=replace):
            task_work.clean(self.root, time.time() - 86400, "", False, "box-a")
        self.assertTrue(path.exists())

    def test_record_replaced_by_symlink_before_open_is_retained(self) -> None:
        path = self.task(1)
        record = self.root / "inbox/objects" / path.name / "result.json"
        original = task_work.os.open

        def replace(name: object, flags: int, *args: object, **kwargs: object) -> int:
            if name == "result.json":
                target = record.with_name("saved-result")
                record.rename(target)
                record.symlink_to(target)
            return original(name, flags, *args, **kwargs)

        with patch.object(task_work.os, "open", side_effect=replace):
            task_work.clean(self.root, time.time() - 86400, "", False, "box-a")
        self.assertTrue(path.exists())

    def test_retention_scope_missing_results_and_symlinks_fail_closed(self) -> None:
        path = self.task(1)
        result = self.execute(older_than="11d")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(path.exists())
        result = self.execute(repo="other")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(path.exists())
        (self.root / "inbox/objects" / path.name / "result.json").unlink()
        result = self.execute()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(path.exists())
        other = self.task(2)
        log = self.root / "inbox/objects" / other.name / "log"
        log.unlink()
        log.symlink_to(path / "data")
        result = self.execute()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(other.exists())

    def test_maintenance_lock_blocks_reclamation_and_shared_admission_skips_it(self) -> None:
        path = self.task(1)
        with (self.root / "lock").open() as lease:
            fcntl.flock(lease, fcntl.LOCK_SH | fcntl.LOCK_NB)
            result = self.execute(lock_timeout=0)
        self.assertEqual(result.returncode, 75, result.stderr)
        self.assertTrue(path.exists())
        result = self.execute(already_locked=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(path.exists())

    def test_failed_and_not_started_work_are_reclaimed_at_cache_and_target_levels(self) -> None:
        for number, state, level in ((1, "FAILED", "cache"), (2, "NOT_STARTED", "target")):
            with self.subTest(state=state):
                path = self.task(number, state)
                result = self.execute(level=level, repo="demo")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse(path.exists())
                directory = self.root / "inbox/objects" / path.name
                self.assertTrue((directory / "log").exists())
                self.assertTrue((directory / "result.json").exists())

    def test_missing_journal_and_malformed_or_conflicting_results_are_retained(self) -> None:
        orphan = self.directory("task-work/" + "a" * 32)
        result = self.execute()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(orphan.exists())
        path = self.task(1)
        manifest = self.root / "inbox/objects" / path.name / "result.json"
        manifest.write_text("invalid json")
        self.age(manifest)
        result = self.execute()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(path.exists())
        other = self.task(2)
        manifest = self.root / "inbox/objects" / other.name / "result.json"
        raw = json.loads(manifest.read_text())
        raw["receipt"]["payload_hash"] = "d" * 64
        manifest.write_text(json.dumps(raw))
        self.age(manifest)
        result = self.execute()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(other.exists())
