# Adoption of a reset box another client already brought to this client's exact stamp.
# Uses fixture peers and a fake runner; asserts no bootstrap is sent and foreign stamps stay refused.
import contextlib
import io
import json
import unittest
from dataclasses import replace
from unittest.mock import patch

from rbox import ensure, runner
from rbox.remote import Remote
from rbox.resolver import Peer
from rbox.stamps import policy
from rbox.state import State
import test_core


class AdoptResetTests(unittest.TestCase):
    setUp = test_core.CoreTests.setUp

    def reset_peers(self) -> list[Peer]:
        """The live shape: the old device is gone, the replacement holds the plain name."""
        state = State(self.box.name)
        state.data.update(identity=["original", "nodekey:original"], ensure_stamp="old")
        state.save()
        return [replace(self.peers[0], identity=("replacement", "nodekey:replacement"))]

    def writer(self, stamp: str) -> bytes:
        record = {**policy.identity(self.box), "host": "other-host", "stamp": stamp,
                  "written_at": "2026-01-01T00:00:00Z"}
        return json.dumps(record).encode() + b"\n{}"

    def use(self, peers: list[Peer], on_box: str, record: bytes) -> tuple[list[str], str]:
        commands: list[str] = []

        def run(argv: list[str], **kwargs: object) -> runner.Result:
            commands.append(argv[-1])
            if argv[:3] == ["tailscale", "ssh", "--help"]:
                return runner.Result(0)
            if "stamp-writer.json" in argv[-1]:
                return runner.Result(0, record)
            if 'cat "$HOME/.rbox/stamp"' in argv[-1]:
                return runner.Result(0, f"{on_box}\n".encode())
            return runner.Result(0)

        with patch("rbox.remote.status", return_value=peers), patch.object(runner, "run", side_effect=run), \
                patch.object(ensure, "prune_after_ensure"), contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()) as error:
            try:
                Remote(self.box).execute("true").check()
            except RuntimeError as failure:
                return commands, str(failure)
        return commands, error.getvalue()

    def test_reset_box_with_another_clients_identical_stamp_is_adopted_without_bootstrap(self) -> None:
        expected = ensure.stamp(self.box)
        commands, _ = self.use(self.reset_peers(), expected, self.writer(expected))
        self.assertFalse([command for command in commands if command.startswith("bash -s")])
        state = State(self.box.name).data
        self.assertEqual(state["identity"], ["replacement", "nodekey:replacement"])
        self.assertEqual(state["ensure_stamp"], expected)
        self.assertFalse(state["reset_pending"])

    def test_foreign_writer_of_another_stamp_is_still_refused(self) -> None:
        expected = ensure.stamp(self.box)
        for on_box, named in (("a" * 64, "a" * 64), (expected, "a" * 64)):
            with self.subTest(on_box=on_box[:4], named=named[:4]):
                commands, message = self.use(self.reset_peers(), on_box, self.writer(named))
                self.assertIn("explicitly", message)
                self.assertFalse([command for command in commands if command.startswith("bash -s")])
                self.assertTrue(State(self.box.name).data["reset_pending"])

    def test_labels_name_the_adoptable_box_reset_and_others_foreign(self) -> None:
        expected = ensure.stamp(self.box)
        peer = self.reset_peers()[0]
        for on_box, named, label in ((expected, expected, "RESET: auto-ensure on next use"),
                                     ("a" * 64, "a" * 64, "FOREIGN STAMP")):
            def execute(command: str, **kwargs: object) -> runner.Result:
                return runner.Result(0, self.writer(named) if "stamp-writer.json" in command
                                     else on_box.encode())

            with self.subTest(label=label), patch.object(Remote, "execute", side_effect=execute):
                self.assertTrue(policy.reset_readiness(self.box, peer).startswith(label))

    def test_unattributed_record_naming_the_stamp_is_not_adopted(self) -> None:
        expected = ensure.stamp(self.box)
        commands, message = self.use(self.reset_peers(), expected, json.dumps({"stamp": expected}).encode())
        self.assertIn("explicitly", message)
        self.assertTrue(State(self.box.name).data["reset_pending"])

    def test_cached_peer_map_never_adopts(self) -> None:
        expected = ensure.stamp(self.box)
        remote = Remote(self.box)
        remote.peer = replace(self.reset_peers()[0], cache_age=30.0)
        remote.state.data["reset_pending"] = True
        with patch.object(remote, "execute", return_value=runner.Result(0, self.writer(expected))):
            self.assertFalse(policy.adoptable(remote, expected, expected))


if __name__ == "__main__":
    unittest.main()
