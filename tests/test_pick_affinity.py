# Repository affinity and priority ordering through the public rank entry point.
# Uses unittest, fixture peers and fake probes; never contacts a box.
import contextlib
import io
import unittest
from dataclasses import replace

from rbox import config, pick
import test_core

FREE_KIB = 10 * 1024 * 1024


class PickAffinityTests(unittest.TestCase):
    setUp = test_core.CoreTests.setUp

    def assert_ranked(self, priority_a: int, priority_b: int,
                      sample_a: pick.Sample, sample_b: pick.Sample,
                      expected: str, *, preferred: bool = False,
                      repo: str | None = "demo") -> None:
        settings = config.Scheduling(preferred={"demo": "box-a"} if preferred else {})
        boxes = [replace(self.box, priority=priority_a, scheduling=settings),
                 replace(config.parse_box({"name": "box-b", "priority": priority_b}),
                         scheduling=settings)]
        samples = {"box-a": sample_a, "box-b": sample_b}
        with contextlib.redirect_stderr(io.StringIO()):
            ranked = pick.rank(boxes, self.peers, lambda box, peer: samples[box.name], repo=repo)
        self.assertEqual([box.name for box in ranked],
                         [expected, "box-b" if expected == "box-a" else "box-a"])

    def test_warm_idle_p20_loses_to_cold_idle_p0(self) -> None:
        self.assert_ranked(20, 0, pick.Sample(False, True, 0, FREE_KIB, True),
                           pick.Sample(False, True, 0, FREE_KIB), "box-b")

    def test_warm_busy_p20_within_budget_loses_to_cold_idle_p0(self) -> None:
        self.assert_ranked(20, 0, pick.Sample(True, True, 0, FREE_KIB, True, 1200),
                           pick.Sample(False, True, 0, FREE_KIB), "box-b")

    def test_warm_busy_p0_within_budget_beats_cold_idle_p0(self) -> None:
        self.assert_ranked(0, 0, pick.Sample(True, True, 0, FREE_KIB, True, 1200),
                           pick.Sample(False, True, 0, FREE_KIB), "box-a")

    def test_warm_busy_p0_within_budget_beats_cold_idle_p20(self) -> None:
        self.assert_ranked(0, 20, pick.Sample(True, True, 0, FREE_KIB, True, 1200),
                           pick.Sample(False, True, 0, FREE_KIB), "box-a")

    def test_warm_idle_p20_beats_cold_idle_p20_without_p0_candidate(self) -> None:
        self.assert_ranked(20, 20, pick.Sample(False, True, 0, FREE_KIB),
                           pick.Sample(False, True, 0, FREE_KIB, True), "box-b")

    def test_preferred_p20_beats_cold_idle_p0(self) -> None:
        self.assert_ranked(20, 0, pick.Sample(False, True, 0, FREE_KIB),
                           pick.Sample(False, True, 0, FREE_KIB), "box-a", preferred=True)

    def test_warm_busy_p20_beats_cold_busy_p0_without_idle_candidate(self) -> None:
        self.assert_ranked(20, 0, pick.Sample(True, True, 0, FREE_KIB, True, 1200),
                           pick.Sample(True, True, 0, FREE_KIB), "box-a")

    def test_no_repo_disables_warm_and_preferred_affinity(self) -> None:
        self.assert_ranked(20, 0, pick.Sample(False, True, 0, FREE_KIB, True),
                           pick.Sample(False, True, 0, FREE_KIB), "box-b", preferred=True, repo=None)
