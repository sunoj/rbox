# host_key = follow: the strict tailnet path while the live key matches the advertisement, OpenSSH
# pinned to the live key (with a notice) when it differs, and never for pinned boxes or cached peers.
import base64
import contextlib
import io
import json
import os
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from rbox import config, resolver, runner
from rbox.remote import Remote
from rbox.state import State
from rbox.tailscale import follow

FIXTURE = Path(__file__).parent / "fixtures/tailscale-status.json"
LIVE = "ssh-ed25519 " + base64.b64encode(b"\x00\x00\x00\x0bssh-ed25519" + bytes(range(32))).decode()
RSA, ECDSA = "ssh-rsa AAAAB3NzaC1yc2EAAAADAQAB", "ecdsa-sha2-nistp256 AAAAE2VjZHNhLXNoYTItbmlzdHAyNTY="


def scanned(ip: str, *keys: str) -> runner.Result:
    return runner.Result(0, stdout="".join(f"{ip} {key}\n" for key in keys).encode())


def known_hosts(argv: list[str]) -> str:
    return Path(next(a.split("=", 1)[1] for a in argv if a.startswith("UserKnownHostsFile="))).read_text()


class FollowTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        env = patch.dict(os.environ, {"HOME": str(root), "XDG_CONFIG_HOME": str(root / "config"),
                                      "XDG_STATE_HOME": str(root / "state"), "RBOX_CONFIG": ""})
        env.start()
        self.addCleanup(env.stop)
        config.config_path().parent.mkdir(parents=True)
        follow._SCANNED.clear()
        self.addCleanup(follow._SCANNED.clear)
        raw = json.loads(FIXTURE.read_bytes())
        self.peers = [resolver.parse_peer(p) for p in raw["Peer"].values()]
        self.peer = self.peers[0]

    def load(self, extra: str = "") -> config.Box:
        config.config_path().write_text(f'[[box]]\nname="box-a"\n{extra}')
        return config.load()[0]

    def test_host_key_defaults_to_pinned_and_follows_only_on_the_tailnet(self) -> None:
        self.assertEqual(self.load().host_key, "pinned")
        self.assertEqual(self.load('host_key="follow"\n').host_key, "follow")
        for extra, message in (('host_key="trust"\n', "pinned or follow"),
                               ("host_key=true\n", "pinned or follow"),
                               ('host_key="follow"\nvia="instabox"\nmachine="m1"\ntrust="low"\nrepos=["repo-a"]\n',
                                "via = tailscale")):
            with self.subTest(extra=extra), self.assertRaisesRegex(ValueError, message):
                self.load(extra)

    def test_a_matching_live_key_keeps_the_strict_tailnet_path(self) -> None:
        box = self.load('host_key="follow"\n')
        with patch.object(runner, "run", side_effect=[
                scanned(self.peer.ip, *self.peer.host_keys), runner.Result(0)]) as run:
            argv = Remote(box).transport(self.peer, time.monotonic() + 60)
        scan = run.call_args_list[0].args[0]
        self.assertEqual((scan[0], scan[-1]), ("ssh-keyscan", self.peer.ip), "scans the tailnet IP")
        self.assertEqual(argv[:2], ["tailscale", "ssh"])

    def test_a_changed_live_key_is_followed_with_strict_checking_and_one_notice(self) -> None:
        box = self.load('host_key="follow"\n')
        errors = io.StringIO()
        with patch.object(runner, "run", return_value=scanned(self.peer.ip, LIVE)) as run, \
                contextlib.redirect_stderr(errors):
            argv = Remote(box, quiet=True).transport(self.peer, time.monotonic() + 60)
            again = Remote(box, quiet=True).transport(self.peer, time.monotonic() + 60)
        self.assertEqual(run.call_count, 1, "one scan per process")
        self.assertEqual(again, argv)
        self.assertEqual(argv[0], "ssh")
        for option in ("StrictHostKeyChecking=yes", "UpdateHostKeys=no", f"HostKeyAlias={self.peer.dns}"):
            self.assertIn(option, argv)
        self.assertEqual(argv[-1], f"builder@{self.peer.ip}")
        self.assertEqual(known_hosts(argv), f"{self.peer.dns} {LIVE}\n")
        notice = errors.getvalue()
        self.assertEqual(notice.count("SSH host key changed"), 1, "shown even when quiet")
        self.assertIn(follow.fingerprint(LIVE), notice)
        self.assertIn("ssh-ed25519 (unparsable)", notice, "the advertised key is named too")

    def test_a_pinned_box_never_scans(self) -> None:
        box = self.load()
        with patch.object(runner, "run", return_value=runner.Result(0)) as run:
            argv = Remote(box).transport(self.peer, time.monotonic() + 60)
        self.assertEqual([call.args[0][0] for call in run.call_args_list], ["tailscale"])
        self.assertEqual(argv[:2], ["tailscale", "ssh"])

    def test_an_empty_or_failed_scan_keeps_the_strict_tailnet_path(self) -> None:
        box = self.load('host_key="follow"\n')
        for scan in (runner.Result(0), runner.CommandTimeout("ssh-keyscan", 5, runner.Result(1)),
                     OSError("ssh-keyscan missing")):
            follow._SCANNED.clear()
            with self.subTest(scan=repr(scan)), patch.object(runner, "run",
                                                              side_effect=[scan, runner.Result(0)]):
                argv = Remote(box).transport(self.peer, time.monotonic() + 60)
            self.assertEqual(argv[:2], ["tailscale", "ssh"])

    def test_a_cached_peer_stays_pinned_to_the_advertisement(self) -> None:
        box = self.load('host_key="follow"\n')
        with patch.object(runner, "run") as run:
            argv = Remote(box).transport(replace(self.peer, cache_age=5.0), time.monotonic() + 60)
        run.assert_not_called()
        self.assertEqual(known_hosts(argv), f"{self.peer.dns} {self.peer.host_keys[0]}\n")

    def test_follow_runs_only_after_the_identity_check(self) -> None:
        remote = Remote(self.load('host_key="follow"\n'))
        remote.expected_identity = ("another-node", "another-key")
        with patch("rbox.remote.status", return_value=self.peers), patch.object(runner, "run") as run:
            with self.assertRaisesRegex(RuntimeError, "identity changed"):
                remote.prepare(time.monotonic() + 60)
        self.assertNotIn("ssh-keyscan", [call.args[0][0] for call in run.call_args_list])

    def test_execute_reaches_a_rekeyed_box_through_the_followed_key(self) -> None:
        box = self.load('host_key="follow"\n')
        with patch("rbox.remote.status", return_value=self.peers), patch.object(
                runner, "run", side_effect=[scanned(self.peer.ip, LIVE), runner.Result(0)]) as run, \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(Remote(box).execute("true").code, 0)
        final = run.call_args.args[0]
        self.assertEqual((final[0], final[-1]), ("ssh", "true"))
        self.assertIn("StrictHostKeyChecking=yes", final)


    def test_a_three_key_advertisement_matches_an_unsorted_scan_with_a_banner(self) -> None:
        box = self.load('host_key="follow"\n')
        peer = replace(self.peer, host_keys=(RSA, LIVE, ECDSA))
        banner = runner.Result(0, stdout=(f"# {peer.ip}:22 SSH-2.0-OpenSSH_9.6\n{peer.ip} {ECDSA}\n"
                                          f"{peer.ip} {RSA}\n{peer.ip} {LIVE}\n").encode())
        errors = io.StringIO()
        with patch.object(runner, "run", side_effect=[banner, runner.Result(0)]), \
                contextlib.redirect_stderr(errors):
            argv = Remote(box).transport(peer, time.monotonic() + 60)
        self.assertEqual((argv[:2], errors.getvalue()), (["tailscale", "ssh"], ""))

    def test_a_partial_scan_of_advertised_keys_is_no_change(self) -> None:
        box = self.load('host_key="follow"\n')
        peer = replace(self.peer, host_keys=(RSA, LIVE))
        errors = io.StringIO()
        with patch.object(runner, "run", side_effect=[scanned(peer.ip, LIVE), runner.Result(0)]), \
                contextlib.redirect_stderr(errors):
            argv = Remote(box).transport(peer, time.monotonic() + 60)
        self.assertEqual((argv[:2], errors.getvalue()), (["tailscale", "ssh"], ""))

    def test_no_scan_without_tailscale_ssh_or_outside_the_tailnet(self) -> None:
        box = self.load('host_key="follow"\n')
        with patch.object(runner, "run", return_value=runner.Result(0)) as run:
            with self.assertRaisesRegex(RuntimeError, "tailscale set --ssh"):
                Remote(box).transport(replace(self.peer, tailscale_ssh=False), time.monotonic() + 60)
            argv = Remote(box).transport(replace(self.peer, ip="192.0.2.7"), time.monotonic() + 60)
        self.assertNotIn("ssh-keyscan", [call.args[0][0] for call in run.call_args_list])
        self.assertEqual(argv[:2], ["tailscale", "ssh"])

    def test_a_quiet_prepare_after_a_detected_reset_also_follows(self) -> None:
        box = self.load('host_key="follow"\n')
        State(box.name).contact(replace(self.peer, identity=("old-node", "old-key")))
        with patch("rbox.remote.status", return_value=self.peers), patch.object(
                runner, "run", return_value=scanned(self.peer.ip, LIVE)), \
                contextlib.redirect_stderr(io.StringIO()):
            argv = Remote(box, quiet=True).prepare(time.monotonic() + 60)
        self.assertEqual(known_hosts(argv), f"{self.peer.dns} {LIVE}\n", "documented, not gated on identity")

    def test_a_mixed_rotation_follows_the_scanned_keys_only(self) -> None:
        box = self.load('host_key="follow"\n')
        peer = replace(self.peer, host_keys=(RSA, ECDSA))
        with patch.object(runner, "run", return_value=scanned(peer.ip, RSA, LIVE)), \
                contextlib.redirect_stderr(io.StringIO()):
            argv = Remote(box).transport(peer, time.monotonic() + 60)
        self.assertEqual(known_hosts(argv), f"{peer.dns} {LIVE}\n{peer.dns} {RSA}\n")

if __name__ == "__main__":
    unittest.main()
