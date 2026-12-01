# Fake-tree selection, ordering, dry-run and lock tests for generated Bash.
# Depends on unittest and clean_support; never contacts a real box.
import fcntl
import os
import time

from clean_support import CleanFixture
from rbox import clean
from rbox.tasks import receive


class CleanTests(CleanFixture):
    def test_abandoned_task_partial_uses_existing_staging_cleanup(self) -> None:
        with receive.partial(self.root / "inbox", "a" * 32, "b" * 64, 32) as package:
            package.write_bytes(b"durable prefix")
        self.age(package.parent, int(time.time()) - 3601)
        result = self.execute()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(package.parent.exists())
        self.assertIn("removed sync sync.task-", result.stdout)

    def test_safe_selection_order_and_recent_items(self) -> None:
        exited = self.job(1, exited=True)
        orphan = self.job(2, pid="2147483647")
        recent = self.job(3, exited=True)
        os.utime(recent / "exit", None)
        sync = self.directory("sync.abcdefgh")
        fresh_sync = self.directory("sync.12345678")
        self.age(fresh_sync, int(time.time()) - 1800)
        checkout = self.directory("work/demo/task", checkout=True)
        fresh = self.directory("work/demo/fresh", checkout=True)
        os.utime(fresh / ".git/index", None)
        target = self.directory("target/demo")
        result = self.execute()
        self.assertEqual(result.returncode, 0, result.stderr)
        for path in (exited, orphan, sync, checkout):
            self.assertFalse(path.exists(), path)
        for path in (recent, fresh_sync, fresh, target):
            self.assertTrue(path.exists(), path)
        lines = result.stdout.splitlines()
        self.assertIn("removed job " + exited.name, lines[0])
        self.assertIn("exited ", lines[0])
        self.assertIn("removed job " + orphan.name, lines[1])
        self.assertIn("removed sync", lines[2])
        self.assertIn("removed checkout demo/task", lines[3])
        self.assertRegex(lines[-1], r"rbox: box-a freed \d+\.\d GiB; disk \d+\.\d GiB free \(\d+% used\)")

    def test_dry_run_changes_nothing_and_simulates_orphaned_targets(self) -> None:
        self.job(1, exited=True)
        self.directory("work/demo/task", checkout=True)
        self.directory("target/demo")
        before = self.snapshot()
        result = self.execute(level="cache", dry_run=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.snapshot(), before)
        self.assertIn("would remove target demo", result.stdout)
        self.assertIn("would free", result.stdout)

    def test_main_master_and_live_job_checkout_are_preserved(self) -> None:
        kept = [self.directory("work/demo/" + name, checkout=True)
                for name in ("main", "master", "active")]
        job = self.job(1, pid=str(os.getpid()))
        (job / "directory").write_text(str(kept[-1]) + "\n")
        (job / "repo").write_text("worker\n")
        removed = self.directory("work/demo/stale", checkout=True)
        result = self.execute()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(job.exists())
        self.assertTrue(all(path.exists() for path in kept))
        self.assertFalse(removed.exists())

    def test_commit_and_per_worktree_checkout_names_follow_the_same_rules(self) -> None:
        names = ("a" * 40, "a" * 40 + "-" + "b" * 12, "a" * 40 + "-" + "c" * 12)
        stale = [self.directory("work/demo/" + name, checkout=True) for name in names[:2]]
        live = self.directory("work/demo/" + names[2], checkout=True)
        job = self.job(1, pid=str(os.getpid()))
        (job / "directory").write_text(str(live) + "\n")
        (job / "repo").write_text("worker\n")
        result = self.execute()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(path.exists() for path in stale))
        self.assertTrue(live.exists())
        self.assertIn("removed checkout demo/" + names[1], result.stdout)

    def test_cache_only_removes_old_orphaned_targets_unless_all_targets(self) -> None:
        self.directory("work/kept/main", checkout=True)
        kept = self.directory("target/kept")
        orphan = self.directory("target/orphan")
        fresh = self.directory("target/fresh")
        self.age(fresh, int(time.time()))
        result = self.execute(level="cache")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(orphan.exists())
        self.assertTrue(kept.exists())
        self.assertTrue(fresh.exists())
        result = self.execute(level="cache", all_targets=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(kept.exists())
        self.assertTrue(fresh.exists())

    def test_orphans_flag_selects_unbacked_targets_regardless_of_repo_scope(self) -> None:
        self.directory("work/demo/main", checkout=True)
        self.directory("target/demo")
        orphan = self.directory("target/merged-branch")
        result = self.execute(level="cache", older_than="0d", dry_run=True, repo="demo")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("target merged-branch", result.stdout)
        result = self.execute(level="cache", orphans=True, dry_run=True, repo="demo")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("would remove target merged-branch", result.stdout)
        self.assertIn("orphaned: no work/merged-branch", result.stdout)
        self.assertNotIn("target demo", result.stdout)
        self.assertTrue(orphan.exists())
        result = self.execute(level="cache", older_than="0d", repo="demo")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(orphan.exists())
        result = self.execute(level="cache", orphans=True, repo="demo")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(orphan.exists())
        self.assertTrue((self.root / "target/demo").exists())
        with self.assertRaises(ValueError):
            clean.script("box-a", orphans=True)

    def test_backed_targets_outside_repo_scope_are_not_selected(self) -> None:
        self.directory("work/other/main", checkout=True)
        self.directory("work/flat", checkout=True)
        backed = [self.directory("target/other"), self.directory("target/flat")]
        result = self.execute(level="cache", all_targets=True, orphans=True, repo="demo")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(all(path.exists() for path in backed))
        self.assertNotIn("target", result.stdout)

    def test_symlinked_work_directory_never_classifies_orphans(self) -> None:
        elsewhere = self.directory("elsewhere")
        (self.root / "work").symlink_to(elsewhere)
        target = self.directory("target/merged-branch")
        result = self.execute(level="cache", orphans=True, repo="demo")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(target.exists())
        self.assertNotIn("orphaned", result.stdout)

    def test_protected_orphaned_targets_are_not_selected(self) -> None:
        orphan = self.directory("target/merged-branch")
        job = self.job(1, pid=str(os.getpid()))
        (job / "directory").write_text(str(orphan) + "\n")
        result = self.execute(level="cache", orphans=True, repo="demo")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(orphan.exists())
        self.assertNotIn("target merged-branch", result.stdout)

    def test_lock_contention_exits_75_without_deleting(self) -> None:
        job = self.job(1, exited=True)
        with (self.root / "lock").open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = self.execute(lock_timeout=0)
        self.assertEqual(result.returncode, 75, result.stderr)
        self.assertIn("Box lock not acquired", result.stderr)
        self.assertTrue(job.exists())

    def test_older_than_applies_to_exit_checkout_and_target(self) -> None:
        job = self.job(1, exited=True)
        checkout = self.directory("work/demo/task", checkout=True)
        target = self.directory("target/orphan")
        result = self.execute(level="cache", older_than="11d")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(all(path.exists() for path in (job, checkout, target)))
        result = self.execute(level="cache", older_than="9d")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(path.exists() for path in (job, checkout, target)))

    def test_target_level_removes_recent_shared_target_and_warm_stamp(self) -> None:
        self.directory("work/demo/task", checkout=True)
        target = self.directory("target/demo")
        other = self.directory("target/other")
        os.utime(target / "data", None)
        os.utime(other / "data", None)
        (self.root / "warm").mkdir()
        stamp = self.root / "warm/demo"
        stamp.write_text("{}")
        other_stamp = self.root / "warm/other"
        other_stamp.write_text("{}")
        result = self.execute(level="target", repo="demo")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(target.exists() or stamp.exists())
        self.assertTrue(other.exists() and other_stamp.exists())
        result = self.execute(level="target", repo="demo", all_targets=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(other.exists() or other_stamp.exists())

    def test_target_level_dry_run_reports_recent_target_without_removing(self) -> None:
        self.directory("work/demo/task", checkout=True)
        target = self.directory("target/demo")
        os.utime(target / "data", None)
        before = self.snapshot()
        result = self.execute(level="target", repo="demo", dry_run=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.snapshot(), before)
        self.assertIn("would remove target demo", result.stdout)
        self.assertIn("would free", result.stdout)

    def test_target_level_honours_protect_and_live_job(self) -> None:
        checkout = self.directory("work/demo/task", checkout=True)
        target = self.directory("target/demo")
        os.utime(target / "data", None)
        result = self.execute(level="target", repo="demo", protect=str(target))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(target.exists())
        job = self.job(1, pid=str(os.getpid()))
        (job / "directory").write_text(str(checkout) + "\n")
        result = self.execute(level="target", repo="demo")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(target.exists())

    def test_target_level_does_not_skip_the_box_lock(self) -> None:
        target = self.directory("target/demo")
        with (self.root / "lock").open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = self.execute(level="target", repo="demo", lock_timeout=0, already_locked=True)
        self.assertEqual(result.returncode, 75, result.stderr)
        self.assertIn("Box lock not acquired", result.stderr)
        self.assertTrue(target.exists())
