# Unit regressions for importing available Git history at an unchanged shallow HEAD.
# Executes only generated payload application in temporary repositories, without transport or CLI.
import shlex
import tempfile
import unittest
from pathlib import Path

from rbox import runner, submodules, transfer


class SyncHistoryTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / "source"
        self.source.mkdir()
        self.git(self.source, "init", "-q")
        for text in ("first", "second", "third"):
            (self.source / "file").write_text(text)
            self.git(self.source, "add", "file")
            self.git(self.source, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                     "commit", "-qm", text)
        self.head = self.git(self.source, "rev-parse", "HEAD").strip()
        self.shallow = self.root / "shallow"
        self.git(self.root, "clone", "-q", "--depth", "1", self.source.as_uri(), str(self.shallow))
        self.payload = self.root / "payload"
        self.payload.mkdir()
        for name in ("index.patch", "work.patch", "intent", "deleted", "submodules"):
            (self.payload / name).touch()
        self.destination = self.root / "destination"

    def git(self, directory: Path, *arguments: str) -> str:
        return runner.run(["git", *arguments], cwd=directory).check().stdout.decode()

    def apply(self, *, child: bool = False) -> None:
        if child:
            self.destination.mkdir(exist_ok=True)
            body = f"cd -- {shlex.quote(str(self.destination))}\n" + submodules.checkout()
        else:
            body = transfer.apply_payload(str(self.destination), self.head)
        source = f"payload={shlex.quote(str(self.payload))}\n" + body
        script = self.root / "apply.sh"
        script.write_text(source)
        result = runner.run(["/bin/bash", "-eu", str(script)]).check()
        self.assertEqual(result.stderr, b"")
        self.assertEqual(result.stdout, b"")

    def assert_history(self, directory: Path, count: int, shallow: bool) -> None:
        self.assertEqual(self.git(directory, "rev-parse", "HEAD").strip(), self.head)
        self.assertEqual(self.git(directory, "rev-list", "--count", "HEAD").strip(), str(count))
        self.assertEqual(self.git(directory, "rev-parse", "--is-shallow-repository").strip(),
                         str(shallow).lower())

    def test_full_sync_imports_missing_ancestors_when_head_already_matches(self) -> None:
        transfer.initial_bundle(self.shallow, self.payload)
        self.apply()
        self.assert_history(self.destination, 1, True)
        self.assertNotEqual(runner.run(["git", "cat-file", "-e", "HEAD^"],
                                      cwd=self.destination).code, 0)
        transfer.initial_bundle(self.source, self.payload)
        self.apply()
        self.assert_history(self.destination, 3, False)
        self.assertEqual(self.git(self.destination, "fsck", "--no-reflogs"), "")

    def test_full_submodule_sync_imports_missing_ancestors_at_unchanged_head(self) -> None:
        (self.payload / "submodules").write_bytes(b"child\0" + self.head.encode() + b"\0")
        payload = self.payload / "sub/0"
        payload.mkdir(parents=True)
        transfer.initial_bundle(self.shallow, payload)
        self.apply(child=True)
        child = self.destination / "child"
        self.assert_history(child, 1, True)
        self.assertNotEqual(runner.run(["git", "cat-file", "-e", "HEAD^"], cwd=child).code, 0)
        transfer.initial_bundle(self.source, payload)
        self.apply(child=True)
        self.assert_history(child, 3, False)
        self.assertEqual(self.git(child, "fsck", "--no-reflogs"), "")

    def test_full_from_shallow_source_preserves_available_boundary(self) -> None:
        transfer.initial_bundle(self.shallow, self.payload)
        self.apply()
        self.apply()
        self.assert_history(self.destination, 1, True)
