# CLI wake targeting and output contracts with temporary journals and synthetic boxes.
# Exercises cli.main and Remote.prepare; substitutes all command and network services.
import contextlib
import io
import json
import unittest
from dataclasses import replace
from unittest.mock import patch

from rbox import cli, config, runner, wake
from rbox.remote import Remote
from rbox.tasks import client, snapshot
from rbox.tasks.model import Spec
import test_core

KEY = "a" * 32


class WakeCliTests(unittest.TestCase):
    def setUp(self) -> None:
        test_core.CoreTests.setUp(self)
        self.box = replace(self.box, wake=wake.Wake("https://wake.example.com", "synthetic", 0))
        self.other = replace(self.box, name=config.BoxName("box-b"))
        self.record = snapshot.journal().accept(
            Spec(KEY, "box-a", "builder", "demo", "b" * 40, ("true",), (), 1, "c" * 64, 0, 1),
            "d" * 64, "LOCAL_PENDING")
        for target in ("rbox.cli.load", "rbox.config.load"):
            mock = patch(target, return_value=[self.box, self.other])
            mock.start()
            self.addCleanup(mock.stop)
        blocked = patch.object(runner, "run", side_effect=AssertionError("Unexpected subprocess"))
        blocked.start()
        self.addCleanup(blocked.stop)

    def command(self, *args: str) -> tuple[int, str, str]:
        raw = io.BytesIO()
        with io.TextIOWrapper(raw, encoding="utf-8") as output, \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()) as errors:
            code = cli.main(list(args))
            output.flush()
            return code, raw.getvalue().decode(), errors.getvalue()

    def test_explicit_commands_wake_only_their_box_before_command_work(self) -> None:
        cases = [(["ensure", "box-b"], "rbox.cli.ensure"),
                 (["ssh", "box-b"], "rbox.remote.Remote.shell"),
                 (["sync", "box-b", "."], "rbox.transfer.sync"),
                 (["run", "box-b", "--", "true"], "rbox.jobs.start"),
                 (["exec", "box-b", ".", "--", "true"], "rbox.jobs.follow"),
                 (["wait", "box-b", KEY], "rbox.jobs.wait"),
                 (["log", "box-b", KEY], "rbox.jobs.log"),
                 (["fetch", "box-b", "~/artifact", "out"], "rbox.transfer.fetch"),
                 (["clean", "box-b", "--dry-run"], "rbox.clean.run")]
        for args, target in cases:
            events: list[str] = []
            with self.subTest(action=args[0]), \
                    patch.object(wake, "wake", side_effect=lambda *_: events.append("wake")) as fire, \
                    patch.object(cli.scheduling, "directory_repo", return_value="demo"), \
                    patch.object(cli.scheduling, "repo_key", return_value="demo"), \
                    patch("rbox.transfer.sync", return_value="~/demo"), \
                    patch("rbox.jobs.start", return_value=KEY), \
                    patch(target, side_effect=lambda *_a, **_kw: events.append("command") or 0):
                self.assertEqual(self.command(*args)[0], 0)
                fire.assert_called_once_with(self.other, args[0])
                self.assertEqual(events, ["wake", "command"])

    def test_auto_wakes_only_after_selection_and_no_candidate_never_wakes(self) -> None:
        for action, tail in (("run", ["--", "true"]), ("sync", ["."]),
                             ("exec", [".", "--", "true"])):
            with self.subTest(action=action), patch.object(wake, "wake") as fire, \
                    patch.object(cli.pick, "status", return_value=[]), \
                    patch.object(cli.scheduling, "repo_key", return_value="demo"), \
                    patch.object(cli.scheduling, "directory_repo", return_value="demo"), \
                    patch.object(cli.pick, "rank", return_value=[self.other]) as rank, \
                    patch("rbox.transfer.sync", return_value="~/demo"), \
                    patch("rbox.jobs.start", return_value=KEY), patch("rbox.jobs.follow", return_value=0):
                rank.side_effect = lambda *_a, **_kw: (fire.assert_not_called() or [self.other])
                self.assertEqual(self.command(action, "auto", *tail)[0], 0)
                fire.assert_called_once_with(self.other, action)
                fire.reset_mock()
                rank.side_effect = None
                rank.return_value = []
                self.assertEqual(self.command(action, "auto", *tail)[0], 1)
                fire.assert_not_called()

    def test_submit_and_resume_preserve_stdout_even_when_wake_fails(self) -> None:
        for result in (200, TimeoutError("synthetic")):
            with self.subTest(result=type(result).__name__), \
                    patch.object(wake, "post", side_effect=[result, result]) as post, \
                    patch.object(snapshot, "create", return_value=KEY), \
                    patch.object(client, "resume", return_value=self.record.receipt()):
                code, output, errors = self.command("submit", "box-b", ".", "--", "true")
                self.assertEqual((code, output), (0, KEY + "\n"))
                self.assertIn("rbox:", errors)
                code, output, errors = self.command("resume", KEY, "--box", "box-b")
                self.assertEqual(code, 0)
                self.assertEqual(output, json.dumps(self.record.receipt(), sort_keys=True) + "\n")
                self.assertIn("rbox:", errors)
                bodies = [json.loads(call.args[0].data) for call in post.call_args_list]
                self.assertEqual(bodies, [{"source": "rbox", "box": "box-b", "action": action}
                                          for action in ("submit", "resume")])

    def test_task_commands_target_saved_box_and_preserve_logs_and_receipts(self) -> None:
        with patch.object(wake, "wake") as fire, \
                patch.object(client, "resume", return_value=self.record.receipt()), \
                patch.object(client, "observe", return_value=(self.record.receipt(), 75)), \
                patch.object(client, "collect", return_value=b"original log\n"):
            for action in ("resume", "task", "task-log"):
                code, output, _ = self.command(action, KEY)
                fire.assert_called_once_with(self.box, action)
                self.assertEqual(code, 75 if action == "task" else 0)
                if action == "task-log":
                    self.assertEqual(output, "original log\n")
                else:
                    self.assertEqual(json.loads(output), self.record.receipt())
                fire.reset_mock()

    def test_inventory_diagnostics_results_and_discard_never_wake(self) -> None:
        cases = [(["list"], "rbox.cli.list_boxes"), (["status"], "rbox.cli.list_boxes"),
                 (["status", "--json"], "rbox.cli.status_boxes"),
                 (["doctor"], "rbox.cli.doctor"), (["pick"], "rbox.pick.pick"),
                 (["prune-stale"], "rbox.tailscale.prune.prune"),
                 (["results", "status"], "rbox.results.dispatch")]
        with patch.object(wake, "wake") as fire, \
                patch.object(config, "load_tailscale", return_value=True):
            for args, target in cases:
                with self.subTest(args=args), patch(target, return_value=0):
                    self.assertEqual(self.command(*args)[0], 0)
            self.assertEqual(self.command("tasks", "--json")[0], 0)
            self.assertEqual(self.command("task-discard", KEY)[0], 0)
            fire.assert_not_called()

    def test_remote_prepare_never_wakes(self) -> None:
        remote = Remote(self.box)
        with patch.object(wake, "wake") as fire, \
                patch("rbox.remote.status", return_value=[self.peers[0]]), \
                patch.object(remote.state, "detect", return_value=False), \
                patch.object(remote, "transport", return_value=["synthetic-ssh"]):
            self.assertEqual(remote.prepare(), ["synthetic-ssh"])
        fire.assert_not_called()

    def test_local_task_receipt_without_wake_config_needs_no_extra_journal(self) -> None:
        for missing in (False, True):
            with self.subTest(missing=missing), \
                    patch.object(config, "load", return_value=[replace(self.box, wake=None)],
                                 side_effect=FileNotFoundError() if missing else None), \
                    patch.object(snapshot, "journal", side_effect=AssertionError("No extra lookup")), \
                    patch.object(client, "observe", return_value=(self.record.receipt(), 0)):
                code, output, errors = self.command("task", KEY)
                self.assertEqual(code, 0)
                self.assertEqual(json.loads(output), self.record.receipt())
                self.assertEqual(errors, "")

    def test_unloadable_config_or_unknown_task_never_changes_task_command_result(self) -> None:
        failures = (ValueError("Cannot read tailscale secret file"), PermissionError("denied"))
        for failure in failures:
            with self.subTest(failure=failure), patch.object(wake, "wake") as fire, \
                    patch.object(config, "load", side_effect=failure), \
                    patch.object(client, "observe", return_value=(self.record.receipt(), 0)):
                code, output, errors = self.command("task", KEY)
                self.assertEqual((code, json.loads(output), errors), (0, self.record.receipt(), ""))
                fire.assert_not_called()
        with patch.object(wake, "wake") as fire, \
                patch.object(client, "observe", side_effect=ValueError("Unknown local task")):
            code, _, errors = self.command("task", "f" * 32)
            self.assertEqual((code, errors), (1, "rbox: Unknown local task\n"))
            fire.assert_not_called()
