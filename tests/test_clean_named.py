# Named-target clean (--target) tests against a fake ~/.rbox tree.
# Depends on unittest and clean_support; never contacts a real box.
import os
import time

from clean_support import CleanFixture
from rbox import clean


class NamedTargetTests(CleanFixture):
    def test_named_target_removed_and_nothing_else(self) -> None:
        named = self.directory("target/feature-x")
        self.age(named, int(time.time()))
        (self.root / "warm").mkdir()
        (self.root / "warm/feature-x").touch()
        (self.root / "warm/other").touch()
        self.directory("work/demo/main", checkout=True)
        kept = [self.directory("target/demo"), self.directory("target/old-orphan"),
                self.job(1, exited=True), self.directory("sync.abcdefgh"),
                self.directory("work/demo/stale", checkout=True)]
        result = self.execute(targets=("feature-x",), repo="demo")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(named.exists())
        self.assertFalse((self.root / "warm/feature-x").exists())
        self.assertTrue((self.root / "warm/other").exists())
        self.assertTrue(all(path.exists() for path in kept))
        lines = result.stdout.splitlines()
        self.assertEqual(len(lines), 2, result.stdout)
        self.assertRegex(lines[0], r"^rbox: box-a removed target feature-x \(\d+\.\d GiB, named\)$")
        self.assertIn("freed", lines[1])

    def test_dry_run_reports_sizes_and_changes_nothing(self) -> None:
        self.directory("target/a")
        self.directory("target/b")
        self.directory("target/c")
        before = self.snapshot()
        result = self.execute(targets=("a", "b"), dry_run=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.snapshot(), before)
        lines = result.stdout.splitlines()
        self.assertRegex(lines[0], r"^rbox: box-a would remove target a \(\d+\.\d GiB, named\)$")
        self.assertRegex(lines[1], r"^rbox: box-a would remove target b \(\d+\.\d GiB, named\)$")
        self.assertRegex(lines[2], r"^rbox: box-a would free \d+\.\d GiB; disk ")
        self.assertEqual(len(lines), 3)

    def test_protected_target_skipped_with_reason(self) -> None:
        busy = self.directory("target/busy")
        free = self.directory("target/free")
        job = self.job(1, pid=str(os.getpid()))
        (job / "directory").write_text(str(busy) + "\n")
        (job / "repo").write_text("worker\n")
        result = self.execute(targets=("busy", "free"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(busy.exists())
        self.assertTrue(job.exists())
        self.assertFalse(free.exists())
        self.assertIn("skipped target busy: in use by a job", result.stdout)

    def test_missing_symlink_and_file_reported_without_aborting(self) -> None:
        elsewhere = self.directory("elsewhere")
        (self.root / "target").mkdir()
        (self.root / "target/link").symlink_to(elsewhere)
        (self.root / "target/file").write_text("x")
        real = self.directory("target/real")
        result = self.execute(targets=("gone", "link", "file", "real"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("target gone not found", result.stdout)
        self.assertIn("skipped target link: unsafe path", result.stdout)
        self.assertIn("skipped target file: not a directory", result.stdout)
        self.assertFalse(real.exists())
        self.assertTrue((elsewhere / "data").exists())
        self.assertTrue((self.root / "target/file").exists())

    def test_invalid_names_rejected_before_script(self) -> None:
        for name in ("", "a/b", "..", "a..b", ".", "a\nb"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                clean.script("box-a", targets=("ok", name))
        with self.assertRaises(ValueError):
            clean.script("box-a", level="cache", orphans=True, targets=("ok",))
