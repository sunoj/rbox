# Confined deletion under symlinked home ancestors and hostile managed paths.
# Uses stdlib temporary trees and descriptor spies; never contacts a box.
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from rbox.scheduling import deletion


class ConfinedDeletionTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        home = self.base / "home"
        home.mkdir()
        alias = self.base / "home-alias"
        alias.symlink_to(home, target_is_directory=True)
        self.root = alias / ".rbox"
        self.root.mkdir()
        self.outside = self.base / "outside"
        self.outside.mkdir()
        self.sentinel = self.outside / "keep"
        self.sentinel.write_text("untouched")

    def test_removes_files_and_trees_under_symlinked_root_ancestor(self) -> None:
        for directory in (False, True):
            with self.subTest(directory=directory):
                target = self.root / "target/demo"
                target.mkdir(parents=True, exist_ok=True)
                entry = target / "cache"
                entry.write_text("fixture")
                deletion.remove_confined(self.root, target if directory else entry,
                                         directory=directory)
                self.assertFalse((target if directory else entry).exists())
                self.assertEqual(self.sentinel.read_text(), "untouched")

    def test_symlink_at_root_or_below_is_refused(self) -> None:
        for location in ("root", "ancestor", "leaf"):
            with self.subTest(location=location):
                root = self.root / location
                if location == "root":
                    root.symlink_to(self.outside, target_is_directory=True)
                    target = root / "keep"
                else:
                    root.mkdir()
                    link = root / "link"
                    link.symlink_to(self.outside if location == "ancestor" else self.sentinel)
                    target = link / "keep" if location == "ancestor" else link
                with self.assertRaises((OSError, ValueError)):
                    deletion.remove_confined(root, target)
                self.assertEqual(self.sentinel.read_text(), "untouched")

    def test_root_replaced_by_symlink_during_open_is_refused(self) -> None:
        original_open = os.open
        for timing in ("before", "after"):
            with self.subTest(timing=timing):
                root = self.root / timing
                root.mkdir()
                target = root / "keep"
                target.write_text("fixture")
                physical = root.resolve()
                saved = self.base / ("saved-" + timing)

                def replace_during_open(path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
                                        flags: int, mode: int = 0o777,
                                        *, dir_fd: int | None = None) -> int:
                    if path == physical and timing == "before":
                        physical.rename(saved)
                        physical.symlink_to(self.outside, target_is_directory=True)
                    descriptor = original_open(path, flags, mode, dir_fd=dir_fd)
                    if path == physical and timing == "after":
                        physical.rename(saved)
                        physical.symlink_to(self.outside, target_is_directory=True)
                    return descriptor

                with patch.object(deletion.os, "open", side_effect=replace_during_open):
                    with self.assertRaises((OSError, ValueError)):
                        deletion.remove_confined(root, target)
                self.assertEqual((saved / "keep").read_text(), "fixture")
                self.assertEqual(self.sentinel.read_text(), "untouched")
