# Stale Cargo executable pruning through automatic maintenance and cache cleanup.
# Uses isolated filesystem fixtures and synthetic disk probes; never contacts boxes.
from shell_support import run_script
import fcntl
import os
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

from clean_support import ABOVE_FLOOR_KIB, CleanFixture
from rbox import config, runner, scheduling
from rbox.scheduling import target_cap, targets


class TargetPruneTests(CleanFixture):
    def copies(self, repo: str = "demo", profile: str = "debug") -> tuple[Path, Path]:
        deps = self.root / "target" / repo / profile / "deps"
        deps.mkdir(parents=True, exist_ok=True)
        paths = tuple(deps / f"test_bin-{number:016x}" for number in (1, 2))
        for number, path in enumerate(paths):
            path.write_bytes(b"x" * 32768)
            path.chmod(0o755)
            path.with_suffix(".d").write_text("dependencies")
            os.utime(path, ns=(number + 1, number + 1))
        return paths[0], paths[1]

    def prepare(self, cap: int = 1024, pressure: int = 0) -> runner.Result:
        return run_script(target_cap.prepare("demo", cap, pressure), env=self.env)

    def durable(self) -> dict[str, tuple[int, bytes | str]]:
        """Snapshot without the scheduler's transient waiter queue, which a blocked clean visits."""
        state = {key: value for key, value in self.snapshot().items()
                 if key != ".rbox/queue" and not key.startswith(".rbox/queue/")}
        state[".rbox"] = (0, b"")
        return state

    def test_cache_prunes_all_idle_targets_and_keeps_newest_and_depfile(self) -> None:
        pairs = [self.copies(), self.copies("other", "triple/custom")]
        self.directory("work/demo/main", checkout=True)
        (self.root / "warm").mkdir()
        (self.root / "warm/demo").write_text("warm")
        result = self.execute(level="cache")
        self.assertEqual(result.returncode, 0, result.stderr)
        for old, new in pairs:
            self.assertFalse(old.exists())
            self.assertFalse(old.with_suffix(".d").exists())
            self.assertTrue(new.exists())
            self.assertTrue(new.with_suffix(".d").exists())
        self.assertFalse((self.root / "warm/demo").exists())
        self.assertIn("stale executables freed", result.stderr)
        self.assertIn("GiB", result.stderr)

    def test_nonmatching_libraries_and_nonexecutables_are_kept(self) -> None:
        old, new = self.copies()
        kept = []
        for name in ("test_bin", "test_bin-123", "test_bin-0123456789abcdef0",
                     "test_bin-gggggggggggggggg", "libtest-0000000000000001.rlib",
                     "libtest-0000000000000001.rmeta", "libtest-0000000000000001.so",
                     "test_bin-0000000000000003.d", "test_bin-0000000000000004"):
            path = old.parent / name
            path.write_text("keep")
            path.chmod(0o644 if name.endswith("4") else 0o755)
            kept.append(path)
        result = self.execute(level="cache")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(old.exists())
        self.assertTrue(new.exists())
        self.assertTrue(all(path.exists() for path in kept))

    def test_dry_run_reports_prune_size_without_changing_files(self) -> None:
        old, _ = self.copies()
        target = self.root / "target/demo"
        estimate, pruned = targets.prune(self.root, target, dry_run=True)
        self.assertTrue(pruned)
        self.assertGreater(estimate, 0)
        before = self.snapshot()
        result = self.execute(level="cache", dry_run=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("stale executables would free", result.stderr)
        self.assertEqual(self.snapshot(), before)
        self.assertTrue(old.exists())
        self.assertEqual(targets.prune(self.root, target), (estimate, True))

    def test_over_cap_prunes_before_resetting_target(self) -> None:
        old, new = self.copies()
        target = self.root / "target/demo"
        cap = targets.size_kib(target) - (old.stat().st_blocks * 512 + 1023) // 1024
        result = self.prepare(cap)
        self.assertEqual(result.code, 0, result.stderr)
        self.assertFalse(old.exists())
        self.assertTrue(new.exists())
        self.assertIn(b"stale executables", result.stderr)
        self.assertLessEqual(targets.size_kib(target), cap)

    def test_pressure_with_empty_incremental_frees_space_and_admits_job(self) -> None:
        old, new = self.copies()
        (old.parent.parent / "incremental").mkdir()
        self.tool("df", 'free=1024\n'
                  '[[ -e "$HOME/.rbox/target/demo/debug/deps/test_bin-0000000000000001" ]] || free='
                  + str(ABOVE_FLOOR_KIB) + '\n'
                  'printf "Filesystem 1024-blocks Used Available Capacity Mounted on\\n'
                  'fixture 99999999 1 %s 1%% /\\n" "$free"')
        box = config.parse_box({"name": "box-a"})
        script = "set -e\n" + scheduling.maintenance(box, "demo")
        script += 'exec 9>"$HOME/.rbox/lock"\n'
        with patch.object(scheduling, "record_tool", return_value='rbox_record() { :; }\n'):
            script += scheduling.acquire(0, "a" * 32, "demo")
        script += scheduling.admission(box, "demo", "~/current") + "\nprintf admitted"
        result = run_script(script, env=self.env)
        self.assertEqual(result.code, 0, result.stderr)
        self.assertEqual(result.stdout, b"admitted")
        self.assertFalse(old.exists())
        self.assertTrue(new.exists())

    def test_running_and_waiting_locks_block_automatic_and_manual_pruning(self) -> None:
        self.copies()
        for path, mode in ((self.root, fcntl.LOCK_SH), (self.root / "lock", fcntl.LOCK_EX)):
            descriptor = os.open(path, os.O_RDONLY)
            try:
                fcntl.flock(descriptor, mode)
                before = self.durable()
                result = self.prepare(1)
                self.assertEqual(result.code, 0, result.stderr)
                result = self.execute(level="cache", lock_timeout=0)
                self.assertEqual(result.returncode, 75, result.stderr)
                self.assertEqual(self.durable(), before)
            finally:
                os.close(descriptor)

    def test_tied_newest_copies_and_separate_profiles_are_retained(self) -> None:
        old, new = self.copies()
        os.utime(old, ns=(2, 2))
        release_old, release_new = self.copies(profile="release")
        result = self.execute(level="cache")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(old.exists())
        self.assertTrue(new.exists())
        self.assertFalse(release_old.exists())
        self.assertTrue(release_new.exists())

    def test_symlinked_depfile_and_outside_target_are_untouched(self) -> None:
        old, new = self.copies()
        external = self.base / "outside"
        external.write_text("keep")
        old.with_suffix(".d").unlink()
        old.with_suffix(".d").symlink_to(external)
        (old.parent / "test_bin-0000000000000003").symlink_to(external)
        result = self.execute(level="cache")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(old.exists())
        self.assertTrue(new.exists())
        self.assertTrue(old.with_suffix(".d").is_symlink())
        self.assertEqual(external.read_text(), "keep")

    def test_nested_mount_rejects_prune_before_any_deletion(self) -> None:
        self.copies()
        target = self.root / "target/demo"
        before = self.snapshot()
        walk = targets.entries

        def mounted(path: Path) -> Iterator[Path]:
            yield from walk(path)
            raise targets.SkippedTarget("target contains another filesystem")

        with patch.object(targets, "entries", side_effect=mounted):
            with self.assertRaises(targets.SkippedTarget):
                targets.prune(self.root, target)
        self.assertEqual(self.snapshot(), before)

    def test_safe_level_does_not_prune_executables(self) -> None:
        old, new = self.copies()
        result = self.execute()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(old.exists())
        self.assertTrue(new.exists())

    def test_dry_run_does_not_count_executable_hardlinked_outside_deps(self) -> None:
        old, _ = self.copies()
        os.link(old, old.parent.parent / "test_bin")
        expected = (old.with_suffix(".d").stat().st_blocks * 512 + 1023) // 1024
        self.assertEqual(targets.prune(self.root, self.root / "target/demo", True), (expected, True))

    def test_exe_and_extensionless_copies_share_depfile_safely(self) -> None:
        old, new = self.copies()
        duplicate = Path(str(old) + ".exe")
        duplicate.write_bytes(b"x" * 32768)
        duplicate.chmod(0o755)
        os.utime(duplicate, ns=(1, 1))
        result = self.execute(level="cache")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(old.exists())
        self.assertFalse(duplicate.exists())
        self.assertFalse(old.with_suffix(".d").exists())
        self.assertTrue(new.exists())
