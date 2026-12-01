# Hermetic fetch regressions for files changing while the stdlib producer reads them.
# Runs the real shell producer through runner with deterministic tarfile hooks; no remote calls.
import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from rbox import archives, runner, transfer
from rbox.remote import Remote


HOOK = '''import os, sys, tarfile
from pathlib import Path
from typing import BinaryIO
original_addfile = tarfile.TarFile.addfile
def changing_addfile(archive: tarfile.TarFile, member: tarfile.TarInfo,
                     fileobj: BinaryIO | None = None) -> None:
    if member.isfile():
        path = Path(sys.argv[1]) / member.name
        before = os.lstat(path)
        MUTATION
    return original_addfile(archive, member, fileobj)
tarfile.TarFile.addfile = changing_addfile
'''


class ArchiveChangeTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / "source"
        self.source.mkdir()
        self.file = self.source / "fixture.txt"
        self.file.write_bytes(b"fixture content")
        self.destination = self.root / "fetched"
        self.remote = Mock(spec=Remote)

    def assert_fetch_failure(self, mutation: str, *, directory: bool = False,
                             diagnostic: bool = True) -> None:
        results: list[runner.Result] = []

        def receive(command: str, *, data: bytes, output: Path, timeout: float) -> runner.Result:
            self.assertEqual(command, "bash -s")
            result = runner.run(["bash", "-s"], data=data)
            results.append(result)
            output.write_bytes(result.stdout)
            return result

        source = self.source if directory else self.file
        stream = HOOK.replace("MUTATION", mutation.replace("\n", "\n        ")) + archives.STREAM
        self.remote.transfer.side_effect = receive
        with patch.object(archives, "STREAM", stream), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(RuntimeError):
                transfer.fetch(self.remote, str(source), str(self.destination))
        self.assertEqual(len(results), 1)
        self.assertNotEqual(results[0].code, 0)
        if diagnostic:
            name = "source/fixture.txt" if directory else "fixture.txt"
            self.assertEqual(results[0].stderr, f"{name}: file changed as we read it\n".encode())
        self.assertFalse(self.destination.exists())
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), ["source"])

    def test_growing_file_fails_fetch_without_publishing_prefix(self) -> None:
        self.assert_fetch_failure('with path.open("ab") as changed:\n    changed.write(b" appended")')

    def test_growing_nested_file_fails_directory_fetch(self) -> None:
        self.assert_fetch_failure('with path.open("ab") as changed:\n    changed.write(b" appended")',
                                  directory=True)

    def test_growth_with_unchanged_mtime_still_fails_fetch(self) -> None:
        self.assert_fetch_failure('with path.open("ab") as changed:\n    changed.write(b" appended")\n'
                                  'os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))')

    def test_same_size_file_with_changed_mtime_fails_fetch(self) -> None:
        self.assert_fetch_failure('os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000))')

    def test_shrinking_file_still_fails_fetch_without_destination(self) -> None:
        self.assert_fetch_failure('path.write_bytes(b"short")', diagnostic=False)
