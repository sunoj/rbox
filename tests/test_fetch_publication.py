# Exercise exclusive fetch publication when hard links are unavailable or names race.
# Uses stdlib temporary files and mocked filesystem boundaries; no subprocesses or boxes.
import errno
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from rbox import fetching


class FetchPublicationTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.staged = self.root / "staged"
        self.final = self.root / "final"

    def test_unsupported_link_errors_use_exclusive_placeholder(self) -> None:
        replace = os.replace

        def publish(source: str, destination: Path) -> None:
            self.assertEqual(destination, self.final)
            self.assertEqual(destination.read_bytes(), b"")
            self.assertEqual(Path(source).read_bytes(), b"complete")
            replace(source, destination)

        for code in (errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EMLINK, errno.EXDEV):
            with self.subTest(code=code):
                self.staged.write_bytes(b"complete")
                with patch.object(os, "link", side_effect=OSError(code, "unsupported")), \
                        patch.object(os, "replace", side_effect=publish):
                    fetching.publish(self.staged, self.final, force=False)
                self.assertEqual(self.final.read_bytes(), b"complete")
                self.final.unlink()
                self.assertEqual(list(self.root.iterdir()), [])

    def test_fallback_refuses_file_created_at_exclusive_claim(self) -> None:
        self.staged.write_bytes(b"complete")

        def race(source: str, destination: Path) -> None:
            destination.write_bytes(b"other writer")
            raise OSError(errno.ENOTSUP, "unsupported")

        with patch.object(os, "link", side_effect=race):
            with self.assertRaisesRegex(ValueError, "already exists"):
                fetching.publish(self.staged, self.final, force=False)
        self.assertEqual(self.final.read_bytes(), b"other writer")
        self.assertEqual(list(self.root.iterdir()), [self.final])

    def test_other_link_errors_keep_the_original_diagnostic(self) -> None:
        self.staged.write_bytes(b"complete")
        with patch.object(os, "link", side_effect=OSError(errno.EIO, "disk failure")):
            with self.assertRaisesRegex(OSError, "disk failure"):
                fetching.publish(self.staged, self.final, force=False)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_failed_fallback_replace_removes_placeholder_and_staging(self) -> None:
        self.staged.write_bytes(b"complete")
        with patch.object(os, "link", side_effect=OSError(errno.ENOTSUP, "unsupported")), \
                patch.object(os, "replace", side_effect=OSError(errno.EIO, "disk failure")):
            with self.assertRaisesRegex(OSError, "disk failure"):
                fetching.publish(self.staged, self.final, force=False)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_failed_directory_rename_removes_placeholder(self) -> None:
        self.staged.mkdir()
        (self.staged / "result").write_bytes(b"complete")
        with patch.object(Path, "rename", side_effect=OSError(errno.EIO, "disk failure")):
            with self.assertRaisesRegex(OSError, "disk failure"):
                fetching.publish(self.staged, self.final, force=False)
        self.assertFalse(self.final.exists())
        self.assertEqual((self.staged / "result").read_bytes(), b"complete")

    def test_directory_created_at_exclusive_claim_is_preserved(self) -> None:
        exists = Path.exists
        for force in (False, True):
            with self.subTest(force=force):
                self.final = self.root / f"final-{force}"
                self.staged.mkdir(exist_ok=True)
                (self.staged / "result").write_bytes(b"complete")

                def race(path: Path) -> bool:
                    if path == self.final:
                        path.mkdir()
                        return False
                    return exists(path)

                with patch.object(Path, "exists", autospec=True, side_effect=race):
                    with self.assertRaisesRegex(ValueError, "already exists"):
                        fetching.publish(self.staged, self.final, force=force)
                self.assertEqual(list(self.final.iterdir()), [])
                self.assertEqual((self.staged / "result").read_bytes(), b"complete")
                self.final.rmdir()
