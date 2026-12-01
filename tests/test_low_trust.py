# Low-trust configuration and provider wiring regressions.
# Uses fake API responses and the runner seam; no real services or user configuration.
import argparse
import contextlib
import io
import json
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from rbox import cli, config, discovery, fleet, pick, recovery, resolver, runner
from rbox.instabox import api, transport
from rbox.remote import Remote
from rbox.tailscale import prune
import test_core

MACHINE = "m_example0000"


class LowTrustTests(unittest.TestCase):
    def setUp(self) -> None:
        test_core.CoreTests.setUp(self)
        key = self.root / "api-key"
        key.write_text("ibk_example0000\n")
        key.chmod(0o600)
        config.config_path().write_text(
            f'[instabox]\napi_key_file="{key}"\n[[box]]\nname="box-c"\n'
            f'via="instabox"\nmachine="{MACHINE}"\ntrust="low"\nrepos=["demo"]\n')
        self.box = config.load()[0]
        self.raw = {"id": MACHINE, "name": "box-c", "state": "running",
                    "createdAt": "2026-10-01T00:00:00Z", "guestUser": "user"}
        fake = patch.object(api, "transport", side_effect=self.api_transport)
        self.api_mock = fake.start()
        self.addCleanup(fake.stop)

    def api_transport(self, method: str, path: str, headers: dict[str, str],
                      data: bytes | None = None) -> bytes:
        self.assertEqual(method, "GET")
        self.assertEqual(path, f"/v1/machines/{MACHINE}")
        return json.dumps(self.raw).encode()

    def test_config_fields_and_defaults(self) -> None:
        self.assertEqual((self.box.via, self.box.machine, self.box.trust),
                         ("instabox", MACHINE, "low"))
        self.assertEqual(self.box.repos, ("demo",))
        self.assertEqual(self.box.env_allow, ())
        self.assertEqual(config.parse_box({"name": "box-a"}).via, "tailscale")
        low = config.parse_box({"name": "box-a", "trust": "low", "repos": ["demo"]})
        self.assertEqual(low.trust, "low")

    def test_config_rejects_invalid_access(self) -> None:
        valid: dict[str, object] = {"name": "box-c", "via": "instabox", "machine": MACHINE,
                                    "trust": "low", "repos": ["demo"]}
        for change in ({"via": "other"}, {"trust": "other"}, {"machine": ""}, {"trust": "full"},
                       {"repos": []}, {"repos": "demo"}, {"env_allow": [1]},
                       {"hiboss": {}}, {"after_ensure": []}, {"wake": {}}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                config.parse_box({**valid, **change})
        for table in ("", "[instabox]\n", '[instabox]\napi_key_file=3\n'):
            config.config_path().write_text(table + '[[box]]\nname="box-c"\nvia="instabox"\n'
                                             f'machine="{MACHINE}"\ntrust="low"\nrepos=["demo"]')
            with self.subTest(table=table), self.assertRaises(ValueError):
                config.load()

    def test_global_hiboss_does_not_apply(self) -> None:
        from rbox.hiboss import Settings
        with patch.object(config, "parse_hiboss", return_value=Mock(spec=Settings)):
            path = config.config_path()
            path.write_text('[hiboss]\n' + path.read_text())
            self.assertIsNone(config.load()[0].hiboss)

    def test_discovery_and_remote_need_no_tailscale(self) -> None:
        with patch.object(runner, "run", return_value=runner.Result(0)) as run, patch.object(
            transport, "ssh_argv", return_value=["ssh", "gateway"]
        ) as ssh:
            remote = Remote(self.box)
            remote.execute("true").check()
        self.assertEqual(run.call_args.args[0], ["ssh", "gateway", "true"])
        self.assertEqual(remote.peer.via, "instabox")
        self.assertEqual(remote.peer.identity[0], MACHINE)
        ssh.assert_called_once()
        self.api_mock.assert_called_once()

    def test_providers_fail_independently(self) -> None:
        normal = replace(self.box, name=config.BoxName("box-a"), via="tailscale", trust="full")
        unavailable = Mock(side_effect=RuntimeError("Tailscale unavailable"))
        peers = discovery.status([normal, self.box], unavailable)
        peer, stale = discovery.resolve(self.box, peers, resolver.resolve)
        self.assertEqual((peer.hostname, stale), ("box-c", []))
        with patch.object(api, "transport", side_effect=api.ApiError("unavailable")):
            selected, _ = discovery.resolve(normal, self.peers, resolver.resolve)
        self.assertEqual(selected, resolver.resolve(normal.name, self.peers)[0])

    def test_mixed_fleet_reports_tailscale_down(self) -> None:
        normal = replace(self.box, name=config.BoxName("box-a"), via="tailscale", trust="full")
        down = Mock(side_effect=ValueError("Tailscale is not running (BackendState Stopped)"))
        output = io.StringIO()
        with patch.object(cli, "load", return_value=[normal, self.box]), patch.object(
            cli, "status", down
        ), patch.object(fleet, "attempt", return_value=fleet.BoxStatus("box-c", online=True)), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
            code = cli.status_boxes()
        boxes = {item["name"]: item for item in json.loads(output.getvalue())["boxes"]}
        self.assertEqual((code, boxes["box-a"]["probe_step"]), (1, "tailnet-offline"))
        self.assertTrue(boxes["box-c"]["online"])

    def test_run_applies_env_allowlist_and_command_scan_before_contact(self) -> None:
        from rbox import jobs, trust
        remote = Remote(self.box)
        with patch.object(jobs, "require") as require, self.assertRaisesRegex(ValueError, "env_allow"):
            jobs.start(remote, ["true"], "~/.rbox/work/demo/x", env=["TOKEN=fixture"], repo="demo")
        require.assert_not_called()
        with patch.object(jobs, "require", side_effect=RuntimeError("contacted")), patch.object(
            trust, "scan"
        ) as scan, self.assertRaisesRegex(RuntimeError, "contacted"):
            jobs.start(remote, ["make", "check"], "~/.rbox/work/demo/x", repo="demo")
        self.assertEqual(scan.call_args.args[3:], (["make", "check"], []))

    def test_admin_wraps_commands_stdin_and_interactive_shell(self) -> None:
        remote = Remote(self.box)
        with patch.object(remote, "prepare", return_value=["ssh", "gateway"]), patch.object(
            runner, "run", return_value=runner.Result(0)
        ) as run:
            for command, data, interactive in (("bash -s", b"echo fixture", False),
                                                ("", None, True), ("id", None, False)):
                remote.execute(command, data=data, interactive=interactive, admin=True)
                self.assertEqual(run.call_args.args[0][-1], transport.admin_command(command))
                self.assertEqual(run.call_args.kwargs["data"], data)
                self.assertEqual(run.call_args.kwargs["interactive"], interactive)

    def test_transport_returns_dedicated_gateway_argv(self) -> None:
        peer, _ = discovery.resolve(self.box, [], resolver.resolve)
        with patch.object(transport, "ssh_argv", return_value=["ssh", "-F", "/dev/null"]) as ssh:
            argv = Remote(self.box).transport(peer, time.monotonic() + 30, admin=True)
        self.assertEqual(argv, ["ssh", "-F", "/dev/null"])
        self.assertEqual(ssh.call_args.args[:2], ("box-c", MACHINE))
        self.assertEqual(ssh.call_args.kwargs, {"connect_timeout": 10})

    def test_changed_created_at_uses_state_reset_detection(self) -> None:
        remote = Remote(self.box, quiet=True, observation=True)
        with patch.object(transport, "ssh_argv", return_value=["ssh", "gateway"]):
            remote.prepare()
            remote.state.contact(remote.peer)
            remote.state.data["ensure_stamp"] = "fixture"
            remote.state.save()
            self.raw["createdAt"] = "2026-10-02T00:00:00Z"
            with self.assertRaisesRegex(RuntimeError, "identity changed"):
                remote.prepare()
        self.assertTrue(remote.state.data["reset_pending"])
        self.assertNotIn("ensure_stamp", remote.state.data)

    def test_recovery_uses_instabox_identity(self) -> None:
        plan = Mock(identity=(MACHINE, "2026-10-01T00:00:00+00:00"))
        with patch.object(recovery, "status", side_effect=AssertionError("Tailscale called")):
            self.assertFalse(recovery.lost(Remote(self.box), plan))
            self.assertEqual(recovery.reconnect(Remote(self.box)).identity, plan.identity)

    def test_fleet_isolates_api_failure(self) -> None:
        normal = replace(self.box, name=config.BoxName("box-a"), via="tailscale", trust="full")
        with patch.object(api, "transport", side_effect=api.ApiError("no such machine")), patch.object(
            fleet, "attempt", return_value=fleet.BoxStatus(normal.name, online=True, probe="ok")
        ), patch.object(fleet.State, "is_reset", return_value=False):
            samples = fleet.collect([self.box, normal], self.peers)
        self.assertEqual(samples[0].probe, "dns")
        self.assertEqual(samples[1].probe, "ok")

    def test_pick_and_auto_exclude_low_trust_without_discovery(self) -> None:
        probe = Mock(side_effect=AssertionError("low-trust probe"))
        self.assertEqual(pick.rank([self.box], [], probe), [])
        with patch.object(pick, "status", side_effect=AssertionError("Tailscale called")), patch.object(
            pick, "load", return_value=[self.box]
        ), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(pick.pick(), 1)
        with patch.object(pick, "status", side_effect=AssertionError("Tailscale called")):
            with self.assertRaisesRegex(ValueError, "no eligible"):
                pick.select_box(argparse.Namespace(box="auto", action="sync", local="demo"),
                               {self.box.name: self.box})

    def test_pruning_skips_instabox_before_credentials_or_status(self) -> None:
        from rbox.ensure import prune_after_ensure
        with patch.object(prune, "inventory", side_effect=AssertionError("inventory")), patch.object(
            prune, "status", side_effect=AssertionError("Tailscale called")
        ), patch("rbox.ensure.load_tailscale", side_effect=AssertionError("credentials")):
            self.assertEqual(prune.prune([self.box]), 0)
            prune.automatic_safe(self.box, [])
            prune_after_ensure(Remote(self.box))
            Remote(self.box).check_automatic()

    def test_gateway_options_use_certificate_files_and_never_key_material(self) -> None:
        home = transport.directory(self.box.name)
        (home / "id_ed25519").write_text("fixture private key")
        (home / "id_ed25519.pub").write_text("ssh-ed25519 Zml4dHVyZQ==")
        response = {"host": "gateway.example.ts.net", "port": 2222, "username": MACHINE,
                    "certificate": "ssh-ed25519-cert-v01@openssh.com Zml4dHVyZQ==",
                    "expiresAt": "2099-10-01T00:00:00Z",
                    "hostTrust": {"type": "ca", "publicKey": "ssh-ed25519 Zml4dHVyZQ=="}}
        with patch.object(api, "transport", return_value=json.dumps(response).encode()) as request:
            remote = Remote(self.box)
            peer = transport.peer(self.box.name, api.Machine(
                MACHINE, "box-c", "running", self.peers[0].created, "user"))
            argv = remote.transport(peer, time.monotonic() + 30)
        self.assertEqual(request.call_args.args[0], "POST")
        self.assertEqual(argv[:5], ["ssh", "-F", "/dev/null", "-p", "2222"])
        for option in ("StrictHostKeyChecking=yes", "IdentitiesOnly=yes", "IdentityAgent=none",
                       "ForwardAgent=no", "GlobalKnownHostsFile=/dev/null"):
            self.assertIn(option, argv)
        self.assertEqual(argv[-1], f"{MACHINE}@gateway.example.ts.net")
        self.assertNotIn("ibk_example0000", " ".join(argv))
        self.assertNotIn(response["certificate"], " ".join(argv))
        self.assertTrue((home / "known_hosts").read_text().startswith(
            "@cert-authority [gateway.example.ts.net]:2222 "))

    def test_cli_probes_instabox_without_tailscale(self) -> None:
        with patch.object(cli, "status", side_effect=AssertionError("Tailscale called")), patch.object(
            fleet.State, "is_reset", return_value=False
        ), patch.object(
            fleet, "attempt", return_value=fleet.BoxStatus(self.box.name, probe="ok")
        ), patch.object(
            cli.shutil, "which", return_value=None
        ), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.status_boxes(), 0)
            self.assertEqual(cli.list_boxes(), 0)
            self.assertEqual(cli.doctor(), 0)
        self.assertGreaterEqual(self.api_mock.call_count, 3)
