# Stable-name CLI integration tests with synthetic devices and mocked transports.
# Covers pruning, ensure and read-only list; depends on unittest and core fixtures.
import contextlib
import io
import json
import unittest
from dataclasses import replace
from unittest.mock import patch

from rbox import cli, config, ensure, fleet, runner
from rbox.remote import Remote
from rbox.state import State
from rbox.tailscale import api
import test_core


class TailscaleTests(unittest.TestCase):
    def setUp(self) -> None:
        test_core.CoreTests.setUp(self)
        self.secret = "synthetic-oauth-secret"
        secret_file = self.root / "secret"
        secret_file.write_text(self.secret + "\n")
        secret_file.chmod(0o600)
        with config.config_path().open("a") as stream:
            stream.write('\n[tailscale]\ntailnet="-"\noauth_client_id="k000example"\n'
                         'oauth_secret_file="~/secret"\n')
        self.devices = [
            {"id": "123", "nodeId": "old-node", "hostname": "box-a",
             "name": "box-a.example.ts.net", "lastSeen": "2026-09-01T00:00:00Z"},
            {"id": "456", "nodeId": self.peers[0].identity[0], "hostname": "box-a",
             "name": "box-a-1.example.ts.net", "lastSeen": "2026-09-12T00:00:00Z"},
            {"id": "789", "nodeId": "unrelated-node", "hostname": "box-a-2",
             "name": "box-a-2.example.ts.net", "lastSeen": "2026-09-01T00:00:00Z"},
        ]
        self.calls: list[tuple[str, str, bytes | None]] = []
        self.failure = ""
        for target in ("rbox.cli.status", "rbox.tailscale.prune.status"):
            mock = patch(target, return_value=self.peers)
            mock.start()
            self.addCleanup(mock.stop)
        transport = patch.object(api, "transport", side_effect=self.transport)
        transport.start()
        self.addCleanup(transport.stop)
        probe = patch("rbox.fleet.probe", side_effect=lambda box, peer, timeout, reset: fleet.BoxStatus(box.name, online=True, probe="ok"))
        probe.start()
        self.addCleanup(probe.stop)

    def transport(self, method: str, path: str, headers: dict[str, str],
                  data: bytes | None = None) -> bytes:
        self.calls.append((method, path, data))
        if path == self.failure:
            raise api.ApiError("Tailscale API failed (HTTP 403)")
        if path == "/oauth/token":
            return b'{"access_token":"synthetic-token"}'
        if method == "GET":
            return json.dumps({"devices": self.devices}).encode()
        return b""

    def invoke(self, *args: str) -> tuple[int, str]:
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            code = cli.main(list(args))
        self.assertNotIn(self.secret, output.getvalue())
        self.assertNotIn("synthetic-token", output.getvalue())
        return code, output.getvalue()

    def test_prune_deletes_exact_hostname_and_renames_live_node(self) -> None:
        code, output = self.invoke("prune-stale", "box-a")
        self.assertEqual(code, 0)
        self.assertEqual(output.splitlines(), [
            "rbox: box-a deleted stale device 123 (last seen 2026-09-01)",
            "rbox: box-a renamed box-a-1 -> box-a",
        ])
        self.assertEqual(self.calls[2:], [("DELETE", "/device/123", None),
                         ("POST", "/device/456/name", b'{"name": "box-a"}')])

    def test_dry_run_defaults_to_all_boxes_and_never_mutates(self) -> None:
        code, output = self.invoke("prune-stale", "--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("would delete stale device 123", output)
        self.assertIn("would rename box-a-1 -> box-a", output)
        self.assertEqual([call[0] for call in self.calls], ["POST", "GET"])

    def test_clean_live_name_does_not_rename(self) -> None:
        self.devices[1]["name"] = "box-a.example.ts.net"
        code, output = self.invoke("prune-stale")
        self.assertEqual(code, 0)
        self.assertNotIn("rename", output)
        self.assertEqual(len(self.calls), 3)

    def test_unresolved_box_is_skipped(self) -> None:
        self.peers.clear()
        code, output = self.invoke("prune-stale")
        self.assertEqual(code, 0)
        self.assertIn("box-a skipped: no matching Tailscale peer", output)
        self.assertEqual(len(self.calls), 2)

    def test_missing_live_api_device_never_deletes_anything(self) -> None:
        self.devices.pop(1)
        code, output = self.invoke("prune-stale")
        self.assertEqual(code, 0)
        self.assertIn("skipped: live device missing", output)
        self.assertEqual(len(self.calls), 2)

    def test_api_failures_return_one(self) -> None:
        for path in ("/oauth/token", "/tailnet/-/devices", "/device/123", "/device/456/name"):
            self.failure = path
            with self.subTest(path=path):
                code, output = self.invoke("prune-stale")
                self.assertEqual(code, 1)
                self.assertIn("HTTP 403", output)

    def test_failure_continues_to_next_box(self) -> None:
        with config.config_path().open("a") as stream:
            stream.write('\n[[box]]\nname="box-b"\n')
        self.peers[:] = [self.peers[0], replace(self.peers[0], hostname="box-b",
                                              identity=("node-b", "example"))]
        self.devices.append({"id": "999", "nodeId": "node-b", "hostname": "box-b",
                             "name": "box-b-1.example.ts.net", "lastSeen": "2026-09-12"})
        self.failure = "/device/123"
        code, output = self.invoke("prune-stale")
        self.assertEqual(code, 1)
        self.assertIn("box-b renamed box-b-1 -> box-b", output)

    def test_list_counts_stale_devices_without_writes(self) -> None:
        state = State(self.box.name)
        state.contact(replace(self.peers[0], identity=("old-node", "example")))
        state.known_hosts.write_text("synthetic host key")
        before = state.path.read_bytes()
        code, output = self.invoke("list")
        self.assertEqual(code, 0)
        self.assertIn("RESET STALE 1", output)
        self.assertEqual([call[0] for call in self.calls], ["POST", "GET"])
        self.assertEqual(state.path.read_bytes(), before)
        self.assertTrue(state.known_hosts.exists())

    def test_ensure_prunes_after_noop_and_bootstrap_and_only_warns(self) -> None:
        for noop in (True, False):
            for failure in ("", "/oauth/token", "/device/123"):
                self.failure = failure
                self.calls.clear()
                results = ([runner.Result(0, ensure.stamp(self.box).encode())] if noop else
                           [runner.Result(0), runner.Result(0, b"ensure complete\n")])
                with self.subTest(noop=noop, failure=failure), patch.object(
                    Remote, "execute", side_effect=results
                ):
                    code, output = self.invoke("ensure", "box-a")
                self.assertEqual(code, 0)
                self.assertTrue(self.calls)
                self.assertEqual("warning:" in output, bool(failure))

    def test_failed_ensure_does_not_contact_api(self) -> None:
        with patch.object(Remote, "execute", return_value=runner.Result(1)):
            self.assertEqual(self.invoke("ensure", "box-a")[0], 1)
        self.assertFalse(self.calls)

    def test_unknown_box_is_rejected_before_api_contact(self) -> None:
        self.assertEqual(self.invoke("prune-stale", "box-b")[0], 1)
        self.assertFalse(self.calls)

    def test_selected_peer_id_wins_over_api_order_and_hostname_suffix(self) -> None:
        self.peers[:] = [replace(self.peers[0], hostname="box-a-2")]
        self.devices.reverse()
        code, output = self.invoke("prune-stale", "box-a", "box-a")
        self.assertEqual(code, 0)
        self.assertEqual(output.count("deleted stale device 123"), 1)
        self.assertIn(("POST", "/device/456/name", b'{"name": "box-a"}'), self.calls)

    def test_list_without_stale_devices_keeps_dash(self) -> None:
        self.devices.pop(0)
        code, output = self.invoke("list")
        self.assertEqual(code, 0)
        self.assertEqual(output.splitlines()[1].split()[4], "-")

    def test_ensure_uses_the_peer_it_successfully_contacted(self) -> None:
        remote = Remote(self.box)
        remote.peer = self.peers[0]
        self.peers.clear()
        with patch.object(remote, "execute", return_value=runner.Result(0, ensure.stamp(self.box).encode())):
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(ensure.ensure(remote), 0)
        self.assertIn("renamed box-a-1 -> box-a", output.getvalue())
