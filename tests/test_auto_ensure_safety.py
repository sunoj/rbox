# Automatic ensure/prune safety and stamp skew tests with fake status and inventory.
# Exercises the real transport seam without connecting to boxes or Tailscale APIs.
import contextlib
import io
import json
import unittest
from dataclasses import replace
from unittest.mock import Mock, patch

import test_core
from rbox import ensure, runner
from rbox.remote import Remote
from rbox.state import State
from rbox.stamps.policy import identity
from rbox.tailscale import prune
from rbox.tailscale.api import Device, DeviceId, NodeId


class AutoEnsureSafetyTests(unittest.TestCase):
    setUp = test_core.CoreTests.setUp

    def test_two_online_matching_peers_refuse_before_ensure(self) -> None:
        peer = self.peers[0]
        other = replace(peer, hostname="box-a-2", identity=("other", "nodekey:other"))
        remote = Remote(self.box)
        with patch("rbox.remote.status", return_value=[peer, other]), patch.object(
                ensure, "ensure") as bootstrap:
            with self.assertRaisesRegex(RuntimeError, "manual rbox ensure box-a needed"):
                remote.heal()
        bootstrap.assert_not_called()

    def test_online_device_with_unrelated_peer_hostname_refuses_auto_ensure(self) -> None:
        peer = self.peers[0]
        other = replace(peer, hostname="unrelated", identity=("other", "nodekey:other"))
        device = Device(DeviceId("old"), NodeId("other"), "box-a", "box-a.example.ts.net", "2000-01-01")
        with patch("rbox.remote.status", return_value=[peer, other]), patch.object(
                prune, "load_tailscale", return_value=Mock()), patch.object(
                prune, "inventory", return_value=(Mock(), [device])), patch.object(ensure, "ensure") as bootstrap:
            with self.assertRaisesRegex(RuntimeError, "manual rbox ensure box-a needed"):
                Remote(self.box).heal()
        bootstrap.assert_not_called()

    def test_auto_prune_never_deletes_or_renames_with_two_live_peers(self) -> None:
        peer = self.peers[0]
        old = replace(peer, hostname="box-a", identity=("old", "nodekey:old"))
        devices = [Device(DeviceId("new"), NodeId(peer.identity[0]), "box-a", peer.dns, "2000-01-01"),
                   Device(DeviceId("old"), NodeId("old"), "box-a", "box-a.example.ts.net", "2000-01-01")]
        client = Mock()
        with patch.object(prune, "inventory", return_value=(client, devices)), patch.object(
                prune, "status", return_value=[peer, old]):
            with self.assertRaisesRegex(RuntimeError, "manual rbox ensure box-a needed"):
                prune.prune([self.box], automatic=True)
        client.delete.assert_not_called()
        client.rename.assert_not_called()

    def test_manual_prune_preserves_explicit_behavior(self) -> None:
        peer = self.peers[0]
        old = replace(peer, hostname="box-a", identity=("old", "nodekey:old"))
        devices = [Device(DeviceId("new"), NodeId(peer.identity[0]), "box-a", peer.dns, "2000-01-01"),
                   Device(DeviceId("old"), NodeId("old"), "box-a", "box-a.example.ts.net", "2000-01-01")]
        client = Mock()
        with patch.object(prune, "inventory", return_value=(client, devices)), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(prune.prune([self.box], peers=[peer, old]), 0)
        client.delete.assert_called_once_with("old")

    def test_device_coming_online_just_before_delete_is_retained(self) -> None:
        peer = self.peers[0]
        old = replace(peer, hostname="box-a", identity=("old", "nodekey:old"))
        devices = [Device(DeviceId("new"), NodeId(peer.identity[0]), "box-a", peer.dns, "2000-01-01"),
                   Device(DeviceId("old"), NodeId("old"), "box-a", "box-a.example.ts.net", "2000-01-01")]
        client = Mock()
        with patch.object(prune, "inventory", return_value=(client, devices)), patch.object(
                prune, "status", side_effect=[[peer], [peer, old]]):
            with self.assertRaisesRegex(RuntimeError, "manual rbox ensure box-a needed"):
                prune.prune([self.box], peers=[peer], automatic=True)
        client.delete.assert_not_called()
        client.rename.assert_not_called()

    def test_second_online_peer_during_ensure_probe_refuses_bootstrap(self) -> None:
        peer = self.peers[0]
        other = replace(peer, hostname="box-a-2", identity=("other", "nodekey:other"))
        remote = Remote(self.box)
        remote.automatic_ensure = True
        with patch.object(remote, "execute", return_value=runner.Result(0, b"old")) as execute:
            with patch("rbox.remote.status", return_value=[peer, other]):
                with self.assertRaisesRegex(RuntimeError, "manual rbox ensure box-a needed"):
                    ensure.ensure(remote)
        execute.assert_called_once()

    def test_healthy_stamp_skew_runs_locked_ensure_and_shows_prefixes(self) -> None:
        peer = self.peers[0]
        remote = Remote(self.box)
        remote.state.contact(peer)
        remote.state.ensured("old-stamp")
        expected = ensure.stamp(self.box)
        commands: list[str] = []
        bootstrapped = False
        def run(argv: list[str], **kwargs: object) -> runner.Result:
            nonlocal bootstrapped
            commands.append(argv[-1])
            if argv[-1] == "--help":
                return runner.Result(0)
            if "stamp-writer.json" in argv[-1]:
                return runner.Result(0, json.dumps({**identity(self.box), "stamp": "old-stamp"}).encode())
            if argv[-1] == "bash -s 2>&1":
                self.assertIn(b"flock -w 9 9", kwargs["data"])
                bootstrapped = True
                return runner.Result(0, b"ensure complete\n")
            return runner.Result(0, expected.encode() if bootstrapped else b"old-stamp")
        remote.lock_timeout = 9
        with patch("rbox.remote.status", return_value=[peer]), patch.object(runner, "run", side_effect=run):
            with patch.object(ensure, "prune_after_ensure"), contextlib.redirect_stdout(io.StringIO()):
                with contextlib.redirect_stderr(io.StringIO()) as output:
                    self.assertEqual(ensure.require(remote), expected)
        self.assertEqual(commands.count("bash -s 2>&1"), 1)
        self.assertIn(expected[:12], output.getvalue())
        self.assertIn("actual old-stamp", output.getvalue())
        self.assertIn("rbox/bootstrap changed since last ensure", output.getvalue())

    def test_ensure_rereads_reset_state_before_forcing_bootstrap(self) -> None:
        remote = Remote(self.box)
        remote.state.data["reset_pending"] = True
        remote.state.save()
        expected = ensure.stamp(self.box)
        def probe(*args: object, **kwargs: object) -> runner.Result:
            State(self.box.name).ensured(expected)
            return runner.Result(0, expected.encode())
        with patch.object(remote, "execute", side_effect=probe) as execute, patch.object(
                ensure, "prune_after_ensure"), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(ensure.ensure(remote), 0)
        execute.assert_called_once()

    def test_foreign_stamp_refuses_auto_heal_and_cli_shows_prefixes(self) -> None:
        expected = ensure.stamp(self.box)
        State(self.box.name).ensured("recorded-stamp")
        from rbox import cli
        for actual in (b"foreign-stamp", b""):
            with self.subTest(actual=actual), patch.object(Remote, "execute", return_value=runner.Result(
                    0, actual)) as execute, patch.object(Remote, "heal") as heal:
                with contextlib.redirect_stderr(io.StringIO()) as output:
                    self.assertEqual(cli.main(["run", "box-a", "--", "true"]), 1)
            self.assertEqual(execute.call_count, 2)
            heal.assert_not_called()
            self.assertIn(expected[:12], output.getvalue())
            self.assertIn(actual.decode()[:12] or "missing", output.getvalue())
            self.assertIn("box was ensured by a different rbox/hiboss configuration", output.getvalue())
            self.assertIn("run `rbox ensure box-a` explicitly", output.getvalue())

    def test_unrecorded_stamp_cannot_claim_client_ownership(self) -> None:
        remote = Remote(self.box)
        with patch.object(remote, "execute", return_value=runner.Result(0, b"old-stamp")), patch.object(
                remote, "heal") as heal:
            with self.assertRaisesRegex(RuntimeError, "different rbox/hiboss configuration"):
                ensure.require(remote)
        heal.assert_not_called()

    def test_post_heal_stamp_mismatch_refuses_job_launch(self) -> None:
        from rbox import jobs
        remote = Remote(self.box)
        remote.state.ensured("old-stamp")
        with patch.object(remote, "execute", side_effect=[runner.Result(0, b"old-stamp"),
                runner.Result(0, json.dumps({**identity(self.box), "stamp": "old-stamp"}).encode()),
                runner.Result(0),
                runner.Result(0, b"still-wrong"), runner.Result(0)]) as execute, patch.object(remote, "heal") as heal:
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaisesRegex(
                    RuntimeError, "Environment stamp does not match after ensure"):
                jobs.start(remote, ["true"])
        heal.assert_called_once()
        self.assertEqual(execute.call_count, 5)

    def test_heal_refuses_foreign_stamp_before_bootstrap(self) -> None:
        remote = Remote(self.box)
        remote.state.ensured("recorded-stamp")
        with patch("rbox.remote.status", return_value=self.peers), patch.object(
                remote, "execute", return_value=runner.Result(0, b"foreign-stamp")) as execute:
            with patch.object(ensure, "prune_after_ensure") as prune_after:
                with self.assertRaisesRegex(RuntimeError, "run `rbox ensure box-a` explicitly"):
                    remote.heal()
        self.assertEqual(execute.call_count, 2)
        prune_after.assert_not_called()
        self.assertFalse(remote.automatic_ensure)
        self.assertEqual(State(self.box.name).data["ensure_stamp"], "recorded-stamp")

    def test_foreign_stamp_appearing_between_probes_refuses_bootstrap(self) -> None:
        remote = Remote(self.box)
        remote.state.ensured("old-stamp")
        with patch("rbox.remote.status", return_value=self.peers), patch.object(
                remote, "execute", side_effect=[runner.Result(0, b"old-stamp"),
                runner.Result(0, json.dumps({**identity(self.box), "stamp": "old-stamp"}).encode()),
                runner.Result(0),
                runner.Result(0, b"foreign-stamp"), runner.Result(0)]) as execute:
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaisesRegex(
                    RuntimeError, "different rbox/hiboss configuration"):
                ensure.require(remote)
        self.assertEqual(execute.call_count, 5)
        self.assertFalse(remote.automatic_ensure)
