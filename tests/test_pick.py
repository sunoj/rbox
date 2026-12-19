# Box selection ordering, failure isolation and build-user probe regressions.
# Uses unittest, fixture peers and fake probes/runner; never contacts a box.
import contextlib
import io
import threading
import unittest
from dataclasses import replace
from unittest.mock import patch

from rbox import cli, config, ensure, pick, runner
from rbox.config import Box
from rbox.resolver import Peer
from rbox.state import State
import test_core

FREE_KIB = 10 * 1024 * 1024


class PickTests(unittest.TestCase):
    setUp = test_core.CoreTests.setUp

    def test_order_uses_lock_stamp_priority_normalized_load_then_config_order(self) -> None:
        cases = [
            (pick.Sample(True, True, 0, FREE_KIB), -10, pick.Sample(False, False, 9, FREE_KIB), 10, "box-b"),
            (pick.Sample(False, False, 0, FREE_KIB), -10, pick.Sample(False, True, 9, FREE_KIB), 10, "box-b"),
            (pick.Sample(False, True, 0, FREE_KIB), 2, pick.Sample(False, True, 9, FREE_KIB), -1, "box-b"),
            (pick.Sample(False, True, 2, FREE_KIB), 0, pick.Sample(False, True, 1, FREE_KIB), 0, "box-b"),
            (pick.Sample(False, True, 1, FREE_KIB), 0, pick.Sample(False, True, 1, FREE_KIB), 0, "box-a"),
            (pick.Sample(True, True, 1, FREE_KIB), 0, pick.Sample(True, False, 0, FREE_KIB), -1, "box-a"),
        ]
        for first, priority_a, second, priority_b, expected in cases:
            boxes = [replace(self.box, priority=priority_a),
                     config.parse_box({"name": "box-b", "priority": priority_b})]
            samples = {"box-a": first, "box-b": second}
            with self.subTest(expected=expected), contextlib.redirect_stderr(io.StringIO()) as error:
                ranked = pick.rank(boxes, self.peers, lambda box, peer: samples[box.name])
            self.assertEqual(ranked[0].name, expected)
            self.assertEqual(len(error.getvalue().splitlines()), 2)
            self.assertIn(f"priority {priority_a}", error.getvalue())

    def test_cached_peer_with_reset_state_is_dropped_not_ranked(self) -> None:
        state = State(self.box.name)
        state.data["identity"] = ["other-id", "other-key"]
        state.save()
        cached = [replace(peer, cache_age=60.0) for peer in self.peers]
        with contextlib.redirect_stderr(io.StringIO()) as error:
            ranked = pick.rank([self.box], cached, lambda box, peer: pick.Sample(True, False, 1, FREE_KIB))
        self.assertEqual(ranked, [])
        self.assertIn("identity/reset unverified", error.getvalue())

    def test_probes_run_concurrently_and_failures_only_drop_the_failed_box(self) -> None:
        barrier = threading.Barrier(2, timeout=2)

        def probe(box: Box, peer: Peer) -> pick.Sample:
            barrier.wait()
            if box.name == "box-a":
                raise runner.CommandTimeout("ssh", 10, runner.Result(-9, stderr=b"failed\n"))
            return pick.Sample(True, False, 1, FREE_KIB)

        boxes = [self.box, config.parse_box({"name": "box-b"})]
        with contextlib.redirect_stderr(io.StringIO()) as error:
            ranked = pick.rank(boxes, self.peers, probe)
        self.assertEqual([box.name for box in ranked], ["box-b"])
        self.assertIn("probe failed", error.getvalue())
        self.assertEqual(len(error.getvalue().splitlines()), 2)

    def test_unresolved_and_offline_boxes_are_not_probed(self) -> None:
        boxes = [self.box, config.parse_box({"name": "box-b"})]
        peers = [replace(self.peers[0], online=False)]
        with patch.object(pick, "probe") as probe, contextlib.redirect_stderr(io.StringIO()) as error:
            self.assertEqual(pick.rank(boxes, peers, probe), [])
        probe.assert_not_called()
        self.assertIn("offline", error.getvalue())
        self.assertIn("no matching", error.getvalue())

    def test_box_without_tailscale_ssh_is_not_probed(self) -> None:
        peers = [replace(self.peers[0], tailscale_ssh=False)]
        with patch.object(pick, "probe") as probe, contextlib.redirect_stderr(io.StringIO()) as error:
            self.assertEqual(pick.rank([self.box], peers, probe), [])
        probe.assert_not_called()
        self.assertIn("tailscale set --ssh", error.getvalue())

    def test_cli_filters_tools_and_repeated_exclusions_with_exact_stdout(self) -> None:
        boxes = [self.box, config.parse_box({"name": "box-b"})]
        for options in (["--tool", "rust"], ["--exclude", "box-b"],
                        ["--tool", "rust", "--exclude", "box-b", "--exclude", "box-b"]):
            with patch.object(pick, "load", return_value=boxes), patch.object(pick, "status"), patch.object(pick, "rank", return_value=[self.box]) as rank, contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(cli.main(["pick", *options]), 0)
            self.assertEqual(rank.call_args.args[0], [self.box])
            self.assertEqual(output.getvalue(), "box-a\n")
        with patch.object(pick, "status") as status, contextlib.redirect_stdout(io.StringIO()) as output, contextlib.redirect_stderr(io.StringIO()) as error:
            self.assertEqual(cli.main(["pick", "--exclude", "box-a"]), 1)
        status.assert_not_called()
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(error.getvalue(), "rbox: no eligible boxes\n")

    def test_all_offline_produces_diagnostics_and_no_stdout(self) -> None:
        with patch.object(pick, "status", return_value=[replace(self.peers[0], online=False)]), contextlib.redirect_stdout(io.StringIO()) as output, contextlib.redirect_stderr(io.StringIO()) as error:
            self.assertEqual(cli.main(["pick"]), 1)
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(error.getvalue(), "rbox: box-a offline tools rust\nrbox: no eligible boxes\n")

    def test_probe_checks_stamp_reset_and_normalizes_load_through_runner(self) -> None:
        expected = ensure.stamp(self.box)
        responses = [(f"0\n1.2\n4\n{FREE_KIB}\n{expected}\n", False, True),
                     (f"1\n1.2\n4\n{FREE_KIB}\n{expected}\n", True, True),
                     (f"0\n1.2\n4\n{FREE_KIB}\nold-stamp\n", False, False),
                     (f"0\n1.2\n4\n{FREE_KIB}\n", False, False)]
        for response, busy, ensured in responses:
            with patch("rbox.remote.status", return_value=self.peers), patch.object(
                    runner, "run", side_effect=[runner.Result(0), runner.Result(0, response.encode()),
                                                runner.Result(0)]) as run:
                label = "ok" if ensured else "FOREIGN STAMP: run `rbox ensure box-a` explicitly"
                self.assertEqual(pick.probe(self.box, self.peers[0]),
                                 pick.Sample(busy, ensured, 0.3, FREE_KIB, readiness=label))
            probe = run.call_args_list[1]
            self.assertIn("builder@box-a-1.example.ts.net", probe.args[0])
            self.assertLessEqual(probe.kwargs["timeout"], 10)
            self.assertIn('flock -n "$HOME/.rbox/lock" true', probe.kwargs["data"].decode())
            self.assertIn('rbox_disk "$HOME"', probe.kwargs["data"].decode())
        state = State(self.box.name)
        state.data["identity"] = ["previous-id", "synthetic-key"]
        state.save()
        with patch("rbox.remote.status", return_value=self.peers), patch.object(
                runner, "run", side_effect=[runner.Result(0),
                    runner.Result(0, f"0\n0\n4\n{FREE_KIB}\n{expected}\n".encode()), runner.Result(0)]), \
                contextlib.redirect_stderr(io.StringIO()) as error:
            self.assertFalse(pick.probe(self.box, self.peers[0]).ensured)
        self.assertEqual(error.getvalue(), "")

    def test_invalid_probe_output_is_rejected(self) -> None:
        for response in (b"", b"2\n0\n1\n4194304\n", b"0\nnan\n4\n4194304\n",
                         b"0\n1\n0\n4194304\n", b"0\n-1\n1\n4194304\n",
                         b"0\n0\n1\n", b"0\n0\n1\ninvalid\n", b"0\n0\n1\n-1\n"):
            with patch.object(pick.Remote, "execute", return_value=runner.Result(0, response)):
                with self.assertRaises(ValueError):
                    pick.probe(self.box, self.peers[0])

    def test_low_disk_drops_even_idle_ensured_boxes_at_the_exact_threshold(self) -> None:
        box_a = replace(self.box, scheduling=config.Scheduling(min_free_gib=15))
        box_b = config.parse_box({"name": "box-b", "scheduling": {"min_free_gib": 15}})
        boxes = [box_a, box_b]
        
        # 15 GiB = 15360 * 1024 KiB = 15728640 KiB
        # 14.9 GiB = 15728640 - (1024 * 1024 // 10) = 15623782 KiB
        for available in (0, 314573, 15623782, 15728640, 15728641):
            samples = {"box-a": pick.Sample(False, True, 0, available),
                       "box-b": pick.Sample(True, False, 9, 15728640)}
            with self.subTest(available=available), contextlib.redirect_stderr(io.StringIO()) as error:
                ranked = pick.rank(boxes, self.peers, lambda box, peer: samples[box.name])
            self.assertEqual(len(error.getvalue().splitlines()), 2)
            if available < 15728640:
                self.assertEqual([box.name for box in ranked], ["box-b"])
                self.assertIn(f"rbox: box-a below min_free_gib ({available / 1024 ** 2:.1f} GiB free) "
                              "tools rust\n", error.getvalue())
            else:
                self.assertEqual(ranked, boxes)
                self.assertNotIn("below min_free_gib", error.getvalue())

    def test_more_free_disk_breaks_eligible_load_ties(self) -> None:
        boxes = [self.box, config.parse_box({"name": "box-b"})]
        for first, second in ((FREE_KIB, FREE_KIB * 10), (FREE_KIB * 10, FREE_KIB)):
            samples = {"box-a": pick.Sample(False, True, 1, first),
                       "box-b": pick.Sample(False, True, 1, second)}
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(pick.rank(boxes, self.peers, lambda box, peer: samples[box.name]),
                                 boxes if first > second else boxes[::-1])

    def test_cli_rejects_low_disk_reported_by_probe_with_no_stdout(self) -> None:
        with patch.object(pick, "status", return_value=self.peers), patch.object(pick.Remote, "execute", return_value=runner.Result(0, b"0\n0\n4\n314573\n")), contextlib.redirect_stdout(io.StringIO()) as output, contextlib.redirect_stderr(io.StringIO()) as error:
            self.assertEqual(cli.main(["pick"]), 1)
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(error.getvalue(), "rbox: box-a below min_free_gib (0.3 GiB free) tools rust\n"
                         "rbox: no eligible boxes\n")

    def test_cli_rejects_a_box_without_inodes_and_names_them(self) -> None:
        with patch.object(pick, "status", return_value=self.peers), \
                patch.object(pick.Remote, "execute", return_value=runner.Result(0, b"0\n0\n4\n0 0\n")), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as error:
            self.assertEqual(cli.main(["pick"]), 1)
        self.assertIn("rbox: box-a below min_free_gib (0.0 GiB free; 0 inodes free)", error.getvalue())

    def test_priority_is_an_integer_defaulting_to_zero_and_not_in_stamp(self) -> None:
        self.assertEqual(self.box.priority, 0)
        self.assertEqual(config.parse_box({"name": "box-a", "priority": -2}).priority, -2)
        self.assertEqual(ensure.stamp(self.box), ensure.stamp(replace(self.box, priority=5)))
        for value in (True, "1", 1.5):
            with self.assertRaisesRegex(ValueError, "priority"):
                config.parse_box({"name": "box-a", "priority": value})
