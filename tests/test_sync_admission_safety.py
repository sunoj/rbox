# Missing-submodule warnings and disk hint regressions using local filesystem fixtures.
# No remote network; Git and remote admission scripts run against isolated test homes.
from shell_support import run_script
import unittest
import contextlib
import io
from unittest.mock import patch

import test_submodules
from clean_support import CleanFixture
from rbox import config, jobs, runner, scheduling, submodules, transfer


class UninitializedTests(unittest.TestCase):
    setUp = test_submodules.SubmoduleTests.setUp
    git = test_submodules.SubmoduleTests.git
    repository = test_submodules.SubmoduleTests.repository
    commit = test_submodules.SubmoduleTests.commit
    add_submodule = test_submodules.SubmoduleTests.add_submodule

    def test_uninitialized_submodule_warns_and_sync_proceeds(self) -> None:
        with patch.object(self.remote, "execute", return_value=runner.Result(
                0, ("\n".join(self.heads) + "\n").encode())), patch.object(
                transfer, "prepare_bundle"), patch.object(transfer, "send_payload") as send:
            with contextlib.redirect_stderr(io.StringIO()) as output:
                self.assertEqual(transfer.sync(self.remote, str(self.source), "~/tree"), "~/tree")
        send.assert_called_once()
        self.assertIn("uninitialized submodules skipped: uninitialised", output.getvalue())
        self.assertIn("git submodule update --init --recursive", output.getvalue())
        self.assertNotIn("--depth", output.getvalue())

    def test_nested_uninitialized_gitlink_is_listed(self) -> None:
        parent = self.source / self.parent_path
        self.git(parent, "submodule", "deinit", "-f", "--", "nested child")
        with contextlib.redirect_stderr(io.StringIO()) as output:
            submodules.warn_uninitialized(self.source)
        self.assertIn(self.parent_path + "/nested child", output.getvalue())
        self.assertIn("uninitialised", output.getvalue())

    def test_initialized_submodules_do_not_warn(self) -> None:
        self.git(self.source, "-c", "protocol.file.allow=always", "submodule", "update",
                 "--init", "--recursive")
        with contextlib.redirect_stderr(io.StringIO()) as output:
            submodules.warn_uninitialized(self.source)
        self.assertEqual(output.getvalue(), "")


class DiskHintTests(CleanFixture):
    def test_refusal_lists_size_last_change_and_exact_named_target_cleanup(self) -> None:
        target = self.directory("target/demo")
        (target / "cache").write_bytes(b"fixture" * 1024)
        self.tool("df", "printf 'Filesystem 1024-blocks Used Available Capacity Mounted on\\n"
                  "fixture 99999999 1 1048576 1%% /\\n'")
        script = 'set -e\nexec 9>"$HOME/.rbox/lock"\n' + jobs.lock_script(0) + "\n"
        script += scheduling.admission(config.parse_box({"name": "box-a"}), "demo", "~/current")
        result = run_script(script, env=self.env)
        self.assertEqual(result.code, 69, result.stderr)
        message = result.stderr.decode()
        self.assertIn("requires 10 GiB", message)
        self.assertIn("~/.rbox/target/demo:", message)
        self.assertIn("GiB; last change", message)
        self.assertIn("rbox clean box-a --target demo", message)
        self.assertTrue((target / "cache").exists())
