# Safety boundaries and uncertain process state for local fake-tree cleanup.
# Uses clean_support, Bash and stdlib; no real boxes or E2E runners.
import os
import shutil

from clean_support import CleanFixture


class CleanSafetyTests(CleanFixture):
    def test_missing_root_is_refused_without_creating_it(self) -> None:
        (self.root / "lock").unlink()
        self.root.rmdir()
        result = self.execute()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("refusing missing", result.stderr)
        self.assertFalse(self.root.exists())

    def test_symlinked_root_and_lock_never_touch_external_files(self) -> None:
        outside = self.base / "outside"
        outside.mkdir()
        sentinel = outside / "lock"
        sentinel.write_text("untouched")
        (self.root / "lock").unlink()
        self.root.rmdir()
        self.root.symlink_to(outside)
        self.assertNotEqual(self.execute().returncode, 0)
        self.root.unlink()
        self.root.mkdir()
        (self.root / "lock").symlink_to(sentinel)
        self.assertNotEqual(self.execute().returncode, 0)
        self.assertEqual(sentinel.read_text(), "untouched")

    def test_symlinked_categories_and_candidates_cannot_escape(self) -> None:
        outside = self.base / "outside"
        outside.mkdir()
        sentinel = outside / "keep"
        sentinel.write_text("untouched")
        for category in ("jobs", "work", "target", "sync.escape"):
            (self.root / category).symlink_to(outside)
        result = self.execute(level="cache", all_targets=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(sentinel.read_text(), "untouched")
        for category in ("jobs", "work", "target", "sync.escape"):
            self.assertTrue((self.root / category).is_symlink())

    def test_nested_symlinks_are_unlinked_without_following(self) -> None:
        outside = self.base / "keep"
        outside.write_text("untouched")
        job = self.job(1, exited=True)
        (job / "tmp/outside").symlink_to(outside)
        result = self.execute()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(job.exists())
        self.assertEqual(outside.read_text(), "untouched")

    def test_symlinked_exit_or_git_metadata_is_preserved(self) -> None:
        outside = self.base / "outside"
        outside.write_text("0\n")
        os.utime(outside, (self.old, self.old))
        job = self.job(1)
        (job / "exit").symlink_to(outside)
        checkout = self.directory("work/demo/task", checkout=True)
        (checkout / ".git/HEAD").unlink()
        (checkout / ".git/HEAD").symlink_to(outside)
        result = self.execute()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(job.exists())
        self.assertTrue(checkout.exists())

    def test_missing_process_tools_skip_abandoned_class_and_protect_checkouts(self) -> None:
        job = self.job(1)
        exited = self.job(2, exited=True)
        checkout = self.directory("work/demo/task", checkout=True)
        result = self.execute()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("skipped jobs without pid: fuser/lsof unavailable", result.stdout)
        self.assertTrue(job.exists())
        self.assertFalse(exited.exists())
        self.assertTrue(checkout.exists())

    def test_log_opener_detects_abandoned_jobs_when_pid_is_absent(self) -> None:
        for tool in ("fuser", "lsof"):
            with self.subTest(tool=tool):
                executable = self.bin / tool
                executable.write_text('#!/bin/bash\nexit 1\n')
                executable.chmod(0o755)
                job = self.job(1)
                result = self.execute()
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse(job.exists())
                executable.unlink()

    def test_live_log_and_probe_errors_are_retained(self) -> None:
        job = self.job(1)
        checkout = self.directory("work/demo/task", checkout=True)
        executable = self.bin / "fuser"
        for code in (0, 2):
            executable.write_text(f'#!/bin/bash\nexit {code}\n')
            executable.chmod(0o755)
            result = self.execute()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(job.exists())
            self.assertTrue(checkout.exists())

    def test_invalid_pid_is_uncertain_even_with_exit_file(self) -> None:
        job = self.job(1, exited=True, pid="invalid")
        result = self.execute()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(job.exists())

    def test_live_job_preserves_its_target_even_with_all_targets(self) -> None:
        checkout = self.directory("work/demo/task", checkout=True)
        job = self.job(1, pid=str(os.getpid()))
        (job / "directory").write_text(str(checkout / "src") + "\n")
        target = self.directory("target/demo")
        result = self.execute(level="cache", all_targets=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(checkout.exists())
        self.assertTrue(target.exists())

    def test_target_newest_descendant_mtime_prevents_deletion(self) -> None:
        target = self.directory("target/demo")
        os.utime(target / "data", None)
        result = self.execute(level="cache")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(target.exists())

    def test_recent_head_and_checkout_directory_are_retained(self) -> None:
        for path in (".git/HEAD", "."):
            checkout = self.directory("work/demo/" + ("head" if path != "." else "directory"), checkout=True)
            os.utime(checkout / path, None)
        result = self.execute()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.root / "work/demo/head").exists())
        self.assertTrue((self.root / "work/demo/directory").exists())

    def test_dry_run_without_lock_does_not_create_one(self) -> None:
        (self.root / "lock").unlink()
        before = self.snapshot()
        result = self.execute(dry_run=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.snapshot(), before)

    def test_flat_checkout_is_not_mistaken_for_a_repository_container(self) -> None:
        flat = self.directory("work/demo", checkout=True)
        nested = self.directory("work/demo/vendor", checkout=True)
        target = self.directory("target/demo")
        result = self.execute(level="cache")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(all(path.exists() for path in (flat, nested, target)))

    def test_gitfile_metadata_inside_tree_controls_age_and_outside_is_skipped(self) -> None:
        metadata = self.directory("git/demo")
        (metadata / "HEAD").write_text("fixture")
        internal = self.directory("work/demo/internal")
        (internal / ".git").write_text("gitdir: ../../../git/demo\n")
        self.age(internal)
        external = self.directory("work/demo/external")
        (external / ".git").write_text("gitdir: " + str(self.base / "outside") + "\n")
        self.age(external)
        result = self.execute()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(internal.exists())
        self.assertTrue(external.exists())
        self.age(metadata)
        result = self.execute()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(internal.exists())
        self.assertTrue(external.exists())

    def test_symlinked_candidates_and_repo_ancestors_are_retained(self) -> None:
        outside = self.base / "outside"
        outside.mkdir()
        sentinel = outside / "keep"
        sentinel.write_text("untouched")
        for relative in ("work/demo/task", "work/linked", "target/demo", "sync.linked"):
            path = self.root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.symlink_to(outside)
        result = self.execute(level="cache", all_targets=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(sentinel.read_text(), "untouched")
        self.assertTrue((self.root / "work/demo/task").is_symlink())
        self.assertTrue((self.root / "target/demo").is_symlink())

    def test_gitfile_cannot_hide_symlink_traversal_with_dot_dot(self) -> None:
        checkout = self.directory("work/demo/task")
        metadata = self.directory("work/demo/task/metadata")
        (metadata / "HEAD").write_text("fixture")
        outside = self.base / "outside"
        outside.mkdir()
        (checkout / "link").symlink_to(outside)
        (checkout / ".git").write_text("gitdir: link/../metadata\n")
        self.age(checkout)
        result = self.execute()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(checkout.exists())

    def test_real_log_opener_retains_a_job_without_pid(self) -> None:
        name = next((name for name in ("fuser", "lsof") if shutil.which(name)), None)
        if name is None:
            self.skipTest("no real fuser/lsof installed")
        executable = shutil.which(name)
        assert executable is not None
        (self.bin / name).symlink_to(executable)
        job = self.job(1)
        with (job / "log").open():
            result = self.execute()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(job.exists())

    def test_disk_failure_happens_before_any_removal(self) -> None:
        job = self.job(1, exited=True)
        self.tool("df", "exit 1\n")
        result = self.execute()
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(job.exists())
        self.assertIn("disk probe failed", result.stderr)

    def test_mtime_failure_does_not_treat_job_as_old(self) -> None:
        job = self.job(1, exited=True)
        self.tool("stat", "exit 1\n")
        result = self.execute()
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(job.exists())

    def test_completed_job_with_missing_log_can_still_be_reclaimed(self) -> None:
        job = self.job(1, exited=True)
        (job / "log").unlink()
        result = self.execute()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(job.exists())

    def test_live_job_paths_match_under_symlinked_home(self) -> None:
        alias = self.base / "home-alias"
        alias.symlink_to(self.home.resolve(), target_is_directory=True)
        self.env["HOME"] = str(alias)
        for number, spelling in enumerate(("logical", "physical"), start=1):
            with self.subTest(spelling=spelling):
                checkout = self.directory(f"work/{spelling}/active", checkout=True)
                (checkout / "src").mkdir()
                self.age(checkout)
                stale = self.directory(f"work/{spelling}/stale", checkout=True)
                target = self.directory(f"target/{spelling}")
                job = self.job(number, pid=str(os.getpid()))
                recorded = (alias / ".rbox/work" / spelling / "active/src"
                            if spelling == "logical" else (checkout / "src").resolve())
                (job / "directory").write_text(str(recorded) + "\n")
                (job / "repo").write_text("worker\n")
                result = self.execute(level="cache", all_targets=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                for path in (job, checkout, target):
                    self.assertTrue(path.exists(), f"{path}\n{result.stdout}")
                self.assertFalse(stale.exists(), result.stdout)
