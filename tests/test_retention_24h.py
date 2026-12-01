# Hermetic safe-clean and hourly expiry flows for frozen inputs and task checkouts.
# Reuses terminal journal fixtures and Linux shell adapters; no real box connections.
import fcntl
from contextlib import closing
import json
import sqlite3
import subprocess
import time
from pathlib import Path
from unittest.mock import patch

from clean_support import CleanFixture
import test_task_work_clean
from rbox import clean, config
from rbox.clean import reclamation
from rbox.tasks.model import Spec


class RetentionTests(CleanFixture):
    task = test_task_work_clean.TaskWorkCleanTests.task

    def input(self, number: int, state: str = "SUCCEEDED", *, acked: bool = True,
              callback: bool = True) -> Path:
        work = self.task(number, state, acked=acked)
        directory = self.root / "inbox/objects" / work.name
        if not callback:
            for name in ("callback.json", "result.json", "result-delivery.json"):
                (directory / name).unlink()
        for name in ("spec.json", "digest", "completion.json"):
            (directory / name).write_text("preserved")
        self.directory(str(directory.relative_to(self.root)) + "/runtime")
        payload = self.directory(str(directory.relative_to(self.root)) + "/input")
        self.age(directory, int(time.time()) - 2 * 86400)
        self.age(work, int(time.time()) - 2 * 86400)
        return payload

    def run_clean(self, *, hourly: bool = False, **options: object) -> subprocess.CompletedProcess[str]:
        source = (reclamation.script("box-a", 0, **options) if hourly
                  else clean.script("box-a", **options))
        result = subprocess.run(["/bin/bash"], input=source, env=self.env,
                                text=True, capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def test_undecodable_rows_keep_checkout_and_input_while_others_expire(self) -> None:
        for index, bad_spec in enumerate(('version', 'json', 'list', 'bool', 'float', 'missing'), 10):
            bad = self.input(index, callback=False)
            good = self.input(index + 10)
            with closing(sqlite3.connect(self.root / "inbox/tasks.sqlite")) as connection, connection:
                encoded = connection.execute('SELECT spec FROM tasks WHERE id=?',
                                             (bad.parent.name,)).fetchone()[0]
                raw = json.loads(encoded)
                raw[bad_spec] = 2 if bad_spec == 'version' else -1
                damaged = {
                    'json': '{broken', 'list': '[]', 'bool': '{"version":true}',
                    'float': '{"version":1.0}', 'missing': '{}',
                }.get(bad_spec, json.dumps(raw))
                connection.execute('UPDATE tasks SET spec=? WHERE id=?', (damaged, bad.parent.name))
            result = self.run_clean(hourly=True)
            self.assertTrue(bad.exists())
            self.assertTrue((self.root / 'task-work' / bad.parent.name).exists())
            self.assertFalse(good.exists())
            self.assertFalse((self.root / 'task-work' / good.parent.name).exists())
            self.assertEqual(result.stderr, '')

    def test_hourly_above_floor_expires_old_checkout_and_input_keeps_fresh(self) -> None:
        old, fresh = self.input(1), self.input(2)
        self.age(fresh.parent, int(time.time()))
        self.age(self.root / "task-work" / fresh.parent.name, int(time.time()))
        self.run_clean(hourly=True)
        self.assertFalse(old.exists())
        self.assertFalse((self.root / "task-work" / old.parent.name).exists())
        self.assertTrue(fresh.exists())
        self.assertTrue((self.root / "task-work" / fresh.parent.name).exists())

    def test_safe_expiry_with_and_without_callback_preserves_runtime_and_records(self) -> None:
        for number, callback in enumerate((True, False), 1):
            payload = self.input(number, callback=callback)
            before = {p: p.read_bytes() for p in payload.parent.rglob("*")
                      if p.is_file() and payload not in p.parents}
            self.run_clean()
            self.assertFalse(payload.exists())
            self.assertTrue((self.root / "inbox/tasks.sqlite").exists())
            self.assertEqual({p: p.read_bytes() for p in before}, before)

    def test_ineligible_inputs_survive_hourly_and_safe_clean(self) -> None:
        paths = [self.input(1, acked=False), self.input(2, "RUNNING"),
                 self.input(3, "UNKNOWN"), self.input(4), self.input(5)]
        self.age(paths[3], int(time.time()))
        with (paths[4].parent / "log").open() as lease:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.run_clean(hourly=True)
            self.run_clean()
        self.assertTrue(all(path.exists() for path in paths))

    def test_dry_run_reports_inputs_without_changes(self) -> None:
        payload = self.input(1)
        before = self.snapshot()
        for hourly in (False, True):
            result = self.run_clean(hourly=hourly, dry_run=True)
            self.assertIn("would remove inbox/objects/" + payload.parent.name + "/input", result.stdout)
            self.assertEqual(self.snapshot(), before)

    def test_explicit_seven_day_retention_still_applies(self) -> None:
        payload = self.input(1)
        self.run_clean(older_than="7d")
        self.assertTrue(payload.exists())
        self.assertTrue((self.root / "task-work" / payload.parent.name).exists())
        self.run_clean()
        self.assertFalse(payload.exists())

    def test_defaults_and_explicit_cache_ttl(self) -> None:
        self.assertEqual(config.DEFAULT_CACHE_TTL, 86400)
        self.assertEqual(config.parse_scheduling({}, {"box-a"}).cache_ttl, 86400)
        self.assertEqual(config.parse_scheduling({"cache_ttl": "7d"}, {"box-a"}).cache_ttl, 604800)
        self.assertEqual(config.parse_cache_ttl("7d"), 604800)
        self.assertEqual(Spec.__dataclass_fields__["cache_ttl"].default, 86400)
        self.assertIn("max_age=86400\n", clean.script("box-a"))

    def test_input_scope_symlinks_and_missing_records_fail_closed(self) -> None:
        payload = self.input(1)
        self.run_clean(repo="other")
        self.assertTrue(payload.exists())
        (payload.parent / "result.json").unlink()
        self.run_clean()
        self.assertTrue(payload.exists())
        other = self.input(2)
        saved = other.with_name("saved-input")
        other.rename(saved)
        other.symlink_to(saved, target_is_directory=True)
        self.run_clean()
        self.assertTrue(other.is_symlink())
        self.assertTrue((saved / "data").exists())

    def test_admission_and_expired_target_only_do_not_expire_inputs(self) -> None:
        payload = self.input(1)
        self.run_clean(hourly=True, already_locked=True)
        self.run_clean(expired=True)
        self.assertTrue(payload.exists())
        self.assertTrue((self.root / "task-work" / payload.parent.name).exists())

    def test_input_replacement_at_quarantine_rename_is_restored(self) -> None:
        from rbox.clean import inputs, task_work
        payload = self.input(1)
        original = task_work.os.rename
        saved = payload.with_name("saved-input")

        def replace(source: str, target: str, **kwargs: object) -> None:
            if not saved.exists():
                original(payload, saved)
                payload.mkdir()
                (payload / "active").write_text("active")
            original(source, target, **kwargs)

        with patch.object(task_work.os, "rename", side_effect=replace):
            inputs.clean(self.root, time.time() - 86400, "", False, "box-a")
        self.assertTrue((payload / "active").exists())
        self.assertTrue((saved / "data").exists())

    def test_input_crash_quarantine_requires_eligibility(self) -> None:
        from rbox.clean import inputs
        payload = self.input(1, acked=False)
        private = payload.parent / (inputs.PREFIX + "a" * 32)
        private.mkdir(mode=0o700)
        payload.rename(private / "input")
        self.run_clean()
        self.assertTrue((private / "input/data").exists())
        (payload.parent / "callback.json").unlink()
        self.run_clean()
        self.assertFalse(private.exists())

    def test_pressure_dry_run_does_not_count_old_checkout_twice(self) -> None:
        payload = self.input(1)
        before = self.snapshot()
        source = reclamation.script("box-a", 10 ** 12, dry_run=True)
        result = subprocess.run(["/bin/bash"], input=source, env=self.env,
                                text=True, capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.count("would remove task-work/" + payload.parent.name), 1)
        self.assertEqual(self.snapshot(), before)
