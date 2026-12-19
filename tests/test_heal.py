# Background heals of reset boxes: selection trigger, single flight, backoff and failure record.
# Uses fixture peers and patched runner/probes; never contacts a box or starts a process.
import argparse
import contextlib
import io
import json
import time
import unittest
from dataclasses import replace
from unittest.mock import Mock, patch

from rbox import cli, config, ensure, heal, pick, runner
from rbox.remote import Remote
from rbox.state import State
import test_core

FREE_KIB = 10 * 1024 * 1024
FOREIGN = "FOREIGN STAMP: run `rbox ensure box-a` explicitly"


class HealTests(unittest.TestCase):
    setUp = test_core.CoreTests.setUp

    def select(self, readiness: str) -> tuple[str, Mock]:
        state = State(self.box.name)
        state.data["identity"] = ["replaced-id", "replaced-key"]
        state.save()
        boxes = {self.box.name: self.box, "box-b": config.parse_box({"name": "box-b"})}
        spawn = Mock()
        with patch.object(pick.discovery, "status", return_value=self.peers), patch.object(
            pick, "probe", return_value=pick.Sample(False, True, 0, FREE_KIB)
        ), patch.object(pick, "reset_readiness", return_value=readiness), patch.object(
            runner, "spawn", spawn
        ), contextlib.redirect_stderr(io.StringIO()):
            chosen = pick.select_box(argparse.Namespace(box="auto", action="sync", local="demo"), boxes)
        return chosen.name, spawn

    def test_auto_selection_heals_the_reset_box_it_skips(self) -> None:
        chosen, spawn = self.select(heal.READY)
        self.assertEqual(chosen, "box-b")
        spawn.assert_called_once()
        self.assertEqual(spawn.call_args.args[0][-2:], ["heal", "box-a"])

    def test_foreign_stamp_is_never_healed_automatically(self) -> None:
        chosen, spawn = self.select(FOREIGN)
        self.assertEqual(chosen, "box-b")
        spawn.assert_not_called()

    def test_pick_prints_the_chosen_box_and_heals_the_skipped_reset_box(self) -> None:
        state = State(self.box.name)
        state.data["identity"] = ["replaced-id", "replaced-key"]
        state.save()
        boxes = [self.box, config.parse_box({"name": "box-b"})]
        spawn = Mock()
        with patch.object(pick, "load", return_value=boxes), patch.object(
            pick, "status", return_value=self.peers
        ), patch.object(pick, "probe", return_value=pick.Sample(False, True, 0, FREE_KIB)), patch.object(
            pick, "reset_readiness", return_value=heal.READY
        ), patch.object(runner, "spawn", spawn), contextlib.redirect_stdout(
            io.StringIO()
        ) as output, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["pick"]), 0)
        self.assertEqual(output.getvalue(), "box-b\n")
        self.assertEqual(spawn.call_args.args[0][-2:], ["heal", "box-a"])

    def test_heal_uses_the_box_once_and_that_use_runs_the_automatic_ensure(self) -> None:
        state = State(self.box.name)
        state.data.update(identity=["replaced-id", "replaced-key"], ensure_stamp="old")
        state.save()
        automatic: list[bool] = []

        def bootstrap(remote: Remote, *args: object, **kwargs: object) -> int:
            automatic.append(remote.automatic_ensure)
            assert remote.peer is not None
            remote.state.contact(remote.peer)  # the real ensure's first command records this
            remote.state.ensured("new")
            return 0

        with patch("rbox.remote.status", return_value=self.peers), patch.object(
            runner, "run", return_value=runner.Result(0)
        ), patch.object(ensure, "ensure", side_effect=bootstrap), contextlib.redirect_stdout(
            io.StringIO()
        ), contextlib.redirect_stderr(io.StringIO()) as error:
            self.assertEqual(heal.run(self.box), 0)
        self.assertEqual(automatic, [True])
        self.assertIn("reset detected; ensuring", error.getvalue())
        self.assertFalse(State(self.box.name).data["reset_pending"])

    def test_start_skips_a_running_heal_and_a_recent_failure(self) -> None:
        spawn = Mock()
        with patch.object(runner, "spawn", spawn), contextlib.redirect_stderr(io.StringIO()):
            with heal.held("box-a") as free:
                self.assertTrue(free)
                heal.start(["box-a"])
            (heal.directory() / "box-a.json").write_text(json.dumps({"failed_at": time.time()}))
            heal.start(["box-a"])
            spawn.assert_not_called()
            (heal.directory() / "box-a.json").write_text(
                json.dumps({"failed_at": time.time() - heal.BACKOFF - 1}))
            heal.start(["box-a"])
        spawn.assert_called_once()

    def test_run_records_failure_and_clears_it_on_success(self) -> None:
        record = heal.directory() / "box-a.json"
        failing = Mock()
        failing.return_value.execute.side_effect = RuntimeError("ensure failed")
        with patch.object(heal, "Remote", failing), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(heal.run(self.box), 1)
        self.assertIn("failed_at", json.loads(record.read_text()))
        record.write_text(json.dumps({"failed_at": time.time() - heal.BACKOFF - 1}))
        working = Mock()
        with patch.object(heal, "Remote", working), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(heal.run(self.box), 0)
        working.return_value.execute.assert_called_once_with("true")
        self.assertFalse(record.exists())

    def test_ambiguous_live_devices_refuse_before_the_reset_is_recorded(self) -> None:
        original = replace(self.peers[0], hostname="box-a", dns="box-a.example.ts.net",
                           identity=("original", "nodekey:original"))
        state = State(self.box.name)
        state.data.update(identity=list(original.identity), ensure_stamp="current")
        state.save()
        with patch("rbox.remote.status", return_value=[original, self.peers[0]]), patch.object(
            runner, "run", side_effect=AssertionError("box contacted")
        ), contextlib.redirect_stderr(io.StringIO()) as error:
            self.assertEqual(heal.run(self.box), 1)
        self.assertIn("ambiguous", error.getvalue())
        after = State(self.box.name).data
        self.assertEqual(after.get("ensure_stamp"), "current")
        self.assertNotEqual(after.get("reset_pending"), True)

    def test_a_heal_started_during_backoff_does_nothing(self) -> None:
        (heal.directory() / "box-a.json").write_text(json.dumps({"failed_at": time.time()}))
        with patch.object(heal, "Remote", side_effect=AssertionError("box used")), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(heal.run(self.box), 0)

    def test_local_heal_state_errors_never_fail_selection(self) -> None:
        spawn = Mock()
        with patch.object(heal, "directory", side_effect=PermissionError("read-only")), patch.object(
            runner, "spawn", spawn
        ), contextlib.redirect_stderr(io.StringIO()) as error:
            heal.start(["box-a"])
        spawn.assert_not_called()
        self.assertIn("heal not started", error.getvalue())


if __name__ == "__main__":
    unittest.main()
