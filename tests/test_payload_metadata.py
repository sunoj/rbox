# Archive producer regressions for real filesystem xattrs and AppleDouble metadata.
# Exercises sync, fetch, untracked, task and ensure payloads through the runner seam.
import contextlib
import gzip
import io
import os
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from rbox import hiboss, runner, transfer
from rbox.config import Box, BoxName
from rbox.remote import Remote
from rbox.tasks import snapshot
from rbox.tasks.files import digest


class PayloadMetadataTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / "source"
        self.source.mkdir()
        self.file = self.source / "fixture.txt"
        self.file.write_bytes(b"fixture content")
        self.payload = self.root / "payload"
        self.payload.mkdir()
        self.remote = Mock(spec=Remote)
        self.remote.box = Box(BoxName("box-a"))

    def add_xattr(self, path: Path) -> None:
        if sys.platform == "darwin":
            result = runner.run(["xattr", "-w", "com.apple.rbox-test", "fixture", str(path)])
            if result.code:
                self.skipTest("filesystem does not allow xattrs")
            self.assertEqual(runner.run(["xattr", "-p", "com.apple.rbox-test", str(path)]).check().stdout,
                             b"fixture\n")
        elif hasattr(os, "setxattr"):
            try:
                os.setxattr(path, "user.rbox-test", b"fixture")
            except OSError as error:
                self.skipTest(f"filesystem does not allow xattrs: {error.strerror}")
            self.assertEqual(os.getxattr(path, "user.rbox-test"), b"fixture")
        else:
            self.skipTest("platform has no xattr writer")

    def assert_clean_archive(self, data: bytes, names: list[str]) -> None:
        raw = gzip.decompress(data) if data.startswith(b"\x1f\x8b") else data
        with tarfile.open(fileobj=io.BytesIO(raw)) as archive:
            self.assertEqual(archive.getnames(), names)
            for member in archive:
                self.assertFalse(any("xattr" in key.lower() or key.startswith("SCHILY.")
                                     for key in member.pax_headers), member.pax_headers)
        self.assertNotIn(b"LIBARCHIVE.xattr", raw)
        self.assertNotIn(b"SCHILY.xattr", raw)
        self.assertNotIn(b"com.apple.", raw)
        self.assertFalse(any(Path(name).name.startswith("._") for name in names))

    def sync_archive(self) -> bytes:
        def send(command: str, *, data: bytes, producers: list[list[str]],
                 timeout: float) -> runner.Result:
            result = runner.run(producers[0], data=data).check()
            self.assertEqual(result.stdout[:len(data)], data)
            self.archive = result.stdout[len(data):]
            return runner.Result(0)

        self.remote.transfer.side_effect = send
        with patch.object(transfer, "checkout", return_value="fixture script\n"), \
                contextlib.redirect_stderr(io.StringIO()):
            transfer.send_payload(self.remote, "~/tree", "a" * 40, self.source)
        return self.archive

    def test_sync_payload_omits_xattrs_and_appledouble(self) -> None:
        self.add_xattr(self.file)
        self.add_xattr(self.source)
        data = self.sync_archive()
        self.assert_clean_archive(data, ["fixture.txt"])
        with tarfile.open(fileobj=io.BytesIO(data)) as archive:
            self.assertEqual(archive.extractfile("fixture.txt").read(), b"fixture content")

    def test_sync_payload_preserves_nested_files_modes_long_names_and_symlinks(self) -> None:
        nested = self.source / "nested"
        nested.mkdir()
        long_name = "x" * 120
        (nested / long_name).write_bytes(b"nested content")
        self.file.chmod(0o755)
        (self.source / "link").symlink_to("fixture.txt")
        data = self.sync_archive()
        self.assert_clean_archive(data, ["fixture.txt", "link", "nested", "nested/" + long_name])
        with tarfile.open(fileobj=io.BytesIO(data)) as archive:
            self.assertEqual(archive.getmember("fixture.txt").mode, 0o755)
            self.assertTrue(archive.getmember("link").issym())
            self.assertEqual(archive.getmember("link").linkname, "fixture.txt")
            self.assertEqual(archive.extractfile("nested/" + long_name).read(), b"nested content")

    def test_sync_payload_extracts_with_native_tar_without_warnings(self) -> None:
        self.add_xattr(self.file)
        destination = self.root / "extracted"
        destination.mkdir()
        result = runner.run(["tar", "-xzf", "-", "-C", str(destination)],
                            data=self.sync_archive()).check()
        self.assertEqual(result.stderr, b"")
        self.assertEqual([path.name for path in destination.iterdir()], ["fixture.txt"])
        self.assertEqual((destination / "fixture.txt").read_bytes(), self.file.read_bytes())

    def test_fetch_producer_omits_xattrs_and_appledouble(self) -> None:
        self.add_xattr(self.file)

        def receive(command: str, *, data: bytes, output: Path, timeout: float) -> runner.Result:
            result = runner.run(["bash", "-s"], data=data).check()
            self.assert_clean_archive(result.stdout, ["fixture.txt"])
            output.write_bytes(result.stdout)
            return runner.Result(0)

        self.remote.transfer.side_effect = receive
        destination = self.root / "fetched"
        self.assertEqual(transfer.fetch(self.remote, str(self.file), str(destination)), 0)
        self.assertEqual(destination.read_bytes(), self.file.read_bytes())

    def test_fetch_directory_preserves_nested_content_and_quoted_names(self) -> None:
        name = "quote ' file.txt"
        (self.source / name).write_bytes(b"quoted content")
        self.add_xattr(self.source / name)

        def receive(command: str, *, data: bytes, output: Path, timeout: float) -> runner.Result:
            result = runner.run(["bash", "-s"], data=data).check()
            self.assert_clean_archive(result.stdout, ["source", "source/fixture.txt", "source/" + name])
            output.write_bytes(result.stdout)
            return runner.Result(0)

        self.remote.transfer.side_effect = receive
        destination = self.root / "fetched"
        self.assertEqual(transfer.fetch(self.remote, str(self.source), str(destination)), 0)
        self.assertEqual((destination / name).read_bytes(), b"quoted content")

    def untracked_archive(self) -> bytes:
        with patch.object(runner, "run", return_value=runner.Result(0, b"fixture.txt\0")):
            transfer.prepare_untracked(self.source, self.payload)
        return (self.payload / "untracked.tar").read_bytes()

    def test_untracked_default_pax_tarfile_ignores_xattrs(self) -> None:
        before = self.untracked_archive()
        self.add_xattr(self.file)
        after = self.untracked_archive()
        self.assert_clean_archive(after, ["fixture.txt"])
        self.assertEqual(before, after)

    def test_task_payload_digest_is_unchanged_by_xattrs(self) -> None:
        target = self.root / "task"
        target.mkdir()
        (target / "spec.json").write_text("{}")
        (target / "stamp-components.json").write_text("{}")
        callback = target / "callback.json"
        callback.write_text("{}")
        runtime_root = self.root / "runtime"
        (runtime_root / "rbox/tasks").mkdir(parents=True)
        runtime_file = runtime_root / "rbox/fixture.py"
        runtime_file.write_text("# fixture runtime\n")
        self.untracked_archive()
        mtimes = {path: path.stat().st_mtime_ns for path in self.payload.iterdir()}
        with patch.object(snapshot, "__file__", str(runtime_root / "rbox/tasks/snapshot.py")), \
                patch("time.time", return_value=1_700_000_000):
            package = snapshot.package_payload(target, self.payload, callback)
            before = digest(package)
            self.add_xattr(self.file)
            self.add_xattr(runtime_file)
            self.add_xattr(target / "spec.json")
            self.add_xattr(callback)
            self.untracked_archive()
            # Both builds use identical file mtimes and gzip time; only xattrs differ.
            for path, mtime in mtimes.items():
                os.utime(path, ns=(mtime, mtime))
            self.add_xattr(self.payload / "untracked.tar")
            self.add_xattr(self.payload / "untracked")
            package = snapshot.package_payload(target, self.payload, callback)
            self.assertEqual(digest(package), before)
        self.assert_clean_archive(package.read_bytes(), [
            "spec.json", "callback.json", "runtime/rbox/fixture.py", "runtime/stamp-components.json",
            "input/untracked", "input/untracked.tar"])

    def test_ensure_byte_payload_ignores_source_xattrs(self) -> None:
        before = hiboss.Environment({"hiboss": self.file.read_bytes()})
        self.add_xattr(self.file)
        after = hiboss.Environment({"hiboss": self.file.read_bytes()})
        with patch("time.time", return_value=1_700_000_000):
            data = hiboss.payload(after)
            self.assertEqual(hiboss.payload(before), data)
        self.assert_clean_archive(data, ["hiboss"])


if __name__ == "__main__":
    unittest.main()
