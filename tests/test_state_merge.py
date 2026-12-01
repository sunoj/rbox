# Regression coverage for stale state writers sharing a box file.
# Uses isolated state paths and synthetic peers; no remote commands.
import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from rbox.config import BoxName
from rbox.resolver import parse_peer
from rbox.state import State


class StateMergeTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        environment = patch.dict(os.environ, {"XDG_STATE_HOME": temporary.name})
        environment.start()
        self.addCleanup(environment.stop)
        fixture = Path(__file__).parent / "fixtures/tailscale-status.json"
        self.peer = parse_peer(next(iter(json.loads(fixture.read_text())["Peer"].values())))
        self.name = BoxName("box-a")

    def test_stale_contact_preserves_completed_ensure(self) -> None:
        state = State(self.name)
        state.data["reset_pending"] = True
        state.save()
        stale = State(self.name)
        state.ensured("stamp")
        stale.contact(self.peer)
        disk = State(self.name).data
        self.assertIs(disk["reset_pending"], False)
        self.assertEqual(disk["ensure_stamp"], "stamp")
        self.assertEqual(disk["ensure_time"], state.data["ensure_time"])
        self.assertEqual(stale.data, disk)

    def test_contact_ignores_probe_only_reset_state(self) -> None:
        state = State(self.name)
        state.contact(self.peer)
        state.ensured("stamp")
        state.data["reset_pending"] = True
        state.data.pop("ensure_stamp")
        state.contact(self.peer)
        self.assertIs(state.data["reset_pending"], False)
        self.assertEqual(state.data["ensure_stamp"], "stamp")

    def test_stale_detection_uses_completed_ensure(self) -> None:
        state = State(self.name)
        state.contact(self.peer)
        state.data["reset_pending"] = True
        state.save()
        stale = State(self.name)
        state.ensured("stamp")
        self.assertFalse(stale.detect(self.peer))
        self.assertEqual(State(self.name).data["ensure_stamp"], "stamp")
        replacement = replace(self.peer, identity=("replacement", "synthetic-key"))
        self.assertTrue(stale.detect(replacement))
        self.assertNotIn("ensure_stamp", State(self.name).data)

    def test_save_merges_only_edited_and_removed_fields(self) -> None:
        state = State(self.name)
        state.contact(self.peer)
        stale = State(self.name)
        state.ensured("stamp")
        stale.data.pop("last_ip")
        stale.data["box"] = "box-a"
        stale.save()
        disk = State(self.name).data
        self.assertEqual(disk["ensure_stamp"], "stamp")
        self.assertEqual(disk["box"], "box-a")
        self.assertNotIn("last_ip", disk)
        self.assertEqual(stale.data, disk)

    def test_reset_probe_never_writes_state(self) -> None:
        from rbox import config
        from rbox.runner import Result
        from rbox.stamps import policy
        state = State(self.name)
        state.data.update(identity=["old", "nodekey:old"], last_ip="100.64.0.9")
        state.save()
        before = state.path.read_bytes()
        box = config.parse_box({"name": "box-a"})

        def execute(remote: object, *args: object, **kwargs: object) -> Result:
            remote.state.contact(remote.peer)
            self.assertIs(remote.state.data["reset_pending"], True)
            return Result(0, b"")
        with patch("rbox.remote.Remote.execute", execute), \
                patch.object(policy, "writer", return_value=None):
            policy.reset_readiness(box, self.peer)
        self.assertEqual(state.path.read_bytes(), before)

    def test_probe_detect_keeps_host_key(self) -> None:
        state = State(self.name)
        state.data["identity"] = ["old", "nodekey:old"]
        state.save()
        state.known_hosts.write_text("host-key\n")
        state.persist = False
        self.assertTrue(state.detect(self.peer))
        self.assertEqual(state.known_hosts.read_text(), "host-key\n")
