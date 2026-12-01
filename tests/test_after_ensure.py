# after_ensure hook: config validation, node substitution, and ensure-path wiring.
# Uses unittest mocks and the fixture-backed CoreTests environment; runs no subprocess.
import contextlib
import io
import unittest
from dataclasses import replace
from unittest.mock import patch

from rbox import after_ensure, config, ensure, runner
from rbox.remote import Remote
import test_core

HOOK = '[[box]]\nname="box-a"\nafter_ensure=["/opt/deploy.sh", "--box", "{node}", "--ensure"]\n'


class AfterEnsureTests(unittest.TestCase):
    setUp = test_core.CoreTests.setUp

    def test_config_parses_hook_and_defaults_to_none(self) -> None:
        self.assertEqual(self.box.after_ensure, ())
        config.config_path().write_text(HOOK)
        self.assertEqual(config.load()[0].after_ensure,
                         ("/opt/deploy.sh", "--box", "{node}", "--ensure"))

    def test_invalid_hook_is_rejected(self) -> None:
        for value in ('"a string"', "[]", '["ok", ""]', '["ok", 3]'):
            config.config_path().write_text(f'[[box]]\nname="box-a"\nafter_ensure={value}\n')
            with self.assertRaises(ValueError):
                config.load()

    def test_node_placeholder_is_substituted(self) -> None:
        argv = after_ensure.argv_for(("x", "--box", "{node}"), "box-a-1")
        self.assertEqual(argv, ["x", "--box", "box-a-1"])

    def test_noop_ensure_runs_hook_with_node_name(self) -> None:
        box = replace(self.box, after_ensure=("/opt/deploy.sh", "--box", "{node}"))
        remote = Remote(box)
        remote.peer = self.peers[0]
        expected = ensure.stamp(box)
        with patch.object(remote, "execute", return_value=runner.Result(0, expected.encode())), \
                patch.object(ensure, "prune_after_ensure"), \
                patch.object(runner, "run", return_value=runner.Result(0, b"==> running\n")) as run, \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(ensure.ensure(remote), 0)
        self.assertEqual(run.call_args.args[0], ["/opt/deploy.sh", "--box", self.peers[0].hostname])
        self.assertIn("after_ensure: ==> running", output.getvalue())

    def test_failing_hook_warns_and_ensure_still_succeeds(self) -> None:
        box = replace(self.box, after_ensure=("/opt/deploy.sh",))
        remote = Remote(box)
        expected = ensure.stamp(box)
        with patch.object(remote, "execute", return_value=runner.Result(0, expected.encode())), \
                patch.object(ensure, "prune_after_ensure"), \
                patch.object(runner, "run", return_value=runner.Result(1, b"", b"ERROR: boom\n")), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(ensure.ensure(remote), 0)
        self.assertIn("after_ensure exited 1", errors.getvalue())
        self.assertIn("ERROR: boom", errors.getvalue())

    def test_timeout_and_missing_program_warn(self) -> None:
        timeout = runner.CommandTimeout("x", 1.0, runner.Result(-9))
        for error in (timeout, FileNotFoundError("x")):
            with patch.object(runner, "run", side_effect=error), \
                    contextlib.redirect_stderr(io.StringIO()) as errors:
                self.assertFalse(after_ensure.run_hook("box-a", ("x",), "box-a"))
            self.assertIn("warning", errors.getvalue())

    def test_no_hook_runs_nothing(self) -> None:
        with patch.object(runner, "run") as run:
            self.assertTrue(after_ensure.run_hook("box-a", (), "box-a"))
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
