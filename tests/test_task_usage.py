# Hermetic command-accounting paths through durable completion, polling and push.
# Exercises the existing supervisor, journals and local-only usage CLI with fixture identities.
import hashlib
import io
import json
import shlex
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from rbox import cli, commands, shell, usage
from rbox.results import protocol
from rbox.results.inbox import Inbox
from rbox.tasks import agent, client, receive
from rbox.tasks.files import durable_write
from rbox.tasks.model import Spec
from rbox.tasks.store import Store
from shell_support import run_script

KEY = "a" * 32
HASH = "b" * 64
FIELDS = ("started_at", "finished_at", "cpu_user_s", "cpu_sys_s", "max_rss_kib")
VALUES = dict(zip(FIELDS, (100.0, 110.0, 2.0, 1.0, 4096)))


class AccountingTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.root = self.home / ".rbox/inbox"
        self.remote = Store(self.root / "tasks.sqlite")
        self.spec = Spec(KEY, "box-a", "builder", "demo", "c" * 40,
                         ("true",), (), 1, HASH, 0, 1)
        self.record = self.remote.accept(self.spec, HASH, "LOCAL_PENDING")
        self.remote.update(KEY, state="RUNNING", token="original")
        self.directory = self.root / "objects" / KEY
        (self.directory / "runtime").mkdir(parents=True)
        self.local_root = self.home / "state/tasks"
        self.inbox = Inbox(self.local_root)
        self.inbox.database.accept(self.spec, HASH, "LOCAL_PENDING")
        self.inbox.database.update(KEY, state="RUNNING", binding="original")

    def complete(self) -> dict[str, object]:
        path = self.directory / "usage-original.json"
        command = shlex.join(["python3", "-c",
                              "import sys; print('original log'); sys.exit(7)"])
        result = run_script(shell.command_scope(str(path)) + "\nrbox_run " + command)
        self.assertEqual(result.code, 7)
        self.assertEqual(result.stdout, b"original log\n")
        self.assertEqual(result.stderr, b"")
        durable_write(self.directory / "log", result.stdout)
        with patch.object(Path, "home", return_value=self.home):
            agent.finish(self.remote.get(KEY), 7, True)
        self.assertTrue(self.remote.settle(KEY, "original"))
        return receive.inspect(self.root, KEY, HASH, 0, no_kick=True)

    def assert_measured(self, receipt: dict[str, object]) -> None:
        for field in FIELDS:
            self.assertIsNotNone(receipt[field], field)
        self.assertGreaterEqual(receipt["finished_at"], receipt["started_at"])
        self.assertGreater(receipt["max_rss_kib"], 0)
        self.assertEqual(receipt["command_exit"], 7)

    def test_command_measurements_reach_local_journal_by_poll(self) -> None:
        raw = self.complete()
        with patch.object(client, "journal", return_value=self.inbox.database):
            receipt = client.remember(self.inbox.database.get(KEY), client.validate(self.record, raw))
        self.assert_measured(receipt)
        self.assert_measured(self.inbox.database.get(KEY).receipt())

    def test_command_measurements_reach_local_journal_by_push(self) -> None:
        self.complete()
        raw = self.remote.get(KEY).receipt()
        data = b"original log\n"
        body = protocol.encode({"receipt": raw, "log_size": len(data),
                                "log_hash": hashlib.sha256(data).hexdigest()}, 0, data)
        self.assertTrue(self.inbox.accept(self.inbox.database.get(KEY), body)["complete"])
        self.assert_measured(self.inbox.database.get(KEY).receipt())

    def test_old_receipt_remains_valid_by_poll_and_push(self) -> None:
        raw = self.record.receipt()
        raw.update(state="SUCCEEDED", command_exit=0)
        for field in FIELDS:
            del raw[field]
        with patch.object(client, "journal", return_value=self.inbox.database):
            client.remember(self.record, client.validate(self.record, raw))
        body = protocol.encode({"receipt": raw, "log_size": 0,
                                "log_hash": hashlib.sha256(b"").hexdigest()}, 0, b"")
        self.inbox.accept(self.inbox.database.get(KEY), body)
        for field in FIELDS:
            self.assertIsNone(self.inbox.database.get(KEY).receipt()[field])

    def test_measurement_write_failure_preserves_command(self) -> None:
        result = run_script(shell.command_scope(str(self.home / "missing/usage"))
                            + "\nrbox_run bash -c 'printf exact; exit 19'")
        self.assertEqual((result.code, result.stdout, result.stderr), (19, b"exact", b""))

    def test_boundary_clock_failure_does_not_retry_or_change_result(self) -> None:
        path = self.home / "usage.json"
        child = Mock(pid=123, wait=Mock(return_value=7))
        with patch.dict(commands.__dict__, {"MEASUREMENT": str(path)}), \
                patch.object(commands.time, "time", side_effect=[100, OSError("clock")]) as clock, \
                patch.object(commands.subprocess, "Popen", return_value=child) as spawn, \
                patch.object(commands.signal, "signal"), patch.object(commands, "drain"):
            self.assertEqual(commands.execute(["true"]), 7)
        spawn.assert_called_once()
        self.assertEqual(clock.call_count, 2)
        self.assertFalse(path.exists())

    def test_corrupt_measurement_file_preserves_durable_result(self) -> None:
        durable_write(self.directory / "log", b"unchanged\n")
        durable_write(self.directory / "usage-original.json", b"[]")
        with patch.object(Path, "home", return_value=self.home):
            agent.finish(self.remote.get(KEY), 7, True)
        self.assertTrue(self.remote.settle(KEY, "original"))
        receipt = self.remote.get(KEY).receipt()
        self.assertEqual(receipt["command_exit"], 7)
        self.assertEqual((self.directory / "log").read_bytes(), b"unchanged\n")
        self.assertTrue(all(receipt[field] is None for field in FIELDS))

    def test_old_box_schema_poll_and_journal_migration(self) -> None:
        durable_write(self.directory / "log", b"")
        self.remote.update(KEY, state="SUCCEEDED", command_exit=0)
        with self.remote.transaction() as connection:
            for field in FIELDS:
                connection.execute(f"ALTER TABLE tasks DROP COLUMN {field}")
        raw = receive.inspect(self.root, KEY, HASH, 0, no_kick=True)
        for field in FIELDS:
            self.assertIsNone(raw[field])
        Store(self.remote.path)
        for field in FIELDS:
            self.assertIsNone(self.remote.get(KEY).receipt()[field])
        with self.remote.transaction() as connection:
            columns = {row["name"] for row in connection.execute("PRAGMA table_info(tasks)")}
        self.assertTrue(set(FIELDS) <= columns)

    def test_invalid_measurements_do_not_change_completion(self) -> None:
        for invalid in ({"cpu_user_s": -1}, {"started_at": float("nan")},
                        {"finished_at": 99}, {"max_rss_kib": True}):
            self.inbox.database.observed(KEY, "SUCCEEDED", 0, "",
                                         markers={**VALUES, **invalid})
            receipt = self.inbox.database.get(KEY).receipt()
            self.assertEqual(receipt["command_exit"], 0)
            self.assertIsNone(receipt["started_at"])

    def add(self, key: str, box: str, repo: str, state: str,
            values: dict[str, object], submitted: float = 1000) -> None:
        from dataclasses import replace
        spec = replace(self.spec, id=key, box=box, repo=repo)
        self.inbox.database.accept(spec, HASH, "LOCAL_PENDING")
        self.inbox.database.observed(key, state, 0 if state == "SUCCEEDED" else None,
                                     "", markers=values)
        with self.inbox.database.transaction() as connection:
            connection.execute("UPDATE tasks SET submitted_at=? WHERE id=?", (submitted, key))

    def test_usage_aggregation_filters_and_missing_measurements(self) -> None:
        self.add("b" * 32, "box-a", "demo", "SUCCEEDED", VALUES)
        self.add("c" * 32, "box-a", "demo", "SUCCEEDED",
                 {**VALUES, "finished_at": 130, "max_rss_kib": 8192})
        self.add("d" * 32, "box-a", "demo", "NOT_STARTED", {})
        self.add("e" * 32, "box-b", "other", "SUCCEEDED", {}, submitted=10)
        rows = usage.summarize(self.inbox.database.path)
        self.assertEqual(len(rows), 2)
        row = rows[0]
        self.assertEqual(row["measured_tasks"], 2)
        self.assertEqual(row["task_count_by_state"]["SUCCEEDED"], 2)
        self.assertEqual(row["task_count_by_state"]["NOT_STARTED"], 1)
        self.assertEqual((row["elapsed_total_s"], row["elapsed_median_s"],
                          row["cpu_total_s"], row["max_rss_kib"]), (40, 20, 6, 8192))
        self.assertIsNone(rows[1]["elapsed_total_s"])
        for filters in ({"box": "box-a"}, {"repo": "demo"}, {"since": 100}):
            self.assertEqual(usage.summarize(self.inbox.database.path, **filters), rows[:1])

    def test_usage_cli_json_and_table_never_load_box_config(self) -> None:
        self.add("b" * 32, "box-a", "demo", "SUCCEEDED", VALUES)
        self.add("c" * 32, "box-b", "other", "NOT_STARTED", {})
        for flags in (["--json"], []):
            output = io.StringIO()
            with patch("rbox.usage.state_dir", return_value=self.home / "state"), \
                    patch("rbox.config.load", side_effect=AssertionError("contacted config")), \
                    patch("rbox.usage.time.time", return_value=1001), redirect_stdout(output):
                self.assertEqual(cli.main(["usage", "--since", "1d", *flags]), 0)
            if flags:
                self.assertEqual(json.loads(output.getvalue()), usage.summarize(self.inbox.database.path))
            else:
                self.assertIn("box-a", output.getvalue())
                self.assertIn("box-b", output.getvalue())
                self.assertIn("- - - -", output.getvalue())
