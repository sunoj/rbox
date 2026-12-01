# Fetch destination regressions through the CLI and substitutable transport runner.
# Uses stdlib archives and temporary files; never contacts a box or launches subprocesses.
import contextlib
import errno
import io
import os
import tarfile
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

from rbox import archives, cli, runner
from rbox.config import Box, BoxName
from rbox.remote import Remote


class FetchDestinationTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.destination = self.root / "out"
        self.content = b"complete replacement"
        self.payload = self.archive()

    def archive(self, *, directory: bool = False) -> bytes:
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            if directory:
                member = tarfile.TarInfo("artifact")
                member.type = tarfile.DIRTYPE
                archive.addfile(member)
            member = tarfile.TarInfo("artifact/result" if directory else "artifact")
            member.size = len(self.content)
            archive.addfile(member, io.BytesIO(self.content))
        return buffer.getvalue()

    def invoke(self, local: str | None = None, *, force: bool = False,
               source: str = "~/artifact", contacted: bool = True,
               on_receive: Callable[[], None] | None = None) -> tuple[int, str]:
        def receive(commands: list[list[str]], *, output: Path, **kwargs: object) -> runner.Result:
            self.assertEqual(commands, [["ssh", "box-a", "bash -s"]])
            self.assertIn(archives.STREAM.encode(), kwargs["data"])
            output.write_bytes(self.payload)
            if on_receive is not None:
                on_receive()
            return runner.Result(0)

        stderr = io.StringIO()
        args = ["fetch", "box-a", source, local if local is not None else str(self.destination)]
        if force:
            args.append("--force")
        with patch.object(cli, "load", return_value=[Box(BoxName("box-a"))]), patch.object(
                Remote, "prepare", return_value=["ssh", "box-a"]), patch.object(
                runner, "pipeline", side_effect=receive) as transport, patch.object(
                runner, "run", side_effect=AssertionError("unexpected subprocess")), \
                contextlib.redirect_stderr(stderr):
            code = cli.main(args)
        self.assertEqual(transport.call_count, int(contacted))
        return code, stderr.getvalue()

    def test_existing_directory_receives_remote_basename(self) -> None:
        self.destination.mkdir()
        self.assertEqual(self.invoke(), (0, ""))
        self.assertEqual((self.destination / "artifact").read_bytes(), self.content)

    def test_existing_directory_with_trailing_slash_receives_remote_basename(self) -> None:
        self.destination.mkdir()
        self.assertEqual(self.invoke(str(self.destination) + "/"), (0, ""))
        self.assertEqual((self.destination / "artifact").read_bytes(), self.content)

    def test_missing_directory_with_trailing_slash_is_refused(self) -> None:
        code, error = self.invoke(str(self.destination) + "/", contacted=False)
        self.assertEqual(code, 1)
        self.assertIn("directory", error)
        self.assertFalse(self.destination.exists())

    def test_file_with_trailing_slash_is_refused_even_with_force(self) -> None:
        self.destination.write_bytes(b"old")
        code, error = self.invoke(str(self.destination) + "/", force=True, contacted=False)
        self.assertEqual(code, 1)
        self.assertIn("directory", error)
        self.assertEqual(self.destination.read_bytes(), b"old")

    def test_existing_file_inside_directory_is_refused_before_transport(self) -> None:
        self.destination.mkdir()
        target = self.destination / "artifact"
        target.write_bytes(b"old")
        self.assertEqual(self.invoke(contacted=False),
                         (1, "rbox: fetch destination already exists\n"))
        self.assertEqual(target.read_bytes(), b"old")

    def test_existing_exact_file_is_refused_before_transport(self) -> None:
        self.destination.write_bytes(b"old")
        self.assertEqual(self.invoke(contacted=False),
                         (1, "rbox: fetch destination already exists\n"))
        self.assertEqual(self.destination.read_bytes(), b"old")

    def test_force_replaces_file_atomically_from_same_directory(self) -> None:
        self.destination.write_bytes(b"old")
        replace = os.replace

        def publish(source: str, destination: Path) -> None:
            self.assertEqual(Path(source).parent, destination.parent)
            self.assertEqual(Path(source).read_bytes(), self.content)
            self.assertEqual(destination.read_bytes(), b"old")
            replace(source, destination)

        with patch.object(os, "replace", side_effect=publish) as rename:
            self.assertEqual(self.invoke(force=True), (0, ""))
        rename.assert_called_once()
        self.assertEqual(self.destination.read_bytes(), self.content)
        self.assertEqual(list(self.root.iterdir()), [self.destination])

    def test_force_replaces_file_inside_existing_directory(self) -> None:
        self.destination.mkdir()
        target = self.destination / "artifact"
        target.write_bytes(b"old")
        self.assertEqual(self.invoke(force=True), (0, ""))
        self.assertEqual(target.read_bytes(), self.content)

    def test_force_refuses_directory_at_final_path(self) -> None:
        self.destination.mkdir()
        target = self.destination / "artifact"
        target.mkdir()
        code, error = self.invoke(force=True, contacted=False)
        self.assertEqual(code, 1)
        self.assertIn("regular file", error)
        self.assertTrue(target.is_dir())

    def test_force_refuses_symlink_targets_including_dangling_and_directory(self) -> None:
        outside = self.root / "outside"
        outside.write_bytes(b"old")
        directory = self.root / "directory"
        directory.mkdir()
        for target in (outside, self.root / "missing"):
            with self.subTest(target=target):
                self.destination.symlink_to(target)
                code, error = self.invoke(force=True, contacted=False)
                self.assertEqual(code, 1)
                self.assertIn("symlink", error)
                self.assertTrue(self.destination.is_symlink())
                self.destination.unlink()
        self.assertEqual(outside.read_bytes(), b"old")
        self.assertEqual(list(directory.iterdir()), [])

    def test_symlink_to_existing_directory_is_resolved(self) -> None:
        directory = self.root / "directory"
        directory.mkdir()
        self.destination.symlink_to(directory, target_is_directory=True)
        for suffix in ("", "/"):
            with self.subTest(suffix=suffix):
                self.assertEqual(self.invoke(str(self.destination) + suffix), (0, ""))
                target = directory / "artifact"
                self.assertEqual(target.read_bytes(), self.content)
                target.unlink()
        self.assertTrue(self.destination.is_symlink())

    def test_symlink_final_file_inside_resolved_directory_is_refused(self) -> None:
        directory = self.root / "directory"
        directory.mkdir()
        self.destination.symlink_to(directory, target_is_directory=True)
        outside = self.root / "outside"
        outside.write_bytes(b"old")
        (directory / "artifact").symlink_to(outside)
        code, error = self.invoke(force=True, contacted=False)
        self.assertEqual(code, 1)
        self.assertIn("symlink", error)
        self.assertEqual(outside.read_bytes(), b"old")

    def test_fetch_without_hard_links_succeeds_and_refuses_existing_file(self) -> None:
        with patch.object(os, "link", side_effect=OSError(errno.ENOTSUP, "unsupported")):
            self.assertEqual(self.invoke(), (0, ""))
            self.assertEqual(self.destination.read_bytes(), self.content)
            self.assertEqual(self.invoke(contacted=False),
                             (1, "rbox: fetch destination already exists\n"))
        self.assertEqual(self.destination.read_bytes(), self.content)

    def test_archive_root_must_match_requested_basename_before_publication(self) -> None:
        for into_directory in (False, True):
            for force in (False, True):
                with self.subTest(into_directory=into_directory, force=force):
                    self.destination = self.root / f"out-{into_directory}-{force}"
                    if into_directory:
                        self.destination.mkdir(exist_ok=True)
                        victim = self.destination / "artifact"
                        victim.write_bytes(b"old")
                    code, error = self.invoke(source="~/requested", force=force)
                    self.assertEqual(code, 1)
                    self.assertIn("basename", error)
                    if into_directory:
                        self.assertEqual(victim.read_bytes(), b"old")
                        self.assertEqual(list(self.destination.iterdir()), [victim])
                    else:
                        self.assertFalse(self.destination.exists())

    def test_force_refuses_symlink_inside_destination_directory(self) -> None:
        self.destination.mkdir()
        outside = self.root / "outside"
        outside.write_bytes(b"old")
        target = self.destination / "artifact"
        target.symlink_to(outside)
        code, error = self.invoke(force=True, contacted=False)
        self.assertEqual(code, 1)
        self.assertIn("symlink", error)
        self.assertEqual(outside.read_bytes(), b"old")
        self.assertTrue(target.is_symlink())

    def test_remote_directory_lands_inside_existing_directory(self) -> None:
        self.payload = self.archive(directory=True)
        self.destination.mkdir()
        self.assertEqual(self.invoke(source="~/artifact/"), (0, ""))
        self.assertEqual((self.destination / "artifact/result").read_bytes(), self.content)

    def test_remote_home_uses_basename_from_archive(self) -> None:
        self.payload = self.archive(directory=True)
        self.destination.mkdir()
        for source in ("~", "~/", ""):
            with self.subTest(source=source):
                destination = self.destination / str(len(source))
                destination.mkdir()
                self.assertEqual(self.invoke(str(destination), source=source), (0, ""))
                self.assertEqual((destination / "artifact/result").read_bytes(), self.content)

    def test_file_created_during_transfer_is_not_overwritten(self) -> None:
        def create() -> None:
            self.destination.write_bytes(b"other writer")

        code, error = self.invoke(on_receive=create)
        self.assertEqual(code, 1)
        self.assertIn("already exists", error)
        self.assertEqual(self.destination.read_bytes(), b"other writer")

    def test_force_rechecks_symlink_created_during_transfer(self) -> None:
        outside = self.root / "outside"
        outside.write_bytes(b"old")

        def redirect() -> None:
            self.destination.symlink_to(outside)

        code, error = self.invoke(force=True, on_receive=redirect)
        self.assertEqual(code, 1)
        self.assertIn("symlink", error)
        self.assertEqual(outside.read_bytes(), b"old")
        self.assertTrue(self.destination.is_symlink())

    def test_force_does_not_replace_file_with_remote_directory(self) -> None:
        self.payload = self.archive(directory=True)
        self.destination.write_bytes(b"old")
        code, error = self.invoke(force=True)
        self.assertEqual(code, 1)
        self.assertIn("directory", error)
        self.assertEqual(self.destination.read_bytes(), b"old")
        self.assertEqual(list(self.root.iterdir()), [self.destination])

    def test_force_corrupt_archive_preserves_old_file_and_cleans_staging(self) -> None:
        self.destination.write_bytes(b"old")
        self.payload = self.payload[:-8]
        code, error = self.invoke(force=True)
        self.assertEqual(code, 1)
        self.assertIn("corrupt", error)
        self.assertEqual(self.destination.read_bytes(), b"old")
        self.assertEqual(list(self.root.iterdir()), [self.destination])

    def test_dot_basename_cannot_escape_existing_directory(self) -> None:
        self.destination.mkdir()
        for source in ("/", "~/artifact/..", "~/artifact/."):
            with self.subTest(source=source):
                code, _ = self.invoke(source=source, contacted=False)
                self.assertEqual(code, 1)
        self.assertEqual(list(self.destination.iterdir()), [])
