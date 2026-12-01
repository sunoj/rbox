# Legacy job commands never run on a cached peer map: refused at first discovery with exit 75.
# Substitutes the CLI runner; asserts no remote transport and no box-loss recovery is reached.
import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from rbox import cli, config, peer_cache, recovery, resolver, runner
from rbox.job_records import Plan
from rbox.remote import Remote

FIXTURE = Path(__file__).parent / "fixtures/tailscale-status.json"
SANDBOX = b"The Tailscale CLI failed to start: Failed to load preferences.\n\n"
JOB = "0" * 32
IDENTITY = ("synthetic-box-a", "nodekey:synthetic-box-a")
LEGACY = (["run", "box-a", "--", "true"], ["exec", "box-a", ".", "--", "true"],
          ["wait", "box-a", JOB], ["log", "box-a", JOB], ["fetch", "box-a", "~/a", "b"],
          ["sync", "box-a", "."], ["ssh", "box-a", "--", "true"], ["cancel", "box-a", JOB],
          ["clean", "box-a"], ["run", "auto", "--", "true"])
TRANSPORT = ("ssh", "rsync", "tailscale")


class LegacyRefusalTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        env = patch.dict(os.environ, {"XDG_STATE_HOME": str(root / "state"),
                                      "XDG_CONFIG_HOME": str(root / "config"), "RBOX_CONFIG": ""})
        env.start()
        self.addCleanup(env.stop)
        for name, value in (("_ANNOUNCED", set()), ("command", "")):
            patched = patch.object(peer_cache, name, value)
            patched.start()
            self.addCleanup(patched.stop)
        config.config_path().parent.mkdir(parents=True)
        config.config_path().write_text('[[box]]\nname="box-a"\n')
        self.box = config.load()[0]
        self.calls: list[list[str]] = []

    def fake(self, argv: list[str], *_: object, **__: object) -> runner.Result:
        if argv[:3] == ["tailscale", "status", "--json"]:
            return runner.Result(0, self.status)
        if argv[0] in TRANSPORT:
            self.calls.append(argv)
        return runner.Result(0, b"")

    def prime(self) -> None:
        self.status = FIXTURE.read_bytes()
        with patch.object(runner, "run", side_effect=self.fake):
            resolver.status()  # Writes a valid, fresh peer cache.
        self.status = SANDBOX

    def test_every_legacy_command_is_refused_before_transport_or_recovery(self) -> None:
        for cached in (True, False):
            self.prime()
            if not cached:
                peer_cache.path().unlink()
            for argv in LEGACY:
                self.calls.clear()
                with self.subTest(argv=argv, cached=cached), patch.object(
                        runner, "run", side_effect=self.fake), patch.object(
                        recovery, "load", return_value=Plan("box-a", IDENTITY)), patch.object(
                        recovery, "lost", side_effect=AssertionError("recovery reached")), patch.object(
                        recovery, "reconnect", side_effect=AssertionError("recovery reached")), \
                        contextlib.redirect_stderr(io.StringIO()) as error, \
                        contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(cli.main(argv), 75, error.getvalue())
                    self.assertIn(f"rbox: {argv[0]} needs a live Tailscale peer map; inside a sandbox "
                                  "use rbox submit/resume", error.getvalue())
                    self.assertNotIn("peer map from cache", error.getvalue())
                    self.assertEqual(self.calls, [])

    def test_exec_result_file_records_a_refusal_as_not_started(self) -> None:
        self.prime()
        result = Path(os.environ["XDG_STATE_HOME"]) / "result.json"
        with patch.object(runner, "run", side_effect=self.fake), \
                contextlib.redirect_stderr(io.StringIO()):
            code = cli.main(["exec", "box-a", ".", "--result-file", str(result), "--", "true"])
        self.assertEqual(code, 75)
        outcome = json.loads(result.read_text())
        self.assertEqual((outcome["phase"], outcome["reason"], outcome["job"]),
                         ("not_started", "unreachable", None))

    def test_refusal_after_launch_keeps_the_launched_phase(self) -> None:
        from rbox import exec_result
        outcome = exec_result.Outcome(phase="unknown", job="0" * 32)
        token = exec_result.CURRENT.set(outcome)
        try:
            exec_result.failure(peer_cache.Refused())
        finally:
            exec_result.CURRENT.reset(token)
        self.assertEqual((outcome.phase, outcome.reason, outcome.job), ("unknown", "unreachable", "0" * 32))

    def test_recovery_lost_never_receives_cached_peers(self) -> None:
        self.prime()
        peer_cache.command = "wait"
        with patch.object(runner, "run", side_effect=self.fake), self.assertRaises(peer_cache.Refused):
            recovery.lost(Remote(self.box), Plan("box-a", ("someone-else", "nodekey:x")))
        with patch.object(runner, "run", side_effect=self.fake), self.assertRaises(peer_cache.Refused):
            recovery.reconnect(Remote(self.box), timeout=1)

    def test_durable_commands_keep_the_cache(self) -> None:
        self.prime()
        for command in sorted(peer_cache.COMMANDS):
            peer_cache.command = command
            with self.subTest(command=command), patch.object(runner, "run", side_effect=self.fake), \
                    contextlib.redirect_stderr(io.StringIO()):
                self.assertTrue(all(peer.cache_age is not None for peer in resolver.status()))


if __name__ == "__main__":
    unittest.main()
