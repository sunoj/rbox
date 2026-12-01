# Overlayfs device IDs must not disable target accounting or reclamation.
# Uses temporary trees and patched lstat metadata; no real mounts or remote hosts.
import os
import contextlib
import io
import stat
import tempfile
import unittest
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import patch

from rbox.scheduling import disk_hint, targets


@contextmanager
def devices(mount: Path | None = None) -> Iterator[None]:
    original = Path.lstat

    def lstat(path: Path) -> os.stat_result:
        info = original(path)
        if stat.S_ISDIR(info.st_mode) and path != mount:
            return info
        fields = {name: getattr(info, name) for name in dir(info) if name.startswith("st_")}
        fields["st_dev"] = info.st_dev + 1
        return cast(os.stat_result, SimpleNamespace(**fields))

    with patch.object(Path, "lstat", lstat):
        yield


class TargetOverlayfsTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.target = self.root / "target/demo"
        deps = self.target / "debug/deps"
        deps.mkdir(parents=True)
        self.old, self.new = (deps / f"test_bin-{number:016x}" for number in (1, 2))
        for number, path in enumerate((self.old, self.new), start=1):
            path.write_bytes(b"x" * 32768)
            path.chmod(0o755)
            os.utime(path, ns=(number, number))
        (self.root / "warm").mkdir()
        self.stamp = self.root / "warm/demo"
        self.stamp.write_text("warm")

    def test_overlay_entries_yield_every_entry_without_following_symlinks(self) -> None:
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "keep").write_text("keep")
        link = self.target / "link"
        link.symlink_to(outside, target_is_directory=True)
        expected = {self.target, self.target / "debug", self.old.parent,
                    self.old, self.new, link}
        with devices():
            self.assertEqual(set(targets.entries(self.target)), expected)

    def test_overlay_prune_removes_stale_executable(self) -> None:
        with devices():
            freed, changed = targets.prune(self.root, self.target)
        self.assertTrue(changed)
        self.assertGreater(freed, 0)
        self.assertFalse(self.old.exists())
        self.assertTrue(self.new.exists())
        self.assertFalse(self.stamp.exists())

    def test_overlay_reclaim_trims_over_cap_target(self) -> None:
        cap = targets.size_kib(self.target) - (self.old.stat().st_blocks * 512 + 1023) // 1024
        with devices():
            self.assertGreater(targets.size_kib(self.target), cap)
            targets.reclaim(self.root, self.target, cap)
            self.assertLessEqual(targets.size_kib(self.target), cap)
        self.assertFalse(self.old.exists())
        self.assertTrue(self.new.exists())
        self.assertFalse(self.stamp.exists())

    def test_overlay_report_returns_numeric_size(self) -> None:
        expected = targets.size_kib(self.target) / 1048576
        with devices():
            self.assertEqual(targets.report(self.root), {"demo": expected})
        self.assertGreater(expected, 0)

    def test_nested_directory_device_rejects_before_any_deletion(self) -> None:
        mount = self.target / "debug/mount"
        mount.mkdir()
        marker = mount / "keep"
        marker.write_text("keep")
        before = {path: path.read_bytes() for path in (self.old, self.new, marker, self.stamp)}
        with devices(mount):
            for operation in (lambda: list(targets.entries(self.target)),
                              lambda: targets.prune(self.root, self.target),
                              lambda: targets.reclaim(self.root, self.target, 1)):
                with self.subTest(operation=operation):
                    with self.assertRaisesRegex(targets.SkippedTarget, "another filesystem"):
                        operation()
                    self.assertTrue(mount.is_dir())
                    self.assertEqual({path: path.read_bytes() for path in before}, before)


class DiskHintOverlayfsTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.target = self.home / ".rbox/target/demo"
        self.target.mkdir(parents=True)
        (self.target / "cache").write_bytes(b"fixture" * 1024)

    def render(self, mount: Path | None = None) -> str:
        output = io.StringIO()
        with patch.object(Path, "home", return_value=self.home), devices(mount):
            with contextlib.redirect_stderr(output):
                disk_hint.hint("box-a")
        return output.getvalue()

    def test_file_device_difference_does_not_hide_the_cleanup_hint(self) -> None:
        message = self.render()
        self.assertIn("~/.rbox/target/demo:", message)
        self.assertIn("rbox clean box-a --target demo", message)

    def test_nested_directory_device_still_excludes_the_target(self) -> None:
        mount = self.target / "mount"
        mount.mkdir()
        (mount / "keep").write_text("keep")
        self.assertNotIn("~/.rbox/target/demo:", self.render(mount))
        self.assertTrue((mount / "keep").exists())
