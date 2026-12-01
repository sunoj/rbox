# Hermetic receiver tests for complete durable uploads and confined archive extraction.
# Exercises stdlib files, streams and isolated bootstrap; no transport or Linux worker execution.
import ast
import hashlib
import io
import shlex
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from rbox.tasks import client, receive
from rbox.tasks.model import Record, Spec


class TaskReceiveTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def upload(self, data: bytes, size: int, expected: str) -> None:
        (self.root / "payload").write_bytes(data)
        receive.receive(self.root / "payload", size, expected)

    def test_truncated_upload_is_not_accepted(self) -> None:
        with self.assertRaisesRegex(ValueError, "Incomplete"):
            self.upload(b"short", 10, hashlib.sha256(b"short").hexdigest())

    def test_wrong_digest_is_not_accepted(self) -> None:
        with self.assertRaisesRegex(ValueError, "digest or size mismatch"):
            self.upload(b"wrong", 5, hashlib.sha256(b"right").hexdigest())

    def test_trailing_bytes_are_not_accepted(self) -> None:
        with self.assertRaisesRegex(ValueError, "digest or size mismatch"):
            self.upload(b"extra", 4, hashlib.sha256(b"extr").hexdigest())

    def test_complete_upload_is_preserved(self) -> None:
        data = b"complete fixture"
        self.upload(data, len(data), hashlib.sha256(data).hexdigest())
        self.assertEqual((self.root / "payload").read_bytes(), data)

    def test_receive_hashes_chunks_without_file_digest(self) -> None:
        data = b"fixture" * receive.CHUNK_SIZE
        with patch.object(hashlib, "file_digest", side_effect=AssertionError("Unavailable on box")):
            self.upload(data, len(data), hashlib.sha256(data).hexdigest())

    def archive(self, name: str, kind: bytes = tarfile.REGTYPE) -> Path:
        path = self.root / "archive.tar.gz"
        with tarfile.open(path, "w:gz") as stream:
            member = tarfile.TarInfo(name)
            member.type = kind
            stream.addfile(member, io.BytesIO())
        return path

    def test_archive_cannot_escape_the_task_object(self) -> None:
        with self.assertRaisesRegex(ValueError, "Unsafe"):
            receive.unpack(self.archive("input/../../escape"), self.root)
        self.assertFalse((self.root.parent / "escape").exists())

    def test_archive_links_are_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "Unsafe"):
            receive.unpack(self.archive("input/link", tarfile.SYMTYPE), self.root)

    def test_inbox_parent_symlink_is_rejected(self) -> None:
        actual = self.root / "actual"
        actual.mkdir()
        linked = self.root / "linked"
        linked.symlink_to(actual, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "symlink"):
            receive.validate_root(linked / "inbox", "a" * 32)

    def test_inlined_receiver_bootstraps_without_rbox_and_parses_python39(self) -> None:
        spec = Spec("a" * 32, "box-a", "builder", "demo", "b" * 40, ("true",), (),
                    1, "c" * 64, 0, 1)
        record = Record(spec, "d" * 64, "RUNNING")
        source = shlex.split(client.endpoint("inspect", record, "0", "", "RUNNING", "no-kick"))[2]
        ast.parse(source, feature_version=(3, 9))
        source = source.rsplit('\nif __name__ == "__main__":', 1)[0]
        isolated = ("import builtins,sys; original=builtins.__import__; "
                    "builtins.__import__=lambda name,*args,**kwargs: "
                    "(_ for _ in ()).throw(AssertionError(name)) if name=='rbox' "
                    "or name.startswith('rbox.') else original(name,*args,**kwargs); "
                    "exec(compile(sys.stdin.read(),'<receiver>','exec'),{'__name__':'__main__'})")
        process = subprocess.run([sys.executable, "-I", "-c", isolated], input=source.encode(),
                                 capture_output=True, check=False)
        self.assertEqual(process.returncode, 0, process.stderr)


if __name__ == "__main__":
    unittest.main()
