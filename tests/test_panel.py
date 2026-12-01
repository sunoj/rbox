# Fleet card state, publisher lifecycle, CLI and LaunchAgent regression tests.
# All HiBoss and snapshot invocations use a stubbed runner and temporary HOME.
import contextlib
import io
import json
import plistlib
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import patch

from rbox import config, fleet, panel, runner
from rbox.panel import publisher, view
import test_core


class PanelTests(unittest.TestCase):
    setUp = test_core.CoreTests.setUp

    def sample(self) -> fleet.BoxStatus:
        return fleet.BoxStatus("box-a", online=True, ensured=True, free_gib=12.5, load=2, cpus=4,
                               probe="ok")

    def test_status_threshold_queue_jobs_and_all_offline(self) -> None:
        sample = self.sample()
        for box, expected in ((sample, "success"), (replace(sample, free_gib=10), "success"),
                              (replace(sample, free_gib=9.9), "warning"),
                              (replace(sample, busy=True), "warning"),
                              (replace(sample, waiting=1), "warning"),
                              (replace(sample, jobs_running=1), "warning"),
                              (fleet.BoxStatus("box-a"), "error")):
            with self.subTest(box=box):
                self.assertEqual(view.observation([box], "box-a", [])["status"], expected)
        self.assertEqual(view.observation([], "box-a", [])["status"], "error")

    def test_table_metrics_and_bounded_series_with_explicit_gaps(self) -> None:
        busy = replace(self.sample(), name="box-b", holder=fleet.Holder("job", "demo", 42),
                       warm_repos=("demo", "other"), waiting=2, jobs_running=1, free_gib=8)
        boxes = [self.sample(), busy, fleet.BoxStatus("box-c")]
        task = view.observation(boxes, "box-b", [1.0] * 60)
        self.assertEqual(task["message"], "1 idle · 1 busy · 0 unreachable · 1 offline")
        self.assertEqual([task[key] for key, _ in view.METRICS], [2, 1, 2, 8])
        self.assertEqual(task["rows"][1], {"box": "box-b", "state": "busy", "free": 8, "load": "2/4",
                                           "lock": "demo · 42s", "waiting": 2})
        self.assertEqual(task["rows"][0]["lock"], "free")
        self.assertEqual(task["rows"][2], {"box": "box-c", "state": "offline", "free": "—", "load": "—",
                                           "lock": "free", "waiting": 0})
        self.assertEqual(task["warm"], "box-a: — · box-b: demo, other · box-c: —")
        self.assertEqual(task["series"], [1.0] * 59 + [8])
        self.assertEqual(view.observation(boxes, "box-c", [1.0])["series"], [1.0, None])

    def test_online_box_that_did_not_answer_is_unreachable_not_offline_or_busy(self) -> None:
        for probe in ("timeout", "failed: Permission denied"):
            box = fleet.BoxStatus("box-a", online=True, probe=probe)
            task = view.observation([box, self.sample()], "box-a", [])
            self.assertEqual(view.box_state(box), probe)
            self.assertEqual(task["message"], "1 idle · 0 busy · 1 unreachable · 0 offline")
            self.assertEqual(task["rows"][0]["state"], probe)
            self.assertEqual(task["rows"][0]["free"], "—")
            self.assertEqual(task["online"], 2)
            self.assertEqual(task["status"], "success")
        alone = view.observation([fleet.BoxStatus("box-a", online=True, probe="timeout")], "box-a", [])
        self.assertEqual(alone["status"], "warning")

    def test_successful_probe_overrides_offline_hint_in_rows_and_metrics(self) -> None:
        for busy in (False, True):
            box = replace(self.sample(), online=False, busy=busy, jobs_running=int(busy))
            task = view.observation([box], "box-a", [])
            self.assertEqual(view.box_state(box), "busy" if busy else "idle")
            self.assertEqual(task["online"], 1)
            self.assertEqual(task["running"], int(busy))
            self.assertEqual(task["minFree"], 12.5)
            self.assertEqual(task["series"], [12.5])
            self.assertEqual(task["status"], "warning" if busy else "success")
            self.assertIn("0 offline", task["message"])

    def test_every_live_value_is_bound_to_declared_state(self) -> None:
        task = view.observation([self.sample()], "box-a", [])
        document = view.publication(task, ["box-a"], 60, "session-test")
        self.assertEqual(document["taskKey"], "rbox-fleet")
        self.assertEqual(document["lifecycle"], {"mode": "run", "expectedUpdateIntervalSeconds": 60,
                                               "ttlSeconds": 86400})
        elements = document["spec"]["elements"]
        self.assertIsInstance(elements["fleet"]["props"]["message"], str)
        self.assertNotIn("rows", elements["boxes"]["props"])
        self.assertEqual([column["id"] for column in elements["boxes"]["props"]["columns"]],
                         [key for key, _ in view.COLUMNS])
        for name, properties in (("summary", ("value",)), ("boxes", ("rowsBinding",)),
                                 ("warm", ("text",)), ("disk", ("values",)),
                                 *((key, ("value",)) for key, _ in view.METRICS)):
            # Labels, columns and Status props are literal; values, text, rows and series bind.
            self.assertIsInstance(elements["disk"]["props"]["label"], str)
            for prop in properties:
                binding = elements[name]["props"][prop]
                key = binding["$state"].removeprefix("/task/")
                self.assertIn(key, task)
                self.assertIn(key, document["stateSchema"]["properties"]["task"]["properties"])

    def fake_run(self, argv: list[str], **kwargs: object) -> runner.Result:
        if argv[1:] == ["status", "--json"]:
            return runner.Result(0, json.dumps({"boxes": [asdict(self.sample())]}).encode())
        if argv[2] == "publish":
            self.document = json.loads(Path(argv[3]).read_text())
            return runner.Result(0, b'{"panelId":"panel-test"}')
        if argv[2] == "list":
            return runner.Result(0, b'{"panels":[],"nextCursor":null}')
        if argv[2] == "show":
            return runner.Result(0, json.dumps({**self.document, "metadataVersion": 1,
                                               "definitionRevision": 1}).encode())
        if argv[2] == "state":
            return runner.Result(0, b'{"epoch":null,"sequence":1,"leaseExpiresAt":null}')
        return runner.Result(0, b'{"sequence":1}')

    def test_once_publishes_once_reuses_panel_id_and_resends_history_on_restart(self) -> None:
        with patch.object(runner, "run", side_effect=self.fake_run) as run:
            self.assertEqual(panel.main(["once"]), 0)
            self.assertEqual(panel.main(["once"]), 0)
        actions = [call.args[0][2] for call in run.call_args_list]
        self.assertEqual(actions.count("publish"), 1)
        self.assertEqual(actions.count("doctor"), 1)
        self.assertEqual(actions.count("session-start"), 1)
        self.assertLess(actions.index("session-start"), actions.index("doctor"))
        updates = [call for call in run.call_args_list if call.args[0][2] == "update"]
        self.assertEqual(len(updates), 2)
        self.assertEqual(updates[-1].args[0][-1], "panel-test")
        self.assertEqual(json.loads(updates[-1].kwargs["data"])["series"], [12.5, 12.5])
        self.assertNotIn("task", json.loads(updates[-1].kwargs["data"]))
        self.assertEqual(json.loads((self.root / ".rbox/panel.json").read_text())["panelId"], "panel-test")

    def test_changed_definition_replaces_the_existing_card(self) -> None:
        path = self.root / "panel.json"
        task = view.observation([self.sample()], "box-a", [])
        with patch.object(runner, "run", side_effect=self.fake_run) as run:
            publisher.Publisher(path).observe(task, ["box-a"], "box-a", now=100)
            publisher.Publisher(path).observe(task, ["box-a"], "box-a", now=200)
            cache = json.loads(path.read_text())
            cache["definition"] = "stale-layout"
            path.write_text(json.dumps(cache))
            publisher.Publisher(path).observe(task, ["box-a"], "box-a", now=300)
        actions = [call.args[0][2] for call in run.call_args_list]
        self.assertEqual(actions.count("publish"), 1)
        self.assertEqual(actions.count("complete"), 0)
        self.assertEqual(actions.count("definition"), 1)
        self.assertEqual(json.loads(path.read_text())["definition"],
                         publisher.definition(view.publication(task, ["box-a"], 60, None)))
        self.assertEqual(json.loads(path.read_text())["series"], task["series"])

    def test_renewal_cadence_survives_restart(self) -> None:
        path = self.root / "panel.json"
        task = view.observation([self.sample()], "box-a", [])
        with patch.object(runner, "run", side_effect=self.fake_run) as run:
            publisher.Publisher(path).observe(task, ["box-a"], "box-a", now=100)
            for now in (86499, 86500, 86501, 172900):
                publisher.Publisher(path).observe(task, ["box-a"], "box-a", now=now)
        renewals = [call.args[0] for call in run.call_args_list if call.args[0][2] == "renew"]
        self.assertEqual(renewals, [["hiboss", "panel", "renew", "panel-test", "--ttl", "86400"]] * 2)

    def test_lease_conflict_follows_exact_instruction_only_once(self) -> None:
        for action in ("update", "stream"):
            command = ["hiboss", "panel", action, "panel-test", "--takeover-epoch", "17"]
            error = ("lease_conflict: retry with `" + " ".join(command) + "`").encode()
            conflict = runner.Result(1, stderr=error)
            with patch.object(runner, "run", side_effect=[conflict, runner.Result(0), conflict]) as run:
                with self.assertRaisesRegex(RuntimeError, "lease_conflict"):
                    publisher.update("panel-test", {"series": [None]})
            self.assertEqual(run.call_count, 3)
            self.assertEqual(run.call_args_list[1].args[0], ["hiboss", "panel", "state", "panel-test"])
            self.assertEqual(run.call_args.args[0], command)
            self.assertEqual(run.call_args.kwargs["data"], b'{"series": [null]}\n')

    def test_lease_conflict_without_exact_instruction_exits_nonzero(self) -> None:
        layout = publisher.definition(view.publication(view.observation([self.sample()], "box-a", []),
                                                       ["box-a"], 60, None))
        publisher.save(self.root / ".rbox/panel.json",
                       {"panelId": "panel-test", "renewedAt": 1e12, "definition": layout})

        def run(argv: list[str], **kwargs: object) -> runner.Result:
            return (runner.Result(1, stderr=b"lease_conflict: wait for producer")
                    if argv[2] == "update" else self.fake_run(argv, **kwargs))

        with patch.object(runner, "run", side_effect=run) as calls, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(panel.main(["once"]), 1)
        self.assertEqual(calls.call_count, 3)

    def test_lease_takeover_success_and_foreign_instructions_are_not_executed(self) -> None:
        command = "hiboss panel update panel-test --takeover-epoch epoch-test"
        conflict = runner.Result(1, stderr=f"lease_conflict: retry with `{command}`".encode())
        with patch.object(runner, "run", side_effect=[conflict, runner.Result(0), runner.Result(0)]) as run:
            publisher.update("panel-test", {"series": []})
        self.assertEqual(run.call_args.args[0], command.split())
        self.assertEqual(run.call_count, 3)
        for instruction in (command.replace("panel-test", "other-panel"), "sh -c command"):
            error = runner.Result(1, stderr=f"lease_conflict: `{instruction}`".encode())
            with patch.object(runner, "run", return_value=error) as run:
                with self.assertRaises(RuntimeError):
                    publisher.update("panel-test", {})
            self.assertEqual(run.call_count, 1)

    def test_publication_retry_uses_saved_document_and_run_id(self) -> None:
        path = self.root / "panel.json"
        task = view.observation([self.sample()], "box-a", [])
        with patch.object(runner, "run", side_effect=[runner.Result(0), runner.Result(0), runner.Result(1)]):
            with self.assertRaises(RuntimeError):
                publisher.Publisher(path).observe(task, ["box-a"], "box-a", now=100)
        cached = publisher.read(path)
        with patch.object(runner, "run", side_effect=self.fake_run) as run:
            publisher.Publisher(path).observe({**task, "series": [None]}, ["box-a"], "box-a", now=200)
        self.assertEqual(self.document, cached["publication"])
        publish = next(call for call in run.call_args_list if call.args[0][2] == "publish")
        self.assertEqual(publish.args[0][-1], cached["runId"])

    def test_missed_snapshot_appends_null_and_changed_shared_box_resets_history(self) -> None:
        with patch.object(runner, "run", return_value=runner.Result(1)), contextlib.redirect_stderr(io.StringIO()):
            boxes = panel.snapshot([self.box])
        task = view.observation(boxes, "box-a", [12.5])
        self.assertEqual(task["series"], [12.5, None])
        self.assertEqual(task["status"], "error")
        path = self.root / "panel.json"
        publisher.save(path, {"series": [12.5], "sharedBox": "box-a"})
        self.assertEqual(publisher.Publisher(path).history("box-b"), [])

    def test_shared_box_override_and_highest_priority_default(self) -> None:
        boxes = [self.box, config.parse_box({"name": "box-b", "priority": 10})]
        self.assertEqual(panel.shared_box(boxes), "box-b")
        config.config_path().write_text('[panel]\nshared_box="box-a"\n')
        self.assertEqual(panel.shared_box(boxes), "box-a")
        config.config_path().write_text('[panel]\nshared_box="missing"\n')
        with self.assertRaises(ValueError):
            panel.shared_box(boxes)

    def test_install_writes_keepalive_logs_and_prints_without_loading(self) -> None:
        with patch.object(runner, "run") as run, contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(panel.main(["install", "--interval", "90", "--session-id", "session-test"]), 0)
        run.assert_not_called()
        path = self.root / "Library/LaunchAgents/com.rbox.panel.plist"
        document = plistlib.loads(path.read_bytes())
        self.assertTrue(document["KeepAlive"])
        self.assertNotIn("StartInterval", document)
        self.assertEqual(document["ProgramArguments"][-4:], ["--interval", "90", "--session-id", "session-test"])
        self.assertEqual(document["StandardOutPath"], str(self.root / ".rbox/panel.log"))
        self.assertEqual(document["StandardErrorPath"], document["StandardOutPath"])
        self.assertIn("launchctl bootstrap gui/", output.getvalue())
