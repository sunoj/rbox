# Read-only fleet and picker diagnostics for automatic and explicit environment restoration.
# Uses fixture peers and a substituted runner; no real remote commands are sent.
import contextlib
import io
import json
import unittest
from unittest.mock import patch

import test_core
from rbox import cli, ensure, fleet, pick, runner
from rbox.state import State
from rbox.stamps.policy import identity


class ReadinessLabelTests(unittest.TestCase):
    setUp = test_core.CoreTests.setUp

    def test_list_status_and_doctor_distinguish_owned_and_foreign_stamps(self) -> None:
        state = State(self.box.name)
        state.contact(self.peers[0])
        state.ensured("old-stamp")
        metadata = json.dumps({"holder": "-", "repo": "-", "age": 0, "waiting": 0,
                               "warm_repos": [], "jobs_running": 0})
        for actual, label in (("old-stamp", "STALE: auto-ensure on next use"),
                              ("foreign-stamp", "FOREIGN STAMP: run `rbox ensure box-a` explicitly"),
                              ("", "FOREIGN STAMP: run `rbox ensure box-a` explicitly")):
            response = f"36700160\n0\n0\n4\n{actual}\n{metadata}\n{{}}\n0\n".encode()
            writer = json.dumps({**identity(self.box), "stamp": "old-stamp"}).encode()

            def execute(command: str, **kwargs: object) -> runner.Result:
                return runner.Result(0, writer if "stamp-writer.json" in command else response)

            with self.subTest(actual=actual), patch.object(cli, "status", return_value=self.peers), \
                    patch.object(fleet.Remote, "execute", side_effect=execute):
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(cli.main(["list"]), 0)
                self.assertIn(label, output.getvalue())
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(cli.main(["status", "--json"]), 0)
                self.assertEqual(json.loads(output.getvalue())["boxes"][0]["probe"], label)
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    cli.doctor_peers()
                self.assertIn(label, output.getvalue())

    def test_pick_labels_owned_stale_and_foreign_stamps_without_changing_ranking(self) -> None:
        state = State(self.box.name)
        state.contact(self.peers[0])
        state.ensured("old-stamp")
        for actual, label in (("old-stamp", "STALE: auto-ensure on next use"),
                              ("foreign-stamp", "FOREIGN STAMP: run `rbox ensure box-a` explicitly"),
                              (ensure.stamp(self.box), "ensured")):
            response = f"0\n0\n4\n36700160\n{actual}\n".encode()
            writer = json.dumps({**identity(self.box), "stamp": "old-stamp"}).encode()

            def execute(command: str, **kwargs: object) -> runner.Result:
                return runner.Result(0, writer if "stamp-writer.json" in command else response)

            with self.subTest(actual=actual), patch.object(pick.Remote, "execute", side_effect=execute), \
                    contextlib.redirect_stderr(io.StringIO()) as output:
                self.assertEqual(pick.rank([self.box], self.peers), [self.box])
            self.assertIn(label, output.getvalue())

    def test_reset_list_status_and_pick_read_present_writer_before_labeling(self) -> None:
        state = State(self.box.name)
        state.contact(self.peers[0])
        state.data["reset_pending"] = True
        state.save()
        actual = "a" * 64
        owned = {**identity(self.box), "stamp": actual}
        foreign = {**owned, "host": "host-b", "written_at": "2000-01-01T00:00:00Z"}
        allowed = "RESET: auto-ensure on next use"
        refused = "FOREIGN STAMP: run `rbox ensure box-a` explicitly"
        cases = ((runner.Result(3), allowed), (runner.Result(0, json.dumps(owned).encode()), allowed),
                 (runner.Result(0, json.dumps(foreign).encode()), refused),
                 (runner.Result(0, b'{"stamp":"old-stamp"}'), refused),
                 (runner.Result(0, b"broken"), refused), (runner.Result(0, b""), refused))
        for writer, label in cases:
            def execute(command: str, **kwargs: object) -> runner.Result:
                return writer if "stamp-writer.json" in command else runner.Result(0, actual.encode())

            with self.subTest(writer=writer), patch.object(cli, "status", return_value=self.peers), \
                    patch.object(pick, "status", return_value=self.peers), \
                    patch.object(fleet.Remote, "execute", side_effect=execute):
                for action in (["list"], ["status", "--json"], ["pick"]):
                    with contextlib.redirect_stdout(io.StringIO()) as output, contextlib.redirect_stderr(
                            io.StringIO()) as error:
                        self.assertEqual(cli.main(action), 0)
                    self.assertIn(label, output.getvalue() + error.getvalue())
                    if label == refused:
                        self.assertNotIn(allowed, output.getvalue() + error.getvalue())
