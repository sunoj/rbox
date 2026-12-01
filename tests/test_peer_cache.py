# Peer-map persistence and the sandbox fallback: bounded age, Running only, never identity evidence.
# Uses temporary state and substituted CLI results; never contacts Tailscale.
import contextlib
import io
import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from rbox import config, peer_cache, resolver, runner
from rbox.remote import Remote
from rbox.state import State
from rbox.tailscale import prune

FIXTURE = Path(__file__).parent / "fixtures/tailscale-status.json"
SANDBOX = b"The Tailscale CLI failed to start: Failed to load preferences.\n\n"
IDENTITY = ["synthetic-box-a", "nodekey:synthetic-box-a"]


class PeerCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        env = patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root / "state"),
                                      "XDG_CONFIG_HOME": str(self.root / "config"), "RBOX_CONFIG": ""})
        env.start()
        self.addCleanup(env.stop)
        for name, value in (("_ANNOUNCED", set()), ("command", "submit")):
            patched = patch.object(peer_cache, name, value)
            patched.start()
            self.addCleanup(patched.stop)
        config.config_path().parent.mkdir(parents=True)
        config.config_path().write_text('[[box]]\nname="box-a"\n')
        self.box = config.load()[0]
        self.path = peer_cache.path()

    def run_status(self, result: runner.Result, now: float | None = None) -> list[resolver.Peer]:
        with patch.object(runner, "run", return_value=result), patch.object(
                peer_cache.time, "time", return_value=now or 1000.0):
            return resolver.status()

    def live(self, now: float = 1000.0) -> list[resolver.Peer]:
        return self.run_status(runner.Result(0, FIXTURE.read_bytes()), now)

    def cached(self, now: float = 1060.0) -> list[resolver.Peer]:
        with contextlib.redirect_stderr(io.StringIO()):
            return self.run_status(runner.Result(0, SANDBOX), now)

    def record(self, **values: object) -> None:
        state = State(self.box.name)
        state.data.update({"identity": IDENTITY, "ensure_stamp": "stamp"}, **values)
        state.save()

    def test_live_status_writes_validated_running_map_atomically(self) -> None:
        peers = self.live()
        saved = json.loads(self.path.read_text())
        self.assertEqual((saved["BackendState"], saved["saved_at"]), ("Running", 1000.0))
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
        restored = [peer_cache.decode(raw, 5.0) for raw in saved["peers"]]
        self.assertEqual(restored, peers)
        self.assertEqual(restored[0].host_keys, ("ssh-ed25519 AAAAexamplefixturekey",))
        self.assertTrue(all(peer.cache_age is None for peer in peers))

    def test_sandboxed_cli_without_json_falls_back_and_names_the_age(self) -> None:
        peers = self.live()
        before = self.path.read_bytes()
        with contextlib.redirect_stderr(io.StringIO()) as error:
            fallback = self.run_status(runner.Result(0, SANDBOX), 1120.0)
        self.assertEqual(fallback, peers)
        self.assertEqual({peer.cache_age for peer in fallback}, {120.0})
        self.assertIn("peer map from cache, age 120s", error.getvalue())
        self.assertIn("Failed to load preferences", error.getvalue())
        self.assertEqual(self.path.read_bytes(), before)

    def test_missing_daemon_exit_status_never_uses_the_cache(self) -> None:
        self.live()
        failure = runner.Result(1, b"", b"failed to connect to local Tailscale service\n")
        with self.assertRaisesRegex(RuntimeError, "failed to connect"):
            self.run_status(failure, 1060.0)

    def test_stale_and_future_caches_are_refused(self) -> None:
        self.live()
        for now in (1000.0 + peer_cache.MAX_AGE + 1, 999.0):
            with self.subTest(now=now), self.assertRaisesRegex(ValueError, "stale or future-dated"):
                self.cached(now)
        with self.assertRaisesRegex(ValueError, "no JSON.*peer cache unavailable"):
            self.path.unlink()
            self.cached()

    def test_nonrunning_live_status_never_uses_or_rewrites_the_cache(self) -> None:
        self.live()
        before = self.path.read_bytes()
        for state in ("Stopped", "Starting", "NeedsLogin"):
            raw = json.loads(FIXTURE.read_bytes())
            raw["BackendState"] = state
            with self.subTest(state=state), self.assertRaisesRegex(ValueError, "not running"):
                self.run_status(runner.Result(0, json.dumps(raw).encode()), 1060.0)
        self.assertEqual(self.path.read_bytes(), before)

    def test_tampered_cache_is_refused(self) -> None:
        self.live()
        original = json.loads(self.path.read_text())
        edits = [("BackendState", "Stopped"), ("DNSName", "bad;host"), ("IP", "192.0.2.1"),
                 ("HostKeys", ["ssh-ed25519 AAAA\nevil"]), ("Path", "relay (DERP $(id))")]
        for key, value in edits:
            raw = json.loads(json.dumps(original))
            target = raw if key == "BackendState" else raw["peers"][0]
            target[key] = value
            self.path.write_text(json.dumps(raw))
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "peer cache unavailable"):
                self.cached()

    def test_cached_peers_never_write_identity_contact_or_reset(self) -> None:
        self.live()
        peer = self.cached()[0]
        self.record()
        before = State(self.box.name).path.read_bytes()
        with self.assertRaisesRegex(RuntimeError, "reset detection refused: peer map from cache"):
            State(self.box.name).detect(peer)
        State(self.box.name).contact(replace(peer, ip="100.64.0.9"))
        self.assertEqual(State(self.box.name).path.read_bytes(), before)
        for values in ({"identity": ["other", "nodekey:other"]}, {"reset_pending": True},
                       {"ensure_stamp": None}):
            self.record(**values)
            before = State(self.box.name).path.read_bytes()
            with self.subTest(values=values), self.assertRaisesRegex(RuntimeError, "refused"):
                with patch.object(resolver, "status", return_value=[peer]), patch(
                        "rbox.remote.status", return_value=[peer]):
                    Remote(self.box).prepare()
            self.assertEqual(State(self.box.name).path.read_bytes(), before)

    def test_cached_peers_refuse_prune_rename_and_stamp_decisions(self) -> None:
        self.live()
        peers = self.cached()
        with patch.object(prune, "inventory", return_value=(object(), [])), self.assertRaisesRegex(
                RuntimeError, "device cleanup or rename refused"):
            prune.prune([self.box], peers=peers)
        with self.assertRaisesRegex(RuntimeError, "device cleanup or rename refused"):
            prune.check_automatic(self.box, peers, [])
        remote = Remote(self.box)
        remote.peer = peers[0]
        with self.assertRaisesRegex(RuntimeError, "bootstrap and stamp write refused"):
            peer_cache.ensure_noop(remote, False)
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertTrue(peer_cache.ensure_noop(remote, True))
        self.assertIn("local state not updated", output.getvalue())

    def test_cached_transport_is_openssh_pinned_to_advertised_keys(self) -> None:
        self.live()
        peer = self.cached()[0]
        argv = Remote(self.box).transport(peer, float("inf"))
        self.assertEqual(argv[:3], ["ssh", "-F", "/dev/null"])
        self.assertEqual(argv[-1], "builder@100.64.0.2")
        options = dict(argv[index + 1].split("=", 1) for index, word in enumerate(argv) if word == "-o")
        self.assertEqual(options["StrictHostKeyChecking"], "yes")
        self.assertEqual(options["HostKeyAlias"], "box-a-1.example.ts.net")
        self.assertEqual(Path(options["UserKnownHostsFile"]).read_text(),
                         "box-a-1.example.ts.net ssh-ed25519 AAAAexamplefixturekey\n")
        with self.assertRaisesRegex(RuntimeError, "no SSH host keys"):
            Remote(self.box).transport(replace(peer, host_keys=()), float("inf"))

    def test_only_the_sandbox_signature_uses_the_cache(self) -> None:
        self.live()
        for body in (b"", b"not json\n", b"<html>proxy error</html>"):
            with self.subTest(body=body), self.assertRaises(ValueError) as caught:
                self.run_status(runner.Result(0, body), 1060.0)
            self.assertNotIn("peer cache", str(caught.exception))

    def test_cached_policy_denial_returns_the_result_without_reset_detection(self) -> None:
        self.live()
        peer = self.cached()[0]
        remote = Remote(self.box)
        denied = runner.Result(255, b"", b"tailnet policy does not permit you to SSH\n")

        def prepared(*_: object) -> tuple[list[str], float]:
            remote.peer = peer
            return ["ssh"], 10.0
        with patch.object(remote, "prepare_request", side_effect=prepared), patch.object(
                runner, "run", return_value=denied), patch(
                "rbox.remote.status", return_value=[peer]) as live:
            self.assertIs(remote.execute("true", launch=True), denied)
        live.assert_not_called()
