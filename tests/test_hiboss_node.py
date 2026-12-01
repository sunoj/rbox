# Box-node sampling, durable publication and bounded lease-recovery regressions.
# Uses synthetic proc/home trees and a runner seam; never contacts HiBoss.
import contextlib
import importlib.util
import io
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from rbox.tasks.store import SCHEMA

SPEC = importlib.util.spec_from_file_location("hiboss_node", Path(__file__).resolve().parents[1] / "bootstrap/hiboss-node.py")
assert SPEC is not None and SPEC.loader is not None
node = importlib.util.module_from_spec(SPEC)
with patch.object(sys, "path", [str(Path(__file__).resolve().parents[1] / "bootstrap"), *sys.path]):
    SPEC.loader.exec_module(node)


class FakeHiboss:
    def __init__(self) -> None:
        self.calls: list[tuple[list[str], str | None]] = []
        self.documents: list[dict[str, object]] = []
        self.fail = ""
        self.conflict = False

    def __call__(self, args: list[str], data: str | None) -> subprocess.CompletedProcess[str]:
        self.calls.append((args, data))
        if args[1] == self.fail:
            return subprocess.CompletedProcess(args, 1, "", "synthetic-private-value")
        if args[1] == "update" and self.conflict:
            return subprocess.CompletedProcess(args, 1, "", "lease_conflict: `hiboss panel stream panel-a --takeover-epoch epoch-a`")
        if args[1] == "publish":
            self.documents.append(json.loads(Path(args[2]).read_text()))
        if args[1] == "definition":
            self.documents.append(json.loads(Path(args[-1]).read_text()))
        if args[1] == "show":
            return subprocess.CompletedProcess(args, 0, '{"metadataVersion":2,"definitionRevision":3}', "")
        if args[1] == "state":
            return subprocess.CompletedProcess(args, 0, '{"epoch":"epoch-a","sequence":4}', "")
        if args[1] == "list":
            return subprocess.CompletedProcess(args, 0, '{"panels":[],"nextCursor":null}', "")
        return subprocess.CompletedProcess(args, 0, '{"panelId":"panel-a"}', "")


class NodeTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.proc = self.home / "proc"
        self.proc.mkdir()
        (self.proc / "sys/kernel/random").mkdir(parents=True)
        (self.proc / "sys/kernel/random/boot_id").write_text("boot-a\n")
        (self.proc / "stat").write_text("cpu 10 0 10 80 0 0 0 0 8 0\n")
        (self.proc / "meminfo").write_text("MemTotal: 8388608 kB\nMemAvailable: 2097152 kB\n")
        (self.proc / "loadavg").write_text("1.5 1 1 1/1 1\n")
        (self.proc / "uptime").write_text("7200 0\n")
        self.fake = FakeHiboss()
        self.producer = node.Node(self.home, self.fake, self.proc)

    def test_cpu_deltas_ignore_guest_and_history_has_real_gaps(self) -> None:
        sampler = self.producer.sampler
        first = sampler.sample(100)
        self.assertEqual(first["series"], [None])
        self.assertEqual(first["cpu"], "—")
        (self.proc / "stat").write_text("cpu 60 0 10 130 0 0 0 0 50 0\n")
        second = sampler.sample(160)
        self.assertEqual(second["cpu"], 50)
        self.assertEqual(second["series"], [None, 50])
        sampler.gap()
        self.assertEqual(sampler.sample(220)["series"], [None, 50, None, None])
        for index in range(70):
            sampler.sample(280 + index * 60)
        self.assertEqual(len(sampler.series), 60)

    def test_memory_disk_and_uptime_have_real_denominators(self) -> None:
        disk = node.shutil._ntuple_diskusage(100 * 1024**3, 25 * 1024**3, 75 * 1024**3)
        with patch.object(node.shutil, "disk_usage", return_value=disk):
            task = self.producer.sampler.sample(100)
        self.assertEqual(task["memoryGiB"], 6)
        self.assertEqual(task["memoryUsed"], 0.75)
        self.assertEqual(task["diskFreeGiB"], 75)
        self.assertEqual(task["diskUsed"], 0.25)
        self.assertEqual(task["uptimeHours"], 2)
        self.assertEqual(task["load1"], 1.5)
        self.assertEqual(task["lock"], "free")

    def test_rbox_records_ignore_dead_waiters_and_count_unfinished_jobs(self) -> None:
        root = self.home / ".rbox"
        (root / "queue").mkdir(parents=True)
        (self.proc / "123").mkdir()
        (self.proc / "123/stat").write_text("123 (worker) " + " ".join(["0"] * 19 + ["42"]))
        record = {"pid": 123, "identity": "42", "started": 100, "repo": "demo"}
        (root / "holder").write_text(json.dumps(record))
        (root / "queue/live").write_text(json.dumps(record))
        (root / "queue/dead").write_text(json.dumps({**record, "identity": "41"}))
        (root / "jobs/active").mkdir(parents=True)
        (root / "jobs/done").mkdir()
        (root / "jobs/done/exit").touch()
        task = self.producer.sampler.sample(160)
        self.assertEqual((task["lock"], task["waiting"], task["running"]), ("demo · 60s", 1, 1))

    def test_publish_validate_same_boot_reuse_and_six_hour_renewal(self) -> None:
        with patch.dict(node.os.environ, {}, clear=True), patch.object(node.socket, "gethostname", return_value="box-a"):
            self.producer.tick(100)
        self.assertEqual([call[0][1] for call in self.fake.calls], ["session-start", "validate", "publish", "list", "update"])
        self.assertIsNone(self.fake.calls[0][1])
        self.assertEqual(self.fake.documents[0]["title"], "box-a")
        self.assertEqual(self.fake.documents[0]["taskKey"], "box-box-a")
        cached = json.loads(self.producer.path.read_text())
        self.assertEqual((cached["bootId"], cached["panelId"]), ("boot-a", "panel-a"))
        self.assertEqual(self.fake.calls[2][0][-2:], ["--run-id", "boot-a"])
        self.fake.calls.clear()
        restarted = node.Node(self.home, self.fake, self.proc)
        restarted.tick(160)
        self.assertEqual([call[0][1] for call in self.fake.calls], ["session-start", "list", "update"])
        self.fake.calls.clear()
        restarted.tick(100 + node.RENEW_INTERVAL)
        self.assertEqual(self.fake.calls[0][0], ["panel", "renew", "panel-a", "--ttl", "604800"])
        self.assertEqual(self.fake.calls[1][0][1], "update")

    def test_configured_box_name_sets_title_and_task_key_without_hostname(self) -> None:
        with patch.dict(node.os.environ, {"RBOX_BOX_NAME": "box-a"}):
            with patch.object(node.socket, "gethostname", side_effect=AssertionError("unexpected hostname lookup")):
                self.producer.tick(100)
        self.assertEqual(self.fake.documents[0]["title"], "box-a")
        self.assertEqual(self.fake.documents[0]["taskKey"], "box-box-a")

    def test_reboot_completes_old_card_before_publishing(self) -> None:
        self.producer.tick(100)
        (self.proc / "sys/kernel/random/boot_id").write_text("boot-b")
        self.fake.calls.clear()
        self.fake.fail = "complete"
        with self.assertRaises(RuntimeError):
            self.producer.tick(160)
        self.assertEqual(len(self.fake.calls), 1)
        self.fake.fail = ""
        self.fake.calls.clear()
        self.producer.tick(220)
        self.assertEqual([call[0][1] for call in self.fake.calls], ["complete", "validate", "publish", "list", "update"])
        self.assertEqual(self.fake.calls[2][0][-1], "boot-b")

    def test_uncertain_publish_reuses_identical_document_and_run_id(self) -> None:
        self.fake.fail = "publish"
        with self.assertRaises(RuntimeError):
            self.producer.tick(100)
        saved = json.loads(self.producer.path.read_text())["publication"]
        self.fake.fail = ""
        self.producer.tick(160)
        self.assertEqual(self.fake.documents[0], saved)
        self.assertNotIn("publication", json.loads(self.producer.path.read_text()))

    def test_lease_conflict_uses_exact_suggestion_once_and_never_fights(self) -> None:
        self.producer.tick(100)
        self.fake.calls.clear()
        self.fake.conflict = True
        self.producer.tick(160)
        self.assertEqual([call[0][1] for call in self.fake.calls], ["update", "state", "stream"])
        self.assertEqual(self.fake.calls[-1][0][-2:], ["--takeover-epoch", "epoch-a"])
        self.assertEqual(self.fake.calls[0][1], self.fake.calls[-1][1])
        self.fake.calls.clear()
        with self.assertRaises(RuntimeError):
            self.producer.tick(220)
        self.assertEqual([call[0][1] for call in self.fake.calls], ["update"])

    def test_failed_renewal_retries_and_cli_errors_are_not_logged(self) -> None:
        self.producer.tick(100)
        self.fake.fail = "renew"
        with self.assertRaises(RuntimeError):
            self.producer.tick(100 + node.RENEW_INTERVAL)
        self.assertEqual(json.loads(self.producer.path.read_text())["renewedAt"], 100)
        self.fake.fail = ""
        self.producer.tick(160 + node.RENEW_INTERVAL)
        self.assertEqual(json.loads(self.producer.path.read_text())["renewedAt"], 160 + node.RENEW_INTERVAL)
        output = io.StringIO()
        with patch.object(self.producer, "tick", side_effect=[RuntimeError("synthetic-private-value"), None]) as tick:
            with patch.object(node.time, "sleep", side_effect=[None, KeyboardInterrupt]), contextlib.redirect_stderr(output):
                with self.assertRaises(KeyboardInterrupt):
                    self.producer.loop()
        self.assertEqual(tick.call_count, 2)
        self.assertIn("retrying", output.getvalue())
        self.assertNotIn("synthetic-private-value", output.getvalue())

    def test_panel_uses_only_supported_state_bindings(self) -> None:
        document = node.publication(self.producer.sampler.sample(100), "box-a")
        self.assertEqual(document["title"], "box-a")
        self.assertEqual(document["lifecycle"]["ttlSeconds"], 604800)
        elements = document["spec"]["elements"]
        for key, label in (("completed", "Completed (24h)"), ("queued", "Queued")):
            self.assertEqual(elements[key]["props"]["label"], label)
            self.assertIn(key, elements["main"]["children"])
            self.assertIn(key, document["stateSchema"]["properties"]["task"]["required"])
        self.assertEqual(elements["lock"], {
            "type": "Text", "props": {"text": {"$state": "/task/lock"}}, "children": []})
        self.assertEqual(document["stateSchema"]["properties"]["task"]["properties"]["lock"],
                         {"type": "string"})
        for name, element in elements.items():
            props = element["props"]
            if name in ("main", "lock"):
                continue
            self.assertIsInstance(props["label"], str)
            binding = props["values" if name == "series" else "value"]
            self.assertEqual(binding, {"$state": f"/task/{name}"})
        progress = [name for name, element in elements.items() if element["type"] == "Progress"]
        self.assertEqual(progress, ["memoryUsed", "diskUsed"])

    def test_old_layout_is_replaced_in_place_and_failure_retries(self) -> None:
        self.producer.tick(100)
        cached = json.loads(self.producer.path.read_text())
        cached.pop("definition")  # Cache from the producer before layout fingerprints existed.
        node.save(self.producer.path, cached)
        self.fake.calls.clear()
        self.fake.fail = "definition"
        with self.assertRaises(RuntimeError):
            self.producer.tick(160)
        self.assertEqual(json.loads(self.producer.path.read_text()), cached)
        self.fake.fail = ""
        self.fake.calls.clear()
        self.producer.tick(220)
        self.assertEqual([call[0][1] for call in self.fake.calls], ["show", "state", "definition", "update"])
        body = self.fake.documents[-1]
        self.assertEqual((body["expectedMetadataVersion"], body["expectedDefinitionRevision"]), (2, 3))
        self.assertEqual(body["expectedState"], {"epoch": "epoch-a", "sequence": 4})
        self.assertIsNone(body["expectedEpoch"])
        for key in ("title", "taskKey", "lifecycle", "sessionId"):
            self.assertNotIn(key, body)
        self.assertIn("completed", body["spec"]["elements"])
        self.assertEqual(json.loads(self.producer.path.read_text())["panelId"], "panel-a")
        self.fake.calls.clear()
        self.producer.tick(280)
        self.assertEqual([call[0][1] for call in self.fake.calls], ["update"])

    def test_work_metrics_refresh_on_ticks_and_read_errors_still_update_card(self) -> None:
        database = self.home / ".rbox/inbox/tasks.sqlite"
        database.parent.mkdir(parents=True)
        connection = sqlite3.connect(database)
        self.addCleanup(connection.close)
        connection.execute(SCHEMA)
        connection.execute("INSERT INTO tasks(id,spec,digest,state) VALUES(?,?,?,?)",
                           ("a" * 32, "{}", "synthetic", "QUEUED"))
        connection.commit()
        self.producer.tick(100)
        self.assertEqual(json.loads(self.fake.calls[-1][1])["queued"], "1 queued")
        connection.execute("UPDATE tasks SET state='PREPARING'")
        connection.commit()
        self.producer.tick(160)
        self.assertEqual(json.loads(self.fake.calls[-1][1])["queued"], "0 queued · 1 preparing")
        connection.execute("BEGIN EXCLUSIVE")
        self.producer.tick(220)
        task = json.loads(self.fake.calls[-1][1])
        self.assertEqual((task["completed"], task["queued"]), ("?", "?"))
        self.assertEqual(task["waiting"], 0)
        connection.rollback()


if __name__ == "__main__":
    unittest.main()
