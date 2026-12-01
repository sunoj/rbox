# Source revision provenance for checkouts and installed archive releases.
# Exercises installer metadata and fail-closed revision validation without remote access.
import io
import runpy
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from rbox import ensure, runner

ROOT = Path(__file__).resolve().parents[1]
REVISION = "a" * 40


class SourceRevisionTests(unittest.TestCase):
    def test_installer_release_revision(self) -> None:
        installer = runpy.run_path(str(ROOT / "bin/install-local"))
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w") as contents:
            contents.add(ROOT / "rbox", arcname="rbox", filter=lambda item: (
                None if "__pycache__" in Path(item.name).parts else item))
        with tempfile.TemporaryDirectory() as directory:
            releases = Path(directory)
            with patch.object(runner, "run", side_effect=[
                runner.Result(0, archive.getvalue()), runner.Result(0),
            ]) as run:
                release = installer["prepare"](releases, REVISION)
            self.assertEqual(run.call_args_list[0].args[0][:3], ["git", "archive", REVISION])
            self.assertFalse((release / ".git").exists())
            result = runner.run([
                "python3", "-c",
                "from rbox.ensure import source_revision; "
                "import sys; sys.exit(0 if source_revision() == sys.argv[1] else 1)",
                REVISION,
            ], cwd=release)
            self.assertEqual(result.code, 0, result.stderr.decode())

    def test_recorded_revision_validation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch.object(ensure, "BOOTSTRAP", root / "bootstrap"), \
                    patch.object(runner, "run") as run:
                self.assertIsNone(ensure.source_revision())
                for value in ("invalid", "a" * 39, "a" * 65, "A" * 40, ""):
                    with self.subTest(value=value):
                        (root / "REVISION").write_text(value + "\n")
                        self.assertIsNone(ensure.source_revision())
                for value in (REVISION, "b" * 64):
                    (root / "REVISION").write_text(value + "\n")
                    self.assertEqual(ensure.source_revision(), value)
                (root / "REVISION").write_bytes(b"\xff")
                self.assertIsNone(ensure.source_revision())
                run.assert_not_called()

    def test_checkout_uses_git_even_with_recorded_revision(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".git").write_text("gitdir: worktree\n")
            (root / "REVISION").write_text("b" * 40 + "\n")
            with patch.object(ensure, "BOOTSTRAP", root / "bootstrap"), \
                    patch.object(runner, "run", return_value=runner.Result(0, REVISION.encode())):
                self.assertEqual(ensure.source_revision(), REVISION)
            with patch.object(ensure, "BOOTSTRAP", root / "bootstrap"), \
                    patch.object(runner, "run", return_value=runner.Result(1)):
                self.assertIsNone(ensure.source_revision())
