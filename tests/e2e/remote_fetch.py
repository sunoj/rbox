# Remote-only fetch CLI flows with real archive subprocesses and isolated synthetic transport.
# Uses the workflow fixture on an authorized Linux box; stdlib only, no real box configuration.
import os
import platform
import shlex
import shutil
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import remote_workflow
from process_support import FixtureCase


@unittest.skipUnless(os.environ.get("RBOX_REMOTE_E2E") == "1" and platform.system() == "Linux",
                     "E2E execution requires explicit opt-in on the remote Linux box")
class RemoteFetch(FixtureCase):
    setUp = remote_workflow.RemoteWorkflow.setUp
    install_transport = remote_workflow.RemoteWorkflow.install_transport
    command = remote_workflow.RemoteWorkflow.command

    def test_file_into_directory_with_and_without_slash_and_force(self) -> None:
        source = self.box_home / "artifact"
        source.write_bytes(b"original")
        for suffix in ("", "/"):
            with self.subTest(suffix=suffix):
                destination = self.root / ("plain" if not suffix else "slash")
                destination.mkdir()
                local = str(destination) + suffix
                self.command("fetch", "box-a", "~/artifact", local).check()
                target = destination / "artifact"
                self.assertEqual(target.read_bytes(), b"original")
                source.write_bytes(b"replacement")
                refused = self.command("fetch", "box-a", "~/artifact", local)
                self.assertEqual(refused.code, 1)
                self.assertIn(b"already exists", refused.stderr)
                self.assertEqual(target.read_bytes(), b"original")
                self.command("fetch", "box-a", "~/artifact", local, "--force").check()
                self.assertEqual(target.read_bytes(), b"replacement")
                self.assertEqual(list(destination.iterdir()), [target])
                source.write_bytes(b"original")

    def test_remote_directory_lands_at_basename_and_never_replaces_directory(self) -> None:
        source = self.box_home / "artifact"
        source.mkdir()
        (source / "result").write_text("complete")
        destination = self.root / "download"
        destination.mkdir()
        self.command("fetch", "box-a", "~/artifact///", str(destination) + "/").check()
        self.assertEqual((destination / "artifact/result").read_text(), "complete")
        for options in ((), ("--force",)):
            refused = self.command("fetch", "box-a", "~/artifact", str(destination), *options)
            self.assertEqual(refused.code, 1)
        self.assertEqual((destination / "artifact/result").read_text(), "complete")

    def test_force_refuses_symlink_targets_and_preserves_referents(self) -> None:
        (self.box_home / "artifact").write_bytes(b"replacement")
        destination = self.root / "download"
        destination.mkdir()
        outside = self.root / "outside"
        outside.write_bytes(b"original")
        target = destination / "artifact"
        for referent in (outside, self.root / "missing", self.box_home):
            with self.subTest(referent=referent):
                target.symlink_to(referent)
                refused = self.command("fetch", "box-a", "~/artifact", str(destination), "--force")
                self.assertEqual(refused.code, 1)
                self.assertIn(b"symlink", refused.stderr)
                self.assertTrue(target.is_symlink())
                target.unlink()
        self.assertEqual(outside.read_bytes(), b"original")

    def test_symlink_destination_directory_resolves_and_protects_final_links(self) -> None:
        (self.box_home / "artifact").write_bytes(b"complete")
        directory = self.root / "directory"
        directory.mkdir()
        destination = self.root / "download"
        destination.symlink_to(directory, target_is_directory=True)
        for suffix in ("", "/"):
            with self.subTest(suffix=suffix):
                self.command("fetch", "box-a", "~/artifact", str(destination) + suffix).check()
                target = directory / "artifact"
                self.assertEqual(target.read_bytes(), b"complete")
                target.unlink()
        outside = self.root / "outside"
        outside.write_bytes(b"original")
        (directory / "artifact").symlink_to(outside)
        refused = self.command("fetch", "box-a", "~/artifact", str(destination) + "/", "--force")
        self.assertEqual(refused.code, 1)
        self.assertIn(b"symlink", refused.stderr)
        self.assertEqual(outside.read_bytes(), b"original")
        self.assertTrue(destination.is_symlink())

    def test_remote_archive_cannot_choose_another_final_name(self) -> None:
        (self.box_home / "victim").write_bytes(b"replacement")
        python = shutil.which("python3")
        self.assertIsNotNone(python)
        malicious = self.tools / "python3"
        # Only the archive producer is redirected; every other remote python3 call passes through.
        malicious.write_text("#!/bin/sh\n# Return a different archive root than requested.\n"
                             'case "$2" in *CheckedTarFile*) '
                             f'exec {shlex.quote(str(python))} "$1" "$2" "$HOME" victim;; esac\n'
                             f'exec {shlex.quote(str(python))} "$@"\n')
        malicious.chmod(0o700)
        destination = self.root / "download"
        destination.mkdir()
        victim = destination / "victim"
        victim.write_bytes(b"original")
        for options in ((), ("--force",)):
            with self.subTest(options=options):
                result = self.command("fetch", "box-a", "~/artifact", str(destination), *options)
                self.assertEqual(result.code, 1)
                self.assertIn(b"basename", result.stderr)
                self.assertEqual(victim.read_bytes(), b"original")
                self.assertEqual(list(destination.iterdir()), [victim])

    def test_trailing_slash_requires_an_existing_directory(self) -> None:
        (self.box_home / "artifact").write_bytes(b"complete")
        destination = self.root / "missing"
        result = self.command("fetch", "box-a", "~/artifact", str(destination) + "/")
        self.assertEqual(result.code, 1)
        self.assertIn(b"existing directory", result.stderr)
        self.assertFalse(destination.exists())

    def test_remote_home_basename_and_filesystem_root_refusal(self) -> None:
        destination = self.root / "download"
        destination.mkdir()
        self.command("fetch", "box-a", "~", str(destination)).check()
        self.assertEqual((destination / "box/.rbox/stamp").read_bytes(),
                         (self.box_home / ".rbox/stamp").read_bytes())
        result = self.command("fetch", "box-a", "///", str(self.root / "root-copy"))
        self.assertEqual(result.code, 1)
        self.assertIn(b"Cannot fetch filesystem root", result.stderr)
        self.assertFalse((self.root / "root-copy").exists())


if __name__ == "__main__":
    if os.environ.get("RBOX_REMOTE_E2E") != "1" or platform.system() != "Linux":
        raise SystemExit("Run this suite only on the authorized remote Linux box")
    unittest.main()
