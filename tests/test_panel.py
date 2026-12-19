# Fleet card state, publisher lifecycle, CLI and LaunchAgent regression tests.
# All HiBoss and snapshot invocations use a stubbed runner and temporary HOME.
import contextlib
import io
import json
from dataclasses import replace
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

    def test_states_count_every_box_and_rows_carry_a_reason(self) -> None:
        busy = replace(self.sample(), name="box-b", holder=fleet.Holder("job", "demo", 42), waiting=2,
                       jobs_running=1, free_gib=8)
        warm = replace(self.sample(), warm_repos=("demo", "other"))
        slow = fleet.BoxStatus("box-d", online=True, probe="failed: Permission denied")
        task = view.observation([warm, busy, fleet.BoxStatus("box-c"), slow])
        self.assertEqual(task["states"], {"idle": 1, "busy": 1, "unreachable": 1, "offline": 1})
        self.assertEqual(task["running"], 1)
        self.assertEqual([row["box"] for row in task["rows"]], ["box-a", "box-b", "box-d", "box-c"])
        self.assertEqual(task["rows"][0], {"box": "box-a", "state": "idle", "reason": "demo, other",
                                           "free": 12.5, "load": "2/4"})
        self.assertEqual(task["rows"][1]["reason"], "demo · 42s · 2 waiting")
        self.assertEqual(task["rows"][2], {"box": "box-d", "state": "unreachable",
                                           "reason": "failed: Permission denied", "free": "—", "load": "—"})
        self.assertEqual(task["rows"][3]["reason"], "")
        many = view.reason(replace(self.sample(), warm_repos=tuple(f"repo-{index}" for index in range(5))), "idle")
        self.assertEqual(many, "repo-0, repo-1, repo-2 +2 warm")

    def test_disk_bars_and_lowest_free_cover_reachable_boxes_in_ascending_order(self) -> None:
        boxes = [replace(self.sample(), name="roomy", free_gib=120.04), replace(self.sample(), name="tight", free_gib=3.21),
                 fleet.BoxStatus("gone", free_gib=1.0), fleet.BoxStatus("lost", online=True, probe="timeout", free_gib=0.5)]
        task = view.observation(boxes)
        self.assertEqual((task["diskNames"], task["diskFree"]), (["tight", "roomy"], [3.2, 120.0]))
        self.assertEqual((task["minFree"], task["minFreeNote"]), (3.2, "on tight"))

    def test_trends_mark_a_missed_snapshot_as_a_gap_not_a_zero(self) -> None:
        boxes = [fleet.BoxStatus("a-off"), replace(self.sample(), name="c-idle"),
                 replace(self.sample(), name="d-busy", busy=True, jobs_running=2)]
        task = view.observation(boxes, {"healthySeries": [1.0], "runningSeries": [0.0]})
        self.assertEqual(task["healthySeries"], [1.0, 2])
        self.assertEqual(task["runningSeries"], [0.0, 2])
        self.assertEqual(task["minFreeSeries"], [12.5])
        missed = view.observation([fleet.BoxStatus(box.name) for box in boxes], {"healthySeries": [2.0] * 60})
        self.assertEqual(missed["healthySeries"], [2.0] * 59 + [None])
        self.assertEqual(missed["runningSeries"], [None])
        self.assertEqual((missed["minFree"], missed["minFreeSeries"], missed["diskFree"]), ("—", [None], []))
        self.assertEqual(missed["states"]["offline"], 3)

    def test_successful_probe_overrides_offline_hint(self) -> None:
        for busy in (False, True):
            box = replace(self.sample(), online=False, busy=busy, jobs_running=int(busy))
            task = view.observation([box])
            self.assertEqual(view.box_state(box), "busy" if busy else "idle")
            self.assertEqual(task["states"]["offline"], 0)
            self.assertEqual((task["running"], task["minFree"]), (int(busy), 12.5))

    def test_stamp_labels_from_the_publishing_host_never_make_a_box_unreachable(self) -> None:
        foreign = replace(self.sample(), probe="FOREIGN STAMP: run `rbox ensure box-a` explicitly",
                          probe_step="ok")
        held = replace(self.sample(), name="box-c", probe="STALE: auto-ensure on next use", probe_step="ok",
                       holder=fleet.Holder("job", "demo", 7))
        failed = fleet.BoxStatus("box-d", online=True, probe="failed: Permission denied")
        # The reset path labels a box it could not reach FOREIGN STAMP too, without a completed step.
        unread = fleet.BoxStatus("box-e", online=True, probe="FOREIGN STAMP: run `rbox ensure box-e` explicitly")
        down = fleet.BoxStatus("box-f", online=False, probe="FOREIGN STAMP: run `rbox ensure box-f` explicitly")
        boxes = [fleet.decode(json.loads(json.dumps(fleet.encode(box))))
                 for box in (foreign, held, failed, unread, down)]
        task = view.observation(boxes)
        self.assertEqual(task["states"], {"idle": 1, "busy": 1, "unreachable": 2, "offline": 1})
        rows = {row["box"]: row for row in task["rows"]}
        self.assertEqual(rows["box-a"]["reason"], "FOREIGN STAMP")
        self.assertEqual(rows["box-c"]["reason"], "STALE · demo · 7s")
        self.assertEqual((rows["box-d"]["state"], rows["box-e"]["state"], rows["box-f"]["state"]),
                         ("unreachable", "unreachable", "offline"))
        self.assertEqual(task["healthySeries"], [2])

    def test_publication_is_catalog_v3_with_a_tile_and_every_binding_declared(self) -> None:
        task = view.observation([self.sample(), fleet.BoxStatus("box-b")])
        document = view.publication(task, ["box-a", "box-b"], 60, "session-test")
        self.assertEqual((document["taskKey"], document["catalogVersion"]), ("rbox-fleet", 3))
        self.assertEqual(document["lifecycle"], {"mode": "run", "expectedUpdateIntervalSeconds": 60,
                                               "initialVisibilitySeconds": 86400})
        spec = document["spec"]
        self.assertEqual(spec["tile"], ["states", "running", "minFree"])
        declared = document["stateSchema"]["properties"]["task"]["properties"]
        self.assertEqual(set(declared), set(task))
        self.assertEqual(set(declared["states"]["properties"]), {key for key, _, _ in view.SEGMENTS})
        bindings = [value["$state"] for element in spec["elements"].values()
                    for value in element["props"].values() if isinstance(value, dict) and "$state" in value]
        self.assertTrue(bindings)
        for pointer in bindings:
            self.assertIn(pointer.removeprefix("/task/"), task)
        columns = spec["elements"]["boxes"]["props"]["columns"]
        self.assertEqual([column["id"] for column in columns], ["box", "state", "free", "load"])
        self.assertTrue(all(isinstance(column["label"], str) for column in columns))

    registered = False
    NO_SESSION = b"No resolved session; run `hiboss hook session-start` and retry"

    def fake_run(self, argv: list[str], **kwargs: object) -> runner.Result:
        if argv[1:] == ["hook", "session-start"]:
            self.registered = True
        if argv[1:] == ["panel", "doctor"] and not self.registered:
            return runner.Result(1, stderr=self.NO_SESSION)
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
        self.assertEqual(actions.count("doctor"), 2)
        self.assertEqual(actions.count("session-start"), 1)
        self.assertLess(actions.index("session-start"), len(actions) - actions[::-1].index("doctor"))
        updates = [call for call in run.call_args_list if call.args[0][2] == "update"]
        self.assertEqual(len(updates), 2)
        self.assertEqual(updates[-1].args[0][3], "panel-test")
        self.assertEqual(json.loads(updates[-1].kwargs["data"])["minFreeSeries"], [12.5, 12.5])
        self.assertNotIn("task", json.loads(updates[-1].kwargs["data"]))
        self.assertEqual(json.loads((self.root / ".rbox/panel.json").read_text())["panelId"], "panel-test")

    def test_changed_definition_replaces_the_existing_card(self) -> None:
        path = self.root / "panel.json"
        task = view.observation([self.sample()])
        with patch.object(runner, "run", side_effect=self.fake_run) as run:
            publisher.Publisher(path).observe(task, ["box-a"], now=100)
            publisher.Publisher(path).observe(task, ["box-a"], now=200)
            cache = json.loads(path.read_text())
            cache["definition"] = "stale-layout"
            path.write_text(json.dumps(cache))
            publisher.Publisher(path).observe(task, ["box-a"], now=300)
        actions = [call.args[0][2] for call in run.call_args_list]
        self.assertEqual(actions.count("publish"), 1)
        self.assertEqual(actions.count("complete"), 0)
        self.assertEqual(actions.count("definition"), 1)
        self.assertEqual(json.loads(path.read_text())["definition"],
                         publisher.definition(view.publication(task, ["box-a"], 60, None)))
        self.assertEqual(json.loads(path.read_text())["trends"]["minFreeSeries"], task["minFreeSeries"])

    def test_every_update_renews_visibility_and_no_daily_renew_remains(self) -> None:
        path = self.root / "panel.json"
        task = view.observation([self.sample()])
        with patch.object(runner, "run", side_effect=self.fake_run) as run:
            for now in (100, 86500, 172900):
                publisher.Publisher(path).observe(task, ["box-a"], now=now)
        commands = [call.args[0] for call in run.call_args_list]
        self.assertEqual([argv for argv in commands if argv[2] == "update"],
                         [["hiboss", "panel", "update", "panel-test", "--renew-for", "86400"]] * 3)
        self.assertFalse([argv for argv in commands if argv[2] == "renew"])

    def test_stored_session_is_reused_without_registering_a_new_one(self) -> None:
        self.registered = True
        with patch.object(runner, "run", side_effect=self.fake_run) as run:
            self.assertEqual(panel.main(["once"]), 0)
        actions = [call.args[0][2] for call in run.call_args_list]
        self.assertEqual(actions.count("session-start"), 0)
        self.assertEqual(actions.count("publish"), 1)

    def test_explicit_session_never_registers_one(self) -> None:
        with patch.object(runner, "run", side_effect=self.fake_run) as run, \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(panel.main(["once", "--session-id", "session-test"]), 1)
        self.assertNotIn("session-start", [call.args[0][2] for call in run.call_args_list])

    def test_lease_conflict_takes_over_the_named_epoch_only_once(self) -> None:
        command = ["hiboss", "panel", "update", "panel-test", "--renew-for", "86400"]
        conflict = runner.Result(1, stderr=b"panel lease_conflict: inspect the live epoch, then retry "
                                           b"the original command with --takeover-epoch 17")
        with patch.object(runner, "run", side_effect=[conflict, conflict]) as run:
            with self.assertRaisesRegex(RuntimeError, "lease_conflict"):
                publisher.update("panel-test", {"series": [None]})
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args_list[0].args[0], command)
        self.assertEqual(run.call_args.args[0], [*command, "--takeover-epoch", "17"])
        self.assertEqual(run.call_args.kwargs["data"], b'{"series": [null]}\n')

    def test_lease_conflict_without_exact_instruction_exits_nonzero(self) -> None:
        layout = publisher.definition(view.publication(view.observation([self.sample()]),
                                                       ["box-a"], 60, None))
        publisher.save(self.root / ".rbox/panel.json", {"panelId": "panel-test", "definition": layout})

        def run(argv: list[str], **kwargs: object) -> runner.Result:
            return (runner.Result(1, stderr=b"lease_conflict: wait for producer")
                    if argv[2] == "update" else self.fake_run(argv, **kwargs))

        with patch.object(runner, "run", side_effect=run) as calls, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(panel.main(["once"]), 1)
        self.assertEqual(calls.call_count, 3)

    def test_takeover_ignores_epochs_that_are_not_plain_tokens(self) -> None:
        for error in ("lease_conflict: wait", "lease_conflict --takeover-epoch $(rm)"):
            with self.assertRaises(RuntimeError):
                publisher.takeover(error)
        self.assertEqual(publisher.takeover("retry with --takeover-epoch epoch-test"), "epoch-test")

    def test_stale_cached_publication_is_replaced_with_the_current_layout(self) -> None:
        path = self.root / "panel.json"
        task = view.observation([self.sample()])
        stale = {"protocolVersion": 2, "lifecycle": {"ttlSeconds": 86400}}
        publisher.save(path, {"publication": stale, "runId": "run-old", "definition": "old"})
        self.registered = True
        with patch.object(runner, "run", side_effect=self.fake_run) as run:
            publisher.Publisher(path).observe(task, ["box-a"], now=100)
        publish = next(call.args[0] for call in run.call_args_list if call.args[0][2] == "publish")
        self.assertNotEqual(publish[-1], "run-old")
        self.assertEqual(self.document, view.publication(task, ["box-a"], 60, None))

    def test_daemon_logs_a_failed_cycle_and_keeps_running(self) -> None:
        def run(argv: list[str], **kwargs: object) -> runner.Result:
            return runner.Result(1, stderr=b"invalid_lifecycle") if argv[2] == "publish" else \
                self.fake_run(argv, **kwargs)

        sleeps: list[float] = []

        def sleep(seconds: float) -> None:
            sleeps.append(seconds)
            if len(sleeps) == 2:
                raise KeyboardInterrupt

        with patch.object(runner, "run", side_effect=run) as calls, patch("time.sleep", sleep), \
                contextlib.redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(panel.main([]), 130)
        self.assertEqual(len(sleeps), 2)
        self.assertEqual(errors.getvalue().count("invalid_lifecycle"), 2)
        actions = [call.args[0][2] for call in calls.call_args_list]
        self.assertEqual(actions.count("session-start"), 1)

    def test_publication_retry_uses_saved_document_and_run_id(self) -> None:
        path = self.root / "panel.json"
        task = view.observation([self.sample()])
        with patch.object(runner, "run", side_effect=[runner.Result(0), runner.Result(1)]):
            with self.assertRaises(RuntimeError):
                publisher.Publisher(path).observe(task, ["box-a"], now=100)
        cached = publisher.read(path)
        with patch.object(runner, "run", side_effect=self.fake_run) as run:
            publisher.Publisher(path).observe({**task, "runningSeries": [None]}, ["box-a"], now=200)
        self.assertEqual(self.document, cached["publication"])
        publish = next(call for call in run.call_args_list if call.args[0][2] == "publish")
        self.assertEqual(publish.args[0][-1], cached["runId"])

    def test_failed_snapshot_reads_as_all_offline_and_old_cache_keys_are_dropped(self) -> None:
        with patch.object(runner, "run", return_value=runner.Result(1)), contextlib.redirect_stderr(io.StringIO()):
            boxes = panel.snapshot([self.box])
        task = view.observation(boxes, {"runningSeries": [1.0]})
        self.assertEqual((task["states"]["offline"], task["runningSeries"]), (1, [1.0, None]))
        path = self.root / "panel.json"
        publisher.save(path, {"series": [12.5], "sharedBox": "box-a"})
        with patch.object(runner, "run", side_effect=self.fake_run):
            publisher.Publisher(path).observe(task, ["box-a"], now=100)
        self.assertFalse({"series", "sharedBox"} & set(publisher.read(path)))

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

    def test_linux_install_writes_a_throttled_systemd_user_unit(self) -> None:
        with patch.object(runner, "run") as run, patch("sys.platform", "linux"), \
                patch.dict("os.environ", {"HIBOSS_PROFILE": "rbox"}), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(panel.main(["install", "--interval", "90"]), 0)
        run.assert_not_called()
        unit = (self.root / ".config/systemd/user/rbox-panel.service").read_text()
        self.assertIn("Restart=always\nRestartSec=60\n", unit)
        self.assertIn("rbox-panel --interval 90\n", unit)
        self.assertIn("Environment=HIBOSS_PROFILE=rbox\n", unit)
        self.assertIn(f"StandardOutput=append:{self.root / '.rbox/panel.log'}", unit)
        self.assertIn("systemctl --user enable --now rbox-panel.service", output.getvalue())

