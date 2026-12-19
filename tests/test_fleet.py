# Fleet JSON, shared list probes and remote record enumeration regressions.
# Uses temporary state and a stubbed runner; never contacts a real box.
import contextlib
import io
import json
import threading
import unittest
from dataclasses import asdict, replace
from unittest.mock import patch

from rbox import cli, config, ensure, fleet, pick, runner
from rbox.scheduling import records
import test_core


class FleetTests(unittest.TestCase):
    setUp = test_core.CoreTests.setUp

    def response(self, busy: bool = True) -> bytes:
        metadata = {"holder": "a" * 32 if busy else "-", "repo": "demo", "age": 42,
                    "waiting": 2 if busy else 0, "warm_repos": ["demo", "other"], "jobs_running": 1}
        return (f"36700160\n{int(busy)}\n1.5\n4\n{ensure.stamp(self.box)}\n"
                + json.dumps(metadata) + '\n{"demo": 20.5, "other": 1.25}\n0\n').encode()

    def test_status_shape_and_list_use_identical_single_remote_command(self) -> None:
        commands: list[str] = []

        def run(argv: list[str], **kwargs: object) -> runner.Result:
            if argv[-1] == "--help":
                return runner.Result(0)
            commands.append(argv[-1])
            return runner.Result(0, self.response())

        with patch.object(cli, "status", return_value=self.peers), patch(
                "rbox.remote.status", return_value=self.peers), patch.object(runner, "run", side_effect=run):
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(cli.main(["status", "--json"]), 0)
            value = json.loads(output.getvalue())
            sample = value["boxes"][0]
            self.assertEqual(sample.pop("probe_step"), "ok")
            self.assertGreater(sample.pop("probe_at"), 0)
            self.assertGreaterEqual(sample.pop("probe_age_s"), 0)
            self.assertEqual(value, {"boxes": [{"name": "box-a", "online": True, "ensured": True,
                "free_gib": 35.0, "load": 1.5, "cpus": 4, "holder": {
                    "job": "a" * 32, "repo": "demo", "age_s": 42, "idle_s": None,
                    "received_bytes": None, "last_progress_at": None}, "waiting": 2,
                "warm_repos": ["demo", "other"], "jobs_running": 1, "busy": True, "probe": "ok",
                "target_gib": {"demo": 20.5, "other": 1.25}, "rollback_prone": False,
                "path": "", "delivery_rate_bytes_s": None}]})
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(cli.main(["list"]), 0)
            self.assertIn("35.0GiB " + "a" * 32 + " demo 42s unknown 2", output.getvalue())
        self.assertEqual(len(commands), 2)
        self.assertEqual(commands[0], commands[1])

    def test_parallel_probes_isolate_unreachable_offline_and_unresolved_boxes(self) -> None:
        barrier = threading.Barrier(2, timeout=2)
        boxes = [self.box, config.parse_box({"name": "box-b"}), config.parse_box({"name": "box-c"})]

        def probe(box: config.Box, peer: object, timeout: float, reset: bool) -> fleet.BoxStatus:
            barrier.wait()
            if box.name == "box-a":
                raise RuntimeError("unreachable")
            return fleet.BoxStatus(box.name, online=True, free_gib=12, probe="ok")

        with patch.object(fleet, "probe", side_effect=probe) as calls:
            samples = fleet.collect(boxes, self.peers)
        self.assertEqual(calls.call_count, 2)
        self.assertEqual([box.online for box in samples], [True, True, False])
        self.assertEqual([box.probe for box in samples], ["tcp: unreachable", "ok", "dns"])
        self.assertIsNone(samples[0].free_gib)
        with patch.object(fleet, "probe", side_effect=lambda box, peer, timeout, reset:
                          fleet.BoxStatus(box.name, online=peer.online, probe="ok")) as calls:
            samples = fleet.collect(boxes, [replace(self.peers[0], online=False)])
        self.assertEqual(calls.call_count, 1)
        self.assertEqual([(box.online, box.probe) for box in samples],
                         [(False, "ok"), (False, "dns"), (False, "dns")])

    def test_launch_marker_flags_status_and_list_without_an_extra_probe(self) -> None:
        response = self.response()[:-2] + b"1\n"
        with patch.object(cli, "status", return_value=self.peers), patch(
                "rbox.remote.status", return_value=self.peers), patch.object(
                fleet.Remote, "execute", return_value=runner.Result(0, response)) as execute:
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(cli.main(["status", "--json"]), 0)
            sample = json.loads(output.getvalue())["boxes"][0]
            self.assertTrue(sample["rollback_prone"])
            self.assertTrue(fleet.decode(sample).rollback_prone)
            execute.assert_called_once()
            self.assertIn("/run/agent-store-fuse/launch-id", execute.call_args.args[0])
            execute.reset_mock()
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(cli.main(["list"]), 0)
            self.assertIn("ROLLBACK-PRONE", output.getvalue())
            execute.assert_called_once()

    def test_timed_out_probe_is_retried_once_with_a_longer_budget(self) -> None:
        ok = fleet.BoxStatus("box-a", online=True, free_gib=12, probe="ok")
        timeout = runner.CommandTimeout("ssh", 10, runner.Result(-9))
        with patch.object(fleet, "probe", side_effect=[timeout, ok]) as calls:
            self.assertEqual(fleet.collect([self.box], self.peers), [ok])
        self.assertEqual([call.args[2] for call in calls.call_args_list],
                         [fleet.PROBE_TIMEOUT, fleet.RETRY_TIMEOUT])
        with patch.object(fleet, "probe", side_effect=[RuntimeError("refused")]) as calls:
            self.assertEqual(fleet.collect([self.box], self.peers)[0].probe, "tcp: refused")
        self.assertEqual(calls.call_count, 1)

    def test_list_marks_box_below_its_free_space_floor_as_low(self) -> None:
        boxes = [self.box, replace(config.parse_box({"name": "box-b"}),
                                   scheduling=config.Scheduling(min_free_gib=5))]
        peers = [self.peers[0], replace(self.peers[0], hostname="box-b", dns="box-b.example.ts.net")]
        samples = [fleet.BoxStatus("box-a", online=True, free_gib=8, probe="ok"),
                   fleet.BoxStatus("box-b", online=True, free_gib=8, probe="ok")]
        with patch.object(cli, "load", return_value=boxes), patch.object(cli, "status", return_value=peers), \
                patch.object(fleet, "collect", return_value=samples), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(["list"]), 0)
        rows = output.getvalue().splitlines()
        self.assertIn(" LOW 8.0GiB", rows[1])
        self.assertIn(" - 8.0GiB", rows[2])
        self.assertTrue(fleet.low(self.box, replace(samples[0], free_gib=9.99)))
        self.assertFalse(fleet.low(self.box, replace(samples[0], free_gib=10)))
        self.assertFalse(fleet.low(self.box, fleet.BoxStatus("box-a")))

    def test_unmeasurable_target_does_not_fail_fleet_probe(self) -> None:
        response = self.response().replace(b'"demo": 20.5', b'"demo": null')
        with patch.object(fleet.Remote, "execute", return_value=runner.Result(0, response)):
            sample = fleet.probe(self.box, self.peers[0])
        self.assertEqual(sample.probe, "ok")
        self.assertEqual(sample.free_gib, 35.0)
        self.assertEqual(sample.target_gib, {"demo": None, "other": 1.25})

    def test_probe_outcome_distinguishes_ok_timeout_and_failure_from_offline(self) -> None:
        silent = runner.CommandTimeout("ssh", 10, runner.Result(-9))
        partial = runner.CommandTimeout("ssh", 20, runner.Result(-9, b"36700160\n"))
        ok = fleet.BoxStatus("box-a", online=True, free_gib=12, probe="ok")
        outcomes = [("ok", [ok]), ("timeout", [silent, partial]), ("timeout", [silent, silent]),
                    ("ssh-auth: Permission denied (publickey).",
                     [RuntimeError("Permission denied\n(publickey).")]),
                    ("unclassified: " + "x" * 57 + "...", [ValueError("x" * 80)])]
        for expected, outcome in outcomes:
            with self.subTest(expected=expected), patch.object(fleet, "probe", side_effect=outcome):
                sample = fleet.collect([self.box], self.peers)[0]
            self.assertEqual((sample.online, sample.probe), (True, expected))
            self.assertEqual(sample.free_gib, 12 if expected == "ok" else None)
        with patch.object(cli, "status", return_value=self.peers), patch.object(
                fleet, "probe", side_effect=[silent, partial]
        ), contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(["status", "--json"]), 0)
        value = json.loads(output.getvalue())["boxes"][0]
        self.assertEqual((value["online"], value["probe"]), (True, "timeout"))
        self.assertEqual(fleet.decode(value).probe, "timeout")

    def test_exhausted_inodes_make_the_box_low_and_are_named(self) -> None:
        from rbox.fleet_columns import free_column
        response = self.response().replace(b"36700160\n", b"0 0\n", 1)
        with patch.object(fleet.Remote, "execute", return_value=runner.Result(0, response)):
            sample = fleet.probe(self.box, self.peers[0])
        self.assertEqual((sample.free_gib, sample.free_inodes), (0.0, 0))
        self.assertTrue(fleet.low(self.box, sample))
        self.assertTrue(free_column(sample).startswith("0.0GiB(inodes:0) "))
        self.assertEqual(fleet.decode(json.loads(json.dumps(fleet.encode(sample)))).free_inodes, 0)
        self.assertNotIn("free_inodes", fleet.encode(replace(sample, free_inodes=None)))

    def test_free_holder_stamp_mismatch_and_invalid_measurements(self) -> None:
        with patch.object(fleet.Remote, "execute", return_value=runner.Result(0, self.response(False))):
            self.assertIsNone(fleet.probe(self.box, self.peers[0]).holder)
        response = self.response().replace(ensure.stamp(self.box).encode(), b"old")
        with patch.object(fleet.Remote, "execute", return_value=runner.Result(0, response)):
            self.assertFalse(fleet.probe(self.box, self.peers[0]).ensured)
        for key, value in (("load", float("nan")), ("cpus", 0), ("waiting", -1), ("probe", ""),
                           ("free_gib", -1), ("jobs_running", True), ("warm_repos", "demo"),
                           ("target_gib", {"demo": -1}), ("target_gib", {"demo": True}),
                           ("target_gib", [])):
            raw = asdict(fleet.BoxStatus("box-a"))
            raw["warm_repos"] = []
            raw[key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                fleet.decode(raw)

    def test_discovery_failure_still_emits_one_snapshot_without_remote_probes(self) -> None:
        with patch.object(cli, "status", side_effect=RuntimeError("unavailable")), patch.object(
                runner, "run") as run, contextlib.redirect_stdout(io.StringIO()) as output, \
                contextlib.redirect_stderr(io.StringIO()) as error:
            self.assertEqual(cli.main(["status", "--json"]), 1)
        run.assert_not_called()
        self.assertEqual(error.getvalue(), "rbox: fleet discovery failed: unavailable\n")
        self.assertEqual(len(output.getvalue().splitlines()), 1)
        sample = json.loads(output.getvalue())["boxes"][0]
        self.assertEqual(sample["probe"], "dns")
        self.assertEqual(sample["probe_step"], "dns")
        self.assertGreater(sample["probe_at"], 0)
        self.assertGreaterEqual(sample["probe_age_s"], 0)
        self.assertIsNone(sample["free_gib"])

    def test_warm_stamps_targets_and_only_live_unfinished_jobs(self) -> None:
        root = self.root / ".rbox"
        records.write(root, root / "warm/demo", {"duration": 1})
        (root / "target/other").mkdir(parents=True)
        (root / "target/demo").mkdir()
        for index, key in enumerate(("a", "b", "c")):
            job = root / "jobs" / (key * 32)
            job.mkdir(parents=True)
            (job / "pid").write_text(str(42 + index))
        (root / "jobs" / ("b" * 32) / "exit").write_text("0")
        with patch.object(records, "identity", side_effect=lambda pid: "live" if pid in (42, 43) else ""):
            report = records.snapshot(root, "", False)
        self.assertEqual(report["warm_repos"], ["demo", "other"])
        self.assertEqual(report["jobs_running"], 1)
