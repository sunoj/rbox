# Config, fixture resolution, reset and transport regression tests.
# Provides shared lock assertions; uses unittest and a substituted runner, never real peers.
import contextlib
import io
import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from rbox import cli, config, resolver, runner
from rbox.remote import Remote
from rbox.state import State

FIXTURE = Path(__file__).parent / "fixtures/tailscale-status.json"
STOPPED = FIXTURE.with_name("tailscale-status-stopped.json")


def job_lock_end(case: unittest.TestCase, script: str, timeout: float) -> int:
    """Assert ordered shared-box/exclusive-repo/exclusive-slot acquisition before work."""
    hierarchy = ('fcntl.flock(8, fcntl.LOCK_SH | fcntl.LOCK_NB)',
                 'fcntl.flock(9, fcntl.LOCK_SH | fcntl.LOCK_NB)',
                 'fcntl.flock(7, fcntl.LOCK_EX | fcntl.LOCK_NB)',
                 'fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)')
    position = 0
    for step in hierarchy:
        position = script.find(step, position)
        case.assertGreaterEqual(position, 0, step)
    case.assertIn('exec 7>"$HOME/.rbox/locks/"', script)
    case.assertIn('/locks/slot-', script)
    case.assertIn('deadline = time.monotonic() + timeout', script)
    start = script.index('python3 -c ', script.index('slot_fds=()'))
    case.assertIn(f' {timeout:g} "${{slot_fds[@]}}"', script[start:])
    if 'rbox_slot=$(python3 -c ' not in script:
        case.assertIn('> "$HOME/.rbox/slot-$$.tmp" &', script[start:])
        case.assertLess(script.index('wait "$rbox_waiter"', start),
                        script.index('rbox_slot=$(cat', start))
    case.assertNotIn(f'flock -w {timeout:g} 9', script)
    end = 'export RBOX_SLOT=${rbox_slot:-0}'
    return script.index(end, start) + len(end)


class CoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.env = patch.dict(os.environ, {
            "HOME": str(self.root), "XDG_CONFIG_HOME": str(self.root / "config"),
            "XDG_STATE_HOME": str(self.root / "state"), "RBOX_CONFIG": ""})
        self.env.start()
        self.addCleanup(self.env.stop)
        config.config_path().parent.mkdir(parents=True)
        config.config_path().write_text('[[box]]\nname="box-a"\ntools={rust="stable"}\n')
        self.box = config.load()[0]
        raw = json.loads(FIXTURE.read_bytes())
        self.peers = [resolver.parse_peer(p) for p in raw["Peer"].values()]

    def test_config_xdg_and_override(self) -> None:
        self.assertEqual(self.box.name, "box-a")
        self.assertEqual(self.box.user, "builder")
        self.assertEqual(self.box.admin, "root")
        alternate = self.root / "alternate.toml"
        alternate.write_text('[[box]]\nname="box-b"\n')
        with patch.dict(os.environ, {"RBOX_CONFIG": str(alternate)}):
            self.assertEqual(config.load()[0].name, "box-b")

    def test_invalid_configuration_is_rejected(self) -> None:
        for text in ('[[box]]\nname="../bad"', '[[box]]\nname="box-a"\njobs=true',
                     '[[box]]\nname="box-a"\nuser="root"',
                     '[[box]]\nname="box-a"\nadmin="bad;user"',
                     '[[box]]\nname="box-a"\npackages=["--bad"]',
                     '[[box]]\nname="box-a"\n[[box]]\nname="box-a"'):
            config.config_path().write_text(text)
            with self.assertRaises(ValueError):
                config.load()

    def test_foundry_is_optional_and_accepts_channels_and_tags(self) -> None:
        self.assertNotIn("foundry", self.box.tools)
        for version in ("stable", "nightly", "v1.3.5", "v1.3.5-rc.1"):
            with self.subTest(version=version):
                config.config_path().write_text(f'[[box]]\nname="box-a"\ntools={{foundry="{version}"}}\n')
                self.assertEqual(config.load()[0].tools["foundry"], version)

    def test_invalid_foundry_values_are_rejected(self) -> None:
        for version in (None, True, 123, [], {}, "", "--force", "../v1", "v1/2",
                        "stable;id", "$(id)", "stable nightly", "stable\n", "vé1"):
            with self.subTest(version=version), self.assertRaisesRegex(
                ValueError, "Invalid box tools.foundry"
            ):
                config.parse_box({"name": "box-a", "tools": {"foundry": version}})

    def test_fixture_resolves_names(self) -> None:
        with patch.object(runner, "run", return_value=runner.Result(0, FIXTURE.read_bytes())):
            peer, stale = resolver.resolve("box-a", resolver.status())
        self.assertEqual(peer.dns, "box-a-1.example.ts.net")
        self.assertTrue(peer.online)
        self.assertEqual(stale, [])

    def test_empty_tailscale_status_body_is_named_not_a_json_traceback(self) -> None:
        with patch.object(runner, "run", return_value=runner.Result(0, b"")):
            with self.assertRaisesRegex(ValueError, r"returned no JSON"):
                resolver.status()

    def test_status_without_backend_state_names_the_missing_field(self) -> None:
        raw = json.loads(STOPPED.read_bytes())
        del raw["BackendState"]
        with patch.object(runner, "run", return_value=runner.Result(0, json.dumps(raw).encode())):
            with self.assertRaisesRegex(ValueError, r"BackendState missing.*tailscale up"):
                resolver.status()

    def test_stopped_tailscale_fails_every_command_despite_cached_online_peers(self) -> None:
        self.assertTrue(all(p["Online"] for p in json.loads(STOPPED.read_bytes())["Peer"].values()))
        with patch.object(runner, "run", return_value=runner.Result(0, STOPPED.read_bytes())) as run:
            with self.assertRaisesRegex(ValueError, r"BackendState Stopped.*tailscale up"):
                resolver.status()
            for arguments, code in ((["list"], 1), (["status", "--json"], 1), (["doctor"], 1),
                                    (["pick"], 1), (["ensure", "box-a"], 1)):
                with self.subTest(command=arguments[0]), contextlib.redirect_stdout(
                        io.StringIO()) as output, contextlib.redirect_stderr(io.StringIO()) as error:
                    self.assertEqual(cli.main(arguments), code)
                self.assertIn("BackendState Stopped", output.getvalue() + error.getvalue())
                self.assertIn("tailscale up", output.getvalue() + error.getvalue())
        self.assertTrue(all(call.args[0][:2] == ["tailscale", "status"] for call in run.call_args_list))

    def test_newest_online_peer_wins_and_stale_reported(self) -> None:
        old = self.peers[0]
        new = replace(old, hostname="box-a-1", created=old.created.replace(year=2027))
        offline = replace(new, online=False, created=new.created.replace(year=2028))
        peer, stale = resolver.resolve("box-a", [old, new, offline])
        self.assertEqual(peer, new)
        self.assertEqual(len(stale), 2)
        with self.assertRaises(ValueError):
            resolver.resolve("box", self.peers)

    def test_reset_invalidates_stamp_and_host_key_until_ensure(self) -> None:
        state = State(self.box.name)
        state.contact(self.peers[0])
        state.ensured("stamp")
        state.known_hosts.write_text("old host key")
        changed = replace(self.peers[0], identity=("new-id", "nodekey:new"))
        self.assertTrue(state.detect(changed))
        self.assertNotIn("ensure_stamp", state.data)
        self.assertFalse(state.known_hosts.exists())
        state.contact(changed)
        self.assertTrue(State(self.box.name).detect(changed))
        state.ensured("new-stamp")
        self.assertFalse(state.detect(changed))

    def test_list_does_not_record_an_uncontacted_peer(self) -> None:
        with patch("rbox.cli.status", return_value=self.peers), patch(
                "rbox.fleet.probe", side_effect=RuntimeError("offline")), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["list"]), 0)
        self.assertFalse(State(self.box.name).path.exists())

    def test_transport_uses_tailscale_and_records_success(self) -> None:
        with patch("rbox.remote.status", return_value=self.peers), patch.object(
            runner, "run", return_value=runner.Result(0)
        ) as run:
            Remote(self.box).execute("true")
        self.assertEqual(run.call_args.args[0],
                         ["tailscale", "ssh", "builder@box-a-1.example.ts.net", "true"])
        self.assertGreater(run.call_args.kwargs["timeout"], 0)
        self.assertEqual(State(self.box.name).data["identity"], list(self.peers[0].identity))

    def test_ssh_single_argument_is_a_remote_command_line_and_words_are_quoted(self) -> None:
        cases = [(["ssh", "box-a", "df -h / | tail -1; uptime"], "df -h / | tail -1; uptime"),
                 (["ssh", "box-a", "--", "df -h / | tail -1"], "df -h / | tail -1"),
                 (["ssh", "box-a", "ls", "a b"], "ls 'a b'"),
                 (["ssh", "box-a", "--", "echo", "x;y"], "echo 'x;y'")]
        for argv, line in cases:
            with self.subTest(argv=argv), patch("rbox.remote.status", return_value=self.peers), \
                    patch.object(runner, "run", return_value=runner.Result(0)) as run:
                self.assertEqual(cli.main(argv), 0)
            self.assertEqual(run.call_args.args[0][-1], line)
            self.assertTrue(run.call_args.kwargs["interactive"])
        with patch("rbox.remote.status", return_value=self.peers), \
                patch.object(runner, "run", return_value=runner.Result(0)) as run:
            self.assertEqual(cli.main(["ssh", "box-a"]), 0)
        self.assertEqual(run.call_args.args[0][-1], "builder@box-a-1.example.ts.net")

    def test_admin_transport_is_explicit_and_does_not_change_build_user(self) -> None:
        with patch("rbox.remote.status", return_value=self.peers), patch.object(
            runner, "run", return_value=runner.Result(0)
        ) as run:
            remote = Remote(self.box)
            remote.execute("true", admin=True)
            self.assertIn("root@box-a-1.example.ts.net", run.call_args.args[0])
            remote.execute("true")
            self.assertIn("builder@box-a-1.example.ts.net", run.call_args.args[0])

    def test_offline_flag_does_not_veto_successful_transport(self) -> None:
        with patch("rbox.remote.status", return_value=[replace(self.peers[0], online=False)]), patch.object(
                runner, "run", return_value=runner.Result(0)) as run:
            self.assertEqual(Remote(self.box).execute("true").code, 0)
        self.assertEqual(run.call_args.args[0][-1], "true")
        self.assertEqual(State(self.box.name).data["identity"], list(self.peers[0].identity))

    def test_box_without_ssh_host_keys_fails_with_remedy_before_transport(self) -> None:
        raw = next(iter(json.loads(FIXTURE.read_bytes())["Peer"].values()))
        self.assertTrue(resolver.parse_peer(raw).tailscale_ssh)
        without_keys = {k: v for k, v in raw.items() if k != "sshHostKeys"}
        self.assertFalse(resolver.parse_peer(without_keys).tailscale_ssh)
        disabled = [replace(self.peers[0], tailscale_ssh=False)]
        with patch("rbox.remote.status", return_value=disabled), patch.object(
            runner, "run", return_value=runner.Result(0)
        ) as run:
            with self.assertRaisesRegex(RuntimeError, "tailscale set --ssh"):
                Remote(self.box).execute("true")
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.args[0], ["tailscale", "ssh", "--help"])

    def test_fallback_only_for_missing_tailscale_ssh(self) -> None:
        with patch("rbox.remote.status", return_value=self.peers), patch.object(
            runner, "run", side_effect=[runner.Result(1, stderr=b"unknown subcommand: ssh"), runner.Result(0)]
        ) as run:
            Remote(self.box).execute("true")
        self.assertEqual(run.call_args.args[0][0], "ssh")
        self.assertIn("StrictHostKeyChecking=accept-new", run.call_args.args[0])
        with patch("rbox.remote.status", return_value=self.peers), patch.object(
            runner, "run", return_value=runner.Result(1, stderr=b"permission denied")
        ) as run:
            with self.assertRaisesRegex(RuntimeError, "permission denied"):
                Remote(self.box).execute("true")
        self.assertEqual(run.call_count, 1)

    def test_failed_contact_does_not_record_identity(self) -> None:
        with patch("rbox.remote.status", return_value=self.peers), patch.object(
            runner, "run", side_effect=[runner.Result(0), runner.Result(1)]
        ):
            Remote(self.box).execute("false")
        self.assertFalse(State(self.box.name).path.exists())

    def test_identity_change_between_calls_aborts(self) -> None:
        changed = replace(self.peers[0], identity=("new", "nodekey:new"))
        with patch("rbox.remote.status", side_effect=[self.peers, [changed]]), patch.object(
                runner, "run", return_value=runner.Result(0)):
            remote = Remote(self.box)
            remote.execute("true")
            with self.assertRaisesRegex(RuntimeError, "identity changed"):
                remote.execute("true")
