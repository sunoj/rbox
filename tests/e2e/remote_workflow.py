# Remote-only CLI E2E tests using an isolated synthetic Tailscale transport.
# Run on the authorized Linux box with RBOX_REMOTE_E2E=1; stdlib only.
import json
import os
import platform
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
from rbox import runner
import workflow_transport
from process_support import FixtureCase, cleanup_homes


@unittest.skipUnless(os.environ.get("RBOX_REMOTE_E2E") == "1" and platform.system() == "Linux",
                     "E2E execution requires explicit opt-in on the remote Linux box")
class RemoteWorkflow(FixtureCase):
    waitfor = staticmethod(workflow_transport.waitfor)

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="rbox-e2e-"))
        self.local_home = self.root / "client"
        self.box_home = self.root / "box"
        self.addCleanup(cleanup_homes, self.root, (self.box_home, self.local_home))
        self.tools = self.root / "bin"
        for path in (self.local_home, self.box_home / ".rbox", self.tools):
            path.mkdir(parents=True)
        self.config = self.root / "boxes.toml"
        self.config.write_text('[[box]]\nname="box-a"\n')
        self.environment = dict(os.environ, HOME=str(self.local_home),
                                XDG_CONFIG_HOME=str(self.local_home / "config"),
                                XDG_STATE_HOME=str(self.local_home / "state"),
                                RBOX_CONFIG=str(self.config),
                                PATH=str(self.tools) + ":" + os.environ["PATH"])
        self.install_transport()

    def install_transport(self) -> None:
        workflow_transport.install(ROOT, self.tools, self.box_home, self.environment)

    def held_command(self, name: str, before: str, after: str) -> tuple[list[str], Path]:
        return workflow_transport.held_command(self.box_home, name, before, after)

    def command(self, *arguments: str) -> runner.Result:
        return runner.run([sys.executable, str(ROOT / "bin/rbox"), *arguments],
                          env=self.environment, timeout=300)

    def synced(self, result: runner.Result) -> Path:
        destination = result.check().stdout.decode().strip()
        self.assertTrue(destination.startswith("~/"), destination)
        return self.box_home / destination[2:]

    def test_worktrees_at_one_head_sync_to_separate_checkouts(self) -> None:
        tree = self.prepare_tree()
        other = self.root / "worktree"
        runner.run(["git", "worktree", "add", "-q", "--detach", str(other)], cwd=tree).check()
        (tree / "tracked.txt").write_text("main edit")
        (other / "space file").write_text("worktree edit")
        first = self.synced(self.command("sync", "box-a", str(tree)))
        second = self.synced(self.command("sync", "box-a", str(other)))
        self.assertNotEqual(first, second)
        self.assertEqual(first.parent, second.parent)
        status = ["git", "status", "--porcelain", "-uno"]
        for local, remote_tree in ((tree, first), (other, second)):
            self.assertEqual(runner.run(status, cwd=local).check().stdout,
                             runner.run(status, cwd=remote_tree).check().stdout)

    def test_sync_run_wait_log_fetch_and_clean_environment(self) -> None:
        tree = self.prepare_tree()
        (tree / "tracked.txt").write_text("edited")
        (tree / "space file").unlink()
        (tree / "staged.txt").write_text("staged")
        runner.run(["git", "add", "staged.txt"], cwd=tree).check()
        (tree / "staged.txt").write_text("unstaged after staged")
        self.command("sync", "box-a", str(tree), "--to", "~/work tree").check()
        self.assert_checkout(tree)
        (tree / "tracked.txt").unlink()
        self.command("sync", "box-a", str(tree), "--to", "~/work tree").check()
        self.assert_checkout(tree)
        self.environment["UNWANTED_SECRET"] = "must not reach the job"
        probe = self.box_home / "environment.py"
        probe.write_text('''# Verify the job's clean environment and private temporary directory.
# Executed by the synthetic build user without a script in argv.
import os, tempfile
print(os.environ["CARGO_BUILD_JOBS"])
print(os.environ["CARGO_TERM_COLOR"])
print(os.environ["PATH"])
assert "UNWANTED_SECRET" not in os.environ
assert os.environ["USER"] == os.environ["LOGNAME"] == "builder"
assert tempfile.gettempdir().startswith(os.environ["HOME"] + "/.rbox/jobs/")
''')
        result = self.command("run", "box-a", "--dir", "~/work tree", "--jobs", "2", "--",
                              "python3", str(probe)).check()
        job = result.stdout.decode().strip()
        self.command("wait", "box-a", job, "--timeout", "10").check()
        log = self.command("log", "box-a", job).check().stdout.decode()
        self.assertTrue(log.startswith("2\nnever\n"), log)
        self.assertIn(str(self.box_home / ".cargo/bin") + ":", log)
        destination = self.root / "download"
        self.command("fetch", "box-a", "~/work tree", str(destination)).check()
        self.assertEqual((destination / "staged.txt").read_text(), "unstaged after staged")

    def prepare_tree(self) -> Path:
        tree = self.root / "tree"
        tree.mkdir()
        for filename in ("tracked.txt", "space file", "line\nbreak", "-option"):
            (tree / filename).write_text(filename)
        runner.run(["git", "init", str(tree)]).check()
        runner.run(["git", "add", "--", "."], cwd=tree).check()
        runner.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                    "commit", "-qm", "Initial fixture"], cwd=tree).check()
        (tree / "untracked.txt").write_text("excluded")
        (tree / "target").mkdir()
        (tree / "target/build-output").write_text("excluded")
        return tree

    def assert_checkout(self, tree: Path) -> None:
        remote_tree = self.box_home / "work tree"
        for command in (["git", "rev-parse", "HEAD"], ["git", "status", "--porcelain", "-uno"]):
            self.assertEqual(runner.run(command, cwd=tree).check().stdout,
                             runner.run(command, cwd=remote_tree).check().stdout)
        self.assertFalse((remote_tree / "untracked.txt").exists())
        self.assertFalse((remote_tree / "target").exists())
        self.assertFalse((remote_tree / "space file").exists())
        self.assertEqual((remote_tree / "line\nbreak").read_bytes(),
                         (tree / "line\nbreak").read_bytes())
        self.assertEqual((remote_tree / "staged.txt").read_bytes(), (tree / "staged.txt").read_bytes())

    def test_sync_preserves_binary_modes_and_intent_to_add(self) -> None:
        tree = self.prepare_tree()
        (tree / "tracked.txt").write_bytes(b"\0binary edit\xff")
        (tree / "-option").chmod(0o755)
        (tree / "intent.txt").write_text("intent to add")
        runner.run(["git", "add", "-N", "intent.txt"], cwd=tree).check()
        runner.run(["git", "rm", "space file"], cwd=tree).check()
        remote_tree = self.synced(self.command("sync", "box-a", str(tree)))
        status = ["git", "status", "--porcelain", "-uno"]
        self.assertEqual(runner.run(status, cwd=tree).check().stdout,
                         runner.run(status, cwd=remote_tree).check().stdout)
        self.assertEqual((remote_tree / "tracked.txt").read_bytes(), b"\0binary edit\xff")
        self.assertTrue((remote_tree / "-option").stat().st_mode & 0o111)
        self.assertEqual((remote_tree / "intent.txt").read_text(), "intent to add")

    def test_lock_and_failure_exit_and_missing_directory(self) -> None:
        command, release = self.held_command("lock", "", "")
        job = self.command("run", "box-a", "--", *command).check().stdout.decode().strip()
        try:
            self.waitfor(lambda: (self.box_home / "lock-started").exists())
            busy = self.command("run", "box-a", "--lock-timeout", "0", "--", "true")
            self.assertEqual(busy.code, 75)
            self.assertIn(b"Box lock not acquired within 0 s", busy.stderr)
            self.assertIn(b"Lock holder: job " + job.encode(), busy.stderr)
            self.assertIn(b"PID ", busy.stderr)
            self.assertIn(b"client host ", busy.stderr)
            self.assertIn(b"age ", busy.stderr)
        finally:
            release.touch()
        self.command("wait", "box-a", job, "--timeout", "120").check()
        failed = self.command("run", "box-a", "--", "sh", "-c", "exit 17").check().stdout.decode().strip()
        self.assertEqual(self.command("wait", "box-a", failed).code, 17)
        missing = self.command("run", "box-a", "--dir", "~/missing", "--", "true").check()
        missing = missing.stdout.decode().strip()
        self.assertNotEqual(self.command("wait", "box-a", missing).code, 0)

    def test_sync_preserves_shallow_checkout_boundary(self) -> None:
        tree = self.prepare_tree()
        runner.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                    "commit", "--allow-empty", "-qm", "Second fixture"], cwd=tree).check()
        shallow = self.root / "shallow"
        runner.run(["git", "clone", "--depth", "1", tree.as_uri(), str(shallow)]).check()
        (shallow / "tracked.txt").write_text("shallow edit")
        remote_tree = self.synced(self.command("sync", "box-a", str(shallow)))
        for command in (["git", "rev-parse", "HEAD"], ["git", "status", "--porcelain", "-uno"],
                        ["git", "rev-parse", "--is-shallow-repository"]):
            self.assertEqual(runner.run(command, cwd=shallow).check().stdout,
                             runner.run(command, cwd=remote_tree).check().stdout)
        self.assertEqual((remote_tree / "tracked.txt").read_text(), "shallow edit")

    def test_noop_ensure_and_reset_refusal(self) -> None:
        result = self.command("ensure", "box-a").check()
        self.assertIn(b"no-op", result.stdout)
        path = self.local_home / "state/rbox/box-a.json"
        state = json.loads(path.read_text())
        state["identity"] = ["synthetic-reset", "nodekey:synthetic-reset"]
        path.write_text(json.dumps(state))
        self.assertIn(b"RESET", self.command("list").check().stdout)
        refused = self.command("run", "box-a", "--", "true")
        self.assertNotEqual(refused.code, 0)
        self.assertIn(b"ensure first", refused.stderr)

    def test_incremental_sync_skips_unchanged_head_and_cleans_dirty_leftovers(self) -> None:
        tree = self.prepare_tree()
        self.commit(tree, "Second fixture")
        fixed = ("--to", "~/.rbox/work/tree")
        first = self.command("sync", "box-a", str(tree), *fixed).check()
        remote_tree = self.box_home / ".rbox/work/tree"
        shallow = ["git", "rev-parse", "--is-shallow-repository"]
        self.assertEqual(runner.run(shallow, cwd=remote_tree).check().stdout, b"true\n")
        (remote_tree / "target").mkdir()
        (remote_tree / "target/keep").write_text("cached build")
        (tree / "tracked.txt").write_text("committed edit")
        self.commit(tree, "New tracked edit")
        second = self.command("sync", "box-a", str(tree), *fixed).check()
        self.assertLess(int(second.stderr.split(b"bundle ")[1].split()[0]), 1_000_000)
        head = ["git", "rev-parse", "HEAD"]
        self.assertEqual(runner.run(head, cwd=tree).check().stdout,
                         runner.run(head, cwd=remote_tree).check().stdout)
        (tree / "tracked.txt").write_text("uncommitted edit")
        third = self.command("sync", "box-a", str(tree), *fixed).check()
        self.assertIn(b"bundle 0 bytes (no bundle)", third.stderr)
        self.assertEqual((remote_tree / "tracked.txt").read_text(), "uncommitted edit")
        (tree / "intent.txt").write_text("temporary tracked addition")
        runner.run(["git", "add", "-N", "intent.txt"], cwd=tree).check()
        self.command("sync", "box-a", str(tree), *fixed).check()
        self.assertTrue((remote_tree / "intent.txt").is_file())
        (tree / "intent.txt").unlink()
        self.command("sync", "box-a", str(tree), *fixed).check()
        self.assertFalse((remote_tree / "intent.txt").exists())
        self.assertEqual((remote_tree / "target/keep").read_text(), "cached build")
        status = ["git", "status", "--porcelain", "-uno"]
        self.assertEqual(runner.run(status, cwd=tree).check().stdout,
                         runner.run(status, cwd=remote_tree).check().stdout)
        self.assertIn(b"bundle ", first.stderr)

    def commit(self, tree: Path, message: str) -> None:
        runner.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                    "commit", "-am", message, "--allow-empty"], cwd=tree).check()

    def test_full_sync_replaces_shallow_boundary_with_available_history(self) -> None:
        tree = self.prepare_tree()
        self.commit(tree, "Second fixture")
        self.command("sync", "box-a", str(tree)).check()
        remote_tree = self.synced(self.command("sync", "box-a", str(tree), "--full"))
        shallow = ["git", "rev-parse", "--is-shallow-repository"]
        self.assertEqual(runner.run(shallow, cwd=remote_tree).check().stdout, b"false\n")
        count = ["git", "rev-list", "--count", "HEAD"]
        self.assertEqual(runner.run(count, cwd=tree).check().stdout,
                         runner.run(count, cwd=remote_tree).check().stdout)

    def test_unknown_remote_commit_starts_a_new_shallow_snapshot(self) -> None:
        tree = self.prepare_tree()
        self.commit(tree, "Second fixture")
        self.command("sync", "box-a", str(tree), "--to", "~/.rbox/work/tree").check()
        other = self.root / "other"
        runner.run(["git", "init", str(other)]).check()
        (other / "different.txt").write_text("unrelated history")
        runner.run(["git", "add", "different.txt"], cwd=other).check()
        self.commit(other, "Unrelated fixture")
        self.command("sync", "box-a", str(other), "--to", "~/.rbox/work/tree").check()
        remote_tree = self.box_home / ".rbox/work/tree"
        head = ["git", "rev-parse", "HEAD"]
        self.assertEqual(runner.run(head, cwd=other).check().stdout,
                         runner.run(head, cwd=remote_tree).check().stdout)
        self.assertFalse((remote_tree / "tracked.txt").exists())
        self.assertEqual((remote_tree / "different.txt").read_text(), "unrelated history")


if __name__ == "__main__":
    if os.environ.get("RBOX_REMOTE_E2E") != "1" or platform.system() != "Linux":
        raise SystemExit("Run this suite only on the authorized remote Linux box")
    unittest.main()
