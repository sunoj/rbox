# Untracked payload contents, opt-in dispatch and remote application contracts.
# Uses unittest, local Git plumbing and fake transport; no remote/E2E execution.
import contextlib
import io
import os
import tarfile
import unittest
from pathlib import Path
from unittest.mock import patch

from rbox import cli, jobs, runner, transfer
from rbox.remote import Remote
import test_core


class UntrackedTests(unittest.TestCase):
    setUp = test_core.CoreTests.setUp

    def test_payload_includes_only_nonignored_untracked_files_outside_target(self) -> None:
        source, payload = self.root / "source", self.root / "payload"
        source.mkdir()
        payload.mkdir()
        runner.run(["git", "init", "-q", str(source)]).check()
        (source / ".gitignore").write_text("ignored\n")
        (source / "tracked").write_text("tracked\n")
        runner.run(["git", "add", ".gitignore", "tracked"], cwd=source).check()
        names = ["space name", "line\nbreak", "-option", ":(glob)*", "binary", "empty"]
        for name in [*names, "ignored", "target/build", "nested/target/build"]:
            path = source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"" if name == "empty" else b"\0payload\xff")
        (source / "-option").chmod(0o755)
        (source / "link").symlink_to("missing")
        transfer.prepare_untracked(source, payload)
        expected = {*names, "link"}
        manifest = (payload / "untracked").read_bytes().split(b"\0")[:-1]
        self.assertEqual({os.fsdecode(name) for name in manifest}, expected)
        with tarfile.open(payload / "untracked.tar") as archive:
            self.assertEqual(set(archive.getnames()), expected)
            self.assertTrue(archive.getmember("link").issym())
            self.assertEqual(archive.getmember("link").linkname, "missing")
            self.assertEqual(archive.getmember("-option").mode & 0o777, 0o755)
            for name in names:
                stream = archive.extractfile(name)
                assert stream is not None
                self.assertEqual(stream.read(), (source / name).read_bytes())
        status = runner.run(["git", "diff", "--cached", "--name-only"], cwd=source).check()
        self.assertEqual(status.stdout.splitlines(), [b".gitignore", b"tracked"])

    def test_sync_only_builds_untracked_payload_when_requested(self) -> None:
        for enabled in (False, True):
            results = [runner.Result(0, str(self.root).encode()), runner.Result(0, b"a" * 40),
                       runner.Result(0, b".git\n"), runner.Result(0), runner.Result(0)]
            with patch.object(transfer, "require", return_value="stamp"), \
                    patch("rbox.submodules.warn_uninitialized"), \
                    patch.object(runner, "run", side_effect=results), \
                    patch.object(runner, "pipeline", return_value=runner.Result(0)), \
                    patch.object(transfer, "prepare_bundle"), \
                    patch.object(transfer, "prepare_untracked") as prepare, \
                    patch.object(transfer, "send_payload"):
                transfer.sync(Remote(self.box), str(self.root), untracked=enabled)
            self.assertEqual(prepare.call_count, int(enabled))

    def test_untracked_archive_and_manifest_are_in_the_sent_payload(self) -> None:
        payload = self.root / "payload"
        payload.mkdir()
        (self.root / "new file").write_bytes(b"contents")
        with patch.object(runner, "run", return_value=runner.Result(0, b"new file\0")) as run:
            transfer.prepare_untracked(self.root, payload)
        self.assertEqual(run.call_args.args[0], ["git", "ls-files", "--others", "--exclude-standard", "-z"])
        remote = Remote(self.box)
        with patch.object(remote, "transfer", return_value=runner.Result(0)) as send, contextlib.redirect_stderr(io.StringIO()):
            transfer.send_payload(remote, "~/tree", "a" * 40, payload)
        self.assertEqual(send.call_args.kwargs["producers"][0][-2:], ["untracked", "untracked.tar"])

    def test_sync_and_exec_forward_untracked_flag(self) -> None:
        for action in ("sync", "exec"):
            command = ["--", "true"] if action == "exec" else []
            with patch.object(transfer, "sync", return_value="~/tree") as sync, patch.object(jobs, "start", return_value="a" * 32), patch.object(jobs, "follow", return_value=0), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(cli.main([action, "box-a", str(self.root), "--untracked", *command]), 0)
            self.assertTrue(sync.call_args.kwargs["untracked"])

    def test_checkout_cleans_previous_files_before_adding_literal_intent_paths(self) -> None:
        script = transfer.checkout("~/tree", "a" * 40)
        self.assertLess(script.index("git clean -qfdx -e target/"), script.index('tar -xf "$payload/untracked.tar"'))
        self.assertIn('xargs -0 -r git --literal-pathspecs add --intent-to-add -- < "$payload/untracked"', script)
        self.assertIn('if [ -f "$payload/untracked.tar" ]; then', script)
