# Remote-only sync recovery E2E tests with real Git history and synthetic transport.
# Reuses the workflow fixture; requires explicit opt-in on a Linux test box.
import os
import platform
import shlex
import shutil
import unittest
from pathlib import Path

import remote_workflow
from process_support import FixtureCase
from rbox import runner

FIXED = ("--to", "~/.rbox/work/tree")


@unittest.skipUnless(os.environ.get("RBOX_REMOTE_E2E") == "1" and platform.system() == "Linux",
                     "E2E execution requires explicit opt-in on the remote Linux box")
class RemoteSyncRetry(FixtureCase):
    setUp = remote_workflow.RemoteWorkflow.setUp
    install_transport = remote_workflow.RemoteWorkflow.install_transport
    command = remote_workflow.RemoteWorkflow.command
    prepare_tree = remote_workflow.RemoteWorkflow.prepare_tree
    commit = remote_workflow.RemoteWorkflow.commit

    def git(self, tree: Path, *arguments: str) -> runner.Result:
        return runner.run(["git", *arguments], cwd=tree)

    def diverged_tree(self) -> tuple[Path, Path]:
        tree = self.prepare_tree()
        first = self.git(tree, "rev-parse", "HEAD").check().stdout.decode().strip()
        self.commit(tree, "Second fixture")
        previous = self.git(tree, "rev-parse", "HEAD").check().stdout.decode().strip()
        self.command("sync", "box-a", str(tree), *FIXED).check()
        remote_tree = self.box_home / ".rbox/work/tree"
        self.git(tree, "checkout", "-q", "--detach", first).check()
        (tree / "tracked.txt").write_text("diverged commit")
        self.commit(tree, "Diverged fixture")
        bundle = self.root / "incremental.bundle"
        self.git(tree, "bundle", "create", str(bundle), previous + "..HEAD").check()
        verify = self.git(remote_tree, "bundle", "verify", str(bundle))
        self.assertNotEqual(verify.code, 0)
        self.assertIn(b"Repository lacks these prerequisite commits:", verify.stderr)
        self.assertIn(first.encode(), verify.stderr)
        return tree, remote_tree

    def assert_final_checkout(self, tree: Path, remote_tree: Path) -> None:
        for arguments in (("rev-parse", "HEAD"), ("status", "--porcelain", "-z", "-uno"),
                          ("rev-list", "--count", "HEAD")):
            self.assertEqual(self.git(tree, *arguments).check().stdout,
                             self.git(remote_tree, *arguments).check().stdout)
        self.assertEqual(self.git(remote_tree, "rev-parse", "--is-shallow-repository").check().stdout,
                         b"false\n")

    def test_missing_prerequisite_recovers_history_edits_and_cache(self) -> None:
        tree, remote_tree = self.diverged_tree()
        (tree / "tracked.txt").write_text("staged edit")
        self.git(tree, "add", "tracked.txt").check()
        (tree / "tracked.txt").write_text("unstaged edit")
        (remote_tree / "target").mkdir()
        (remote_tree / "target/cache").write_text("keep")
        result = self.command("sync", "box-a", str(tree), *FIXED, "--untracked").check()
        self.assertEqual(result.stderr.count(b"retrying once with full bundle"), 1)
        self.assertIn(b"prerequisite commits", result.stderr)
        self.assertEqual(result.stderr.count(b"sync: bundle "), 2)
        self.git(tree, "add", "-N", "untracked.txt").check()
        self.assert_final_checkout(tree, remote_tree)
        self.assertEqual((remote_tree / "tracked.txt").read_text(), "unstaged edit")
        self.assertEqual((remote_tree / "untracked.txt").read_text(), "excluded")
        self.assertEqual((remote_tree / "target/cache").read_text(), "keep")

    def test_second_fetch_failure_is_nonzero_and_exec_does_not_run(self) -> None:
        tree, remote_tree = self.diverged_tree()
        old_head = self.git(remote_tree, "rev-parse", "HEAD").check().stdout
        actual_git = shutil.which("git")
        assert actual_git is not None
        attempts = self.box_home / "fetch-attempts"
        executable = self.tools / "git"
        executable.write_text(f'''#!/bin/sh
# Fail the second bundle import after the real missing-prerequisite failure.
if [ "$1" = bundle ] && [ "$2" = unbundle ]; then
    if [ -f {shlex.quote(str(attempts))} ]; then
        echo fetch >> {shlex.quote(str(attempts))}
        echo 'full fetch failed fixture' >&2
        exit 1
    fi
    echo fetch > {shlex.quote(str(attempts))}
fi
exec {shlex.quote(actual_git)} "$@"
''')
        executable.chmod(0o700)
        result = self.command("exec", "box-a", str(tree), *FIXED, "--",
                              "sh", "-c", 'touch "$HOME/job-started"')
        self.assertEqual(result.code, 1)
        self.assertIn(b"full fetch failed fixture", result.stderr)
        self.assertEqual(result.stderr.count(b"retrying once with full bundle"), 1)
        self.assertEqual(attempts.read_text().splitlines(), ["fetch", "fetch"])
        self.assertEqual(self.git(remote_tree, "rev-parse", "HEAD").check().stdout, old_head)
        self.assertFalse((self.box_home / "job-started").exists())
        self.assertFalse((self.box_home / ".rbox/jobs").exists())

    def test_rewind_to_ancestor_missing_on_shallow_box_recovers(self) -> None:
        tree = self.prepare_tree()
        first = self.git(tree, "rev-parse", "HEAD").check().stdout.decode().strip()
        self.commit(tree, "Second fixture")
        self.command("sync", "box-a", str(tree), *FIXED).check()
        remote_tree = self.box_home / ".rbox/work/tree"
        self.assertNotEqual(self.git(remote_tree, "cat-file", "-e", first + "^{commit}").code, 0)
        self.git(tree, "checkout", "-q", "--detach", first).check()
        result = self.command("sync", "box-a", str(tree), *FIXED).check()
        self.assertIn(b"bundle 0 bytes (no bundle)", result.stderr)
        self.assertIn(b"target commit", result.stderr)
        self.assertEqual(result.stderr.count(b"retrying once with full bundle"), 1)
        self.assert_final_checkout(tree, remote_tree)


if __name__ == "__main__":
    if os.environ.get("RBOX_REMOTE_E2E") != "1" or platform.system() != "Linux":
        raise SystemExit("Run this suite only on the authorized remote Linux box")
    unittest.main()
