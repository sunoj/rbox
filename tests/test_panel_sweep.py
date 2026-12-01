# End-to-end producer ticks discover orphan cards through fake paginated CLI lists.
# Exercises fleet and standalone node filtering, failures, resets and startup cadence.
import contextlib
import io
import subprocess
import unittest
from collections.abc import Callable
from unittest.mock import patch

from rbox import runner
from rbox.panel import publisher, view
from panel_fakes import Panels, card
import test_hiboss_node

node = test_hiboss_node.node


class SweepTests(unittest.TestCase):
    setUp = test_hiboss_node.NodeTests.setUp

    def service(self, key: str, current: str) -> Panels:
        service = Panels(view.publication(view.observation([], "box-a", []), [], 60, None))
        service.pages = [[card("old-a", key), card(current, key), card("other", "other-key"),
                          card("ended", key, "completed")],
                         [card("old-b", key), card("failed", key, "failed")]]
        return service

    def assert_sweep(self, service: Panels, current: str) -> None:
        completes = service.actions("complete")
        self.assertEqual([argv[3] for argv in completes], ["old-a", "old-b"])
        for argv in completes:
            self.assertEqual(argv[4:6], ["--title", "Superseded"])
            self.assertIn(current, argv[-1])
        self.assertEqual(service.actions("list"), [["hiboss", "panel", "list", "--json"],
                                                   ["hiboss", "panel", "list", "--json", "--cursor", "1"]])

    def test_fleet_sweep_paginates_filters_and_continues_after_completion_failure(self) -> None:
        service = self.service("rbox-fleet", "panel-current")
        service.fail_complete = {"old-a"}
        path = self.home / "panel.json"
        task = view.observation([], "box-a", [])
        publisher.save(path, {"panelId": "panel-current", "renewedAt": 100,
                              "definition": publisher.definition(service.document)})
        output = io.StringIO()
        with patch.object(runner, "run", side_effect=service.run), contextlib.redirect_stderr(output):
            producer = publisher.Publisher(path)
            producer.observe(task, [], "box-a", now=100)
            producer.observe(task, [], "box-a", now=101)
        self.assert_sweep(service, "panel-current")
        self.assertEqual(len(service.actions("update")), 2)
        self.assertIn("completion failed", output.getvalue())
        self.assertNotIn("synthetic-private-value", output.getvalue())

    def test_fleet_sweeps_after_every_publish_and_restart(self) -> None:
        service = self.service("rbox-fleet", "panel-new")
        task = view.observation([], "box-a", [])
        path = self.home / "panel.json"
        with patch.object(runner, "run", side_effect=service.run):
            producer = publisher.Publisher(path)
            producer.observe(task, [], "box-a", now=100)
            self.assert_sweep(service, "panel-new")
            producer.interval = 120  # Immutable lifecycle change publishes again.
            producer.observe(task, [], "box-a", now=101)
            publisher.Publisher(path, interval=120).observe(task, [], "box-a", now=102)
        self.assertEqual(len(service.actions("publish")), 2)
        self.assertEqual(len(service.actions("list")), 6)

    def adapter(self, service: Panels) -> Callable[[list[str], str | None], subprocess.CompletedProcess[str]]:
        def run(args: list[str], data: str | None) -> subprocess.CompletedProcess[str]:
            result = service.run(["hiboss", *args], data=data)
            return subprocess.CompletedProcess(args, result.code, result.stdout.decode(), result.stderr.decode())
        return run

    def test_node_reset_without_cache_sweeps_paginated_predecessors_and_survives_failure(self) -> None:
        service = self.service("box-box-a", "panel-new")
        service.fail_complete = {"old-a"}
        producer = node.Node(self.home, self.adapter(service), self.proc)
        self.assertFalse(producer.path.exists())
        output = io.StringIO()
        with patch.dict(node.os.environ, {"RBOX_BOX_NAME": "box-a"}), contextlib.redirect_stderr(output):
            producer.tick(100)
            producer.tick(101)
        self.assert_sweep(service, "panel-new")
        self.assertEqual(len(service.actions("publish")), 1)
        self.assertEqual(len(service.actions("update")), 2)
        self.assertIn("completion failed", output.getvalue())
        self.assertNotIn("synthetic-private-value", output.getvalue())

    def test_node_cached_startup_and_each_new_publish_sweep(self) -> None:
        service = self.service("box-box-a", "panel-new")
        producer = node.Node(self.home, self.adapter(service), self.proc)
        with patch.dict(node.os.environ, {"RBOX_BOX_NAME": "box-a"}):
            producer.tick(100)
            restarted = node.Node(self.home, self.adapter(service), self.proc)
            restarted.tick(101)
            (self.proc / "sys/kernel/random/boot_id").write_text("boot-b")
            restarted.tick(102)
            restarted.tick(103)
        self.assertEqual(len(service.actions("publish")), 2)
        self.assertEqual(len(service.actions("list")), 6)
        self.assertEqual(len(service.actions("update")), 4)

    def test_list_failure_never_stops_either_producer_update(self) -> None:
        service = self.service("rbox-fleet", "panel-new")

        def run(argv: list[str], **kwargs: object) -> runner.Result:
            if argv[2] == "list":
                return runner.Result(1, stderr=b"synthetic-private-value")
            return service.run(argv, **kwargs)

        output = io.StringIO()
        with patch.object(runner, "run", side_effect=run), contextlib.redirect_stderr(output):
            publisher.Publisher(self.home / "panel.json").observe(
                view.observation([], "box-a", []), [], "box-a", now=100)
            self.fake.fail = "list"
            self.producer.tick(100)
        self.assertEqual(len(service.actions("update")), 1)
        self.assertEqual(self.fake.calls[-1][0][1], "update")
        self.assertEqual(output.getvalue().count("sweep failed"), 2)
        self.assertNotIn("synthetic-private-value", output.getvalue())
