# Reset classification and automatic bootstrap through fake Tailscale and SSH.
# Covers status, selection, diagnostics and transport without contacting boxes.
import contextlib
import io
import json
import threading
import unittest
from dataclasses import replace
from unittest.mock import patch

from rbox import cli, config, ensure, fleet, jobs, pick, runner
from rbox.remote import Remote
from rbox.state import State
from rbox.resolver import Peer
import test_core


class ResetTests(unittest.TestCase):
    setUp = test_core.CoreTests.setUp

    def reset_peers(self) -> list[Peer]:
        old = replace(self.peers[0], online=False, dns="box-a.example.ts.net")
        new = replace(old, online=True, hostname="box-a-1", dns="box-a-1.example.ts.net",
                      identity=("replacement", "nodekey:replacement"))
        return [old, new]

    def reset_read(self, command: str, **kwargs: object) -> runner.Result:
        return runner.Result(3) if "stamp-writer.json" in command else runner.Result(0)

    def activity_read(self, command: str, **kwargs: object) -> runner.Result:
        if "/proc/loadavg" in command:
            queue = json.dumps({"holder": "-", "waiting": 0, "warm_repos": ["demo"], "jobs_running": 0})
            return runner.Result(0, f"2097152\n0\n0.5\n4\n{ensure.stamp(self.box)}\n{queue}\n{{}}\n0\n".encode())
        return self.reset_read(command)

    def test_offline_plain_online_suffix_is_reset_without_saved_identity(self) -> None:
        peers = self.reset_peers()
        with patch.object(cli, "status", return_value=peers), \
                patch.object(Remote, "execute", side_effect=self.activity_read) as execute:
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(cli.main(["status", "--json"]), 0)
        sample = fleet.decode(json.loads(output.getvalue())["boxes"][0])
        self.assertEqual((sample.probe, sample.probe_step), ("RESET: auto-ensure on next use", "ok"))
        self.assertTrue(sample.online)
        self.assertFalse(sample.ensured)
        self.assertEqual((sample.free_gib, sample.load, sample.warm_repos), (2.0, 0.5, ("demo",)))
        self.assertTrue(any("/proc/loadavg" in call.args[0] for call in execute.call_args_list))
        self.assertFalse(State(self.box.name).path.exists())

    def test_reset_activity_probe_never_records_identity_or_clears_the_reset(self) -> None:
        peer = self.reset_peers()[1]
        state = State(self.box.name)
        state.data["reset_pending"] = True
        state.save()
        def run(argv: list[str], **kwargs: object) -> runner.Result:
            if argv[:3] == ["tailscale", "ssh", "--help"]:
                return runner.Result(0)
            return self.activity_read(argv[-1])
        with patch("rbox.remote.status", return_value=[peer]), patch.object(runner, "run", side_effect=run):
            sample = fleet.collect([self.box], [peer])[0]
        self.assertEqual((sample.probe_step, sample.free_gib), ("ok", 2.0))
        self.assertTrue(sample.probe.startswith("RESET"))
        disk = json.loads(State(self.box.name).path.read_text())
        self.assertEqual(disk, {"reset_pending": True})

    def test_reset_box_keeps_its_label_after_activity_timeouts_and_reads_stamps_in_parallel(self) -> None:
        peer = self.reset_peers()[1]
        boxes = [replace(self.box, name=name) for name in ("box-a", "box-b", "box-c")]
        peers = [replace(peer, hostname=box.name, dns=f"{box.name}.example.ts.net",
                         identity=(box.name, f"nodekey:{box.name}")) for box in boxes]
        for box in boxes:
            state = State(box.name)
            state.data["reset_pending"] = True
            state.save()
        barrier = threading.Barrier(len(boxes), timeout=5)
        def stamp_read(box: config.Box, peer: Peer) -> str:
            barrier.wait()  # every box's fallback runs at once, not one after another
            return "RESET: auto-ensure on next use"
        timeout = runner.CommandTimeout("ssh", 10.0, runner.Result(124))
        with patch.object(fleet, "probe", side_effect=timeout), patch.object(
                fleet, "reset_readiness", side_effect=stamp_read):
            samples = fleet.collect(boxes, peers)
        self.assertEqual({(s.probe, s.probe_step) for s in samples},
                         {("RESET: auto-ensure on next use", "timeout")})

    def test_policy_denied_suffix_is_reset_in_status_and_pick(self) -> None:
        peer = self.reset_peers()[1]
        denied = RuntimeError("tailscale: tailnet policy does not permit you to SSH as user")
        with patch.object(fleet, "probe", side_effect=denied), patch.object(
                Remote, "execute", side_effect=self.reset_read):
            self.assertEqual(fleet.collect([self.box], [peer])[0].probe,
                             "RESET: auto-ensure on next use")
        with patch.object(pick, "probe", side_effect=denied), patch.object(
                Remote, "execute", side_effect=self.reset_read), contextlib.redirect_stderr(
                io.StringIO()) as output:
            self.assertEqual(pick.rank([self.box], [peer]), [self.box])
        self.assertIn("RESET: auto-ensure on next use", output.getvalue())

    def test_plain_status_doctor_and_pick_share_reset_hint(self) -> None:
        peers = self.reset_peers()
        for action in ("status", "doctor", "pick"):
            with self.subTest(action=action), patch.object(cli, "status", return_value=peers), patch.object(
                    pick, "status", return_value=peers), patch.object(
                    cli.shutil, "which", return_value="/fake"):
                with patch.object(Remote, "execute", side_effect=self.reset_read), \
                        contextlib.redirect_stdout(io.StringIO()) as output, contextlib.redirect_stderr(
                        io.StringIO()) as error:
                    self.assertEqual(cli.main([action]), 0)
            self.assertIn("RESET", output.getvalue() + error.getvalue())
            self.assertIn("auto-ensure on next use", output.getvalue() + error.getvalue())

    def test_run_reset_bootstraps_under_lock_prunes_and_then_launches(self) -> None:
        peers = self.reset_peers()
        remote = Remote(self.box)
        job = "a" * 32
        def run(argv: list[str], **kwargs: object) -> runner.Result:
            if argv[:3] == ["tailscale", "ssh", "--help"]:
                return runner.Result(0)
            if argv[-1] == "bash -s 2>&1":
                self.assertIn(b"flock -w 3600 9", kwargs["data"])
                self.assertIn(b"[ 1 = 0 ]", kwargs["data"])
                return runner.Result(0, b"ensure complete\n")
            if "getent passwd" in argv[-1]:
                return self.reset_read(argv[-1])
            if argv[-1].startswith('cat "$HOME/.rbox/stamp"'):
                return runner.Result(0, ensure.stamp(self.box).encode())
            return runner.Result(0, job.encode())
        with patch("rbox.remote.status", return_value=peers), patch.object(runner, "run", side_effect=run):
            with patch.object(ensure, "prune_after_ensure") as prune, patch.object(
                    jobs.uuid, "uuid4") as identifier, contextlib.redirect_stdout(io.StringIO()):
                identifier.return_value.hex = job
                with contextlib.redirect_stderr(io.StringIO()) as output:
                    self.assertEqual(jobs.start(remote, ["true"]), job)
        prune.assert_called_once_with(remote)
        self.assertEqual(output.getvalue().count("reset detected; ensuring (≈5 min)"), 1)
        self.assertFalse(remote.state.data["reset_pending"])

    def test_policy_denied_first_contact_ensures_as_admin_then_retries(self) -> None:
        peer = self.reset_peers()[1]
        responses = [runner.Result(0), runner.Result(255, stderr=b"tailnet policy does not permit"),
                     runner.Result(0), runner.Result(3),
                     runner.Result(0, b"ensure complete\n"), runner.Result(0, b"done")]
        with patch("rbox.remote.status", return_value=[peer]), patch.object(
                runner, "run", side_effect=responses) as run, contextlib.redirect_stdout(io.StringIO()):
            with contextlib.redirect_stderr(io.StringIO()) as output:
                self.assertEqual(Remote(self.box).execute("true").stdout, b"done")
        self.assertIn("root@", run.call_args_list[2].args[0][-2])
        self.assertEqual(output.getvalue().count("reset detected"), 1)

    def test_ensured_replacement_stays_noop_when_cleanup_is_unavailable(self) -> None:
        peers = self.reset_peers()
        state = State(self.box.name)
        state.contact(peers[1])
        state.ensured(ensure.stamp(self.box))
        self.assertFalse(state.is_reset(peers[1], peers))
        with patch("rbox.remote.status", return_value=peers), patch.object(
                runner, "run", return_value=runner.Result(0, ensure.stamp(self.box).encode())) as run:
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(ensure.ensure(Remote(self.box)), 0)
        self.assertIn("already ensured (no-op)", output.getvalue())
        self.assertEqual(run.call_count, 2)

    def test_explicit_ensure_detects_reset_without_prior_identity(self) -> None:
        with patch("rbox.remote.status", return_value=self.reset_peers()), patch.object(
                runner, "run", side_effect=[runner.Result(0), runner.Result(0),
                                           runner.Result(0, b"ensure complete\n")]) as run:
            with patch.object(ensure, "prune_after_ensure") as prune, contextlib.redirect_stdout(
                    io.StringIO()):
                with contextlib.redirect_stderr(io.StringIO()) as output:
                    self.assertEqual(ensure.ensure(Remote(self.box)), 0)
        self.assertIn(b"[ 1 = 0 ]", run.call_args.kwargs["data"])
        prune.assert_called_once()
        self.assertEqual(output.getvalue().count("reset detected"), 1)

    def test_transfer_auto_heals_before_pipeline_and_keeps_identity_guard(self) -> None:
        remote = Remote(self.box)
        peers = self.reset_peers()
        with patch("rbox.remote.status", return_value=peers), patch.object(
                runner, "run", side_effect=[runner.Result(0), runner.Result(0),
                                           runner.Result(3),
                                           runner.Result(0, b"ensure complete\n")]):
            with patch.object(runner, "pipeline", return_value=runner.Result(0)) as pipeline:
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(remote.transfer("receive", producers=[["producer"]]).code, 0)
        self.assertEqual(pipeline.call_args.args[0][-1][-1], "receive")
        changed = replace(peers[1], identity=("third", "nodekey:third"))
        with patch("rbox.remote.status", return_value=[changed]), patch.object(
                runner, "pipeline") as pipeline:
            with self.assertRaisesRegex(RuntimeError,
                                        "Box identity changed during operation; retry after ensure"):
                remote.transfer("receive")
        pipeline.assert_not_called()

    def test_healthy_box_ranks_before_reset_even_when_busy(self) -> None:
        peers = self.reset_peers() + [self.peers[1]]
        from rbox.config import parse_box
        box_b = parse_box({"name": "box-b"})
        with patch.object(pick, "probe", return_value=pick.Sample(True, True, 1, 10 * 1024 ** 2)), \
                patch.object(Remote, "execute", side_effect=self.reset_read), \
                patch.object(pick.heal, "start") as start:
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(pick.rank([self.box, box_b], peers), [box_b, self.box])
        start.assert_called_once_with([self.box.name])

    def test_doctor_names_policy_denied_replacement_as_reset(self) -> None:
        peer = self.reset_peers()[1]
        with patch.object(cli, "status", return_value=[peer]), patch.object(
                fleet, "probe", side_effect=RuntimeError("tailnet policy does not permit")), patch.object(
                Remote, "execute", side_effect=self.reset_read):
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(cli.doctor_peers(), "1 peers")
        self.assertIn("RESET: auto-ensure on next use", output.getvalue())
