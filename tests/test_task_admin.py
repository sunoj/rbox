# Hermetic local CLI and journal tests for inventory, rebind and permanent discard.
# Uses temporary state and mocked transport; exercises competing mutations under SQLite locks.
import concurrent.futures
import contextlib
import io
import json
import sqlite3
import threading
import unittest
from dataclasses import replace
from collections.abc import Iterator
from unittest.mock import patch

from rbox import cli, config, runner, task_admin
from rbox.tasks import client, snapshot
from rbox.tasks.model import STATES, Spec
from rbox.tasks.files import digest, durable_write
import test_core

KEY = "a" * 32


class TaskAdminTests(unittest.TestCase):
    def setUp(self) -> None:
        test_core.CoreTests.setUp(self)
        self.database = snapshot.journal()
        package = snapshot.task_directory(KEY) / "payload.tar.gz"
        durable_write(package, b"immutable fixture")
        self.spec = Spec(KEY, "box-a", "builder", "demo", "b" * 40,
                         ("echo", "x" * 100), ("TEST=1",), 2, "c" * 64, 0, 1)
        self.record = self.database.accept(self.spec, digest(package), "LOCAL_PENDING")
        self.other = replace(self.box, name=config.BoxName("box-b"), user="worker", min_free_gib=4,
                             scheduling=replace(self.box.scheduling, target_cap_gib=9))

    def command(self, *arguments: str) -> tuple[int, str]:
        with contextlib.redirect_stdout(io.StringIO()) as output, \
                contextlib.redirect_stderr(io.StringIO()):
            code = cli.main(list(arguments))
        return code, output.getvalue()

    def test_inventory_is_local_newest_first_and_filters_before_limiting(self) -> None:
        for index in range(1, 25):
            spec = replace(self.spec, id=f"{index:032x}", box="box-b", repo="other")
            self.database.accept(spec, self.record.digest, "LOCAL_PENDING")
        with patch.object(config, "load", side_effect=AssertionError("No configuration needed")), \
                patch.object(runner, "run", side_effect=AssertionError("No shell or network")):
            code, output = self.command("tasks", "--json")
            self.assertEqual(code, 0)
            records = json.loads(output)
            self.assertEqual(len(records), 20)
            self.assertEqual(records[0]["id"], f"{24:032x}")
            self.assertEqual(json.loads(self.command("tasks", "--repo", ".", "--json")[1]), [])
            code, output = self.command("tasks", "--box", "box-a", "--repo", "demo",
                                        "--state", "LOCAL_PENDING", "--limit", "1", "--json")
        self.assertEqual(code, 0)
        row = json.loads(output)[0]
        self.assertEqual(row["id"], KEY)
        self.assertEqual(row["head"], self.spec.head)
        self.assertEqual(row["command"], list(self.spec.command))
        self.assertEqual(row["payload_hash"], self.record.digest)
        self.assertIsInstance(row["submitted_at"], float)
        self.assertEqual(self.command("tasks", "--limit", "0")[0], 1)
        self.assertEqual(self.command("tasks", "--state", "invalid")[0], 1)

    def test_inventory_table_truncates_only_display_and_empty_json_is_a_list(self) -> None:
        code, output = self.command("tasks")
        self.assertEqual(code, 0)
        self.assertIn("ID BOX REPO HEAD STATE SUBMITTED COMMAND", output)
        self.assertIn(self.spec.head[:12], output)
        self.assertIn("...", output)
        self.assertNotIn("x" * 100, output)
        self.assertEqual(json.loads(self.command("tasks", "--repo", "absent", "--json")[1]), [])

    def test_rebind_keeps_frozen_payload_and_records_old_box_with_new_spec_digest(self) -> None:
        self.database.bind(KEY, "identity", "boot-a")
        with patch.object(task_admin.ensure, "components", return_value={"user": "new"}):
            rebound = task_admin.rebind(self.database, KEY, self.other)
        self.assertEqual(rebound.spec.box, "box-b")
        self.assertEqual(rebound.spec.user, "worker")
        self.assertEqual(rebound.spec.min_free_kib, 4 * 1024 ** 2)
        self.assertEqual(rebound.spec.target_cap_bytes, 9 * 1024 ** 3)
        self.assertEqual(rebound.spec.jobs, self.spec.jobs)
        self.assertEqual(rebound.spec.cache_ttl, self.spec.cache_ttl)
        self.assertNotEqual(rebound.spec_digest, self.record.spec_digest)
        self.assertEqual(rebound.previous_boxes, ("box-a",))
        self.assertEqual(rebound.binding, "")
        self.assertEqual(rebound.generation, "")
        self.assertEqual(rebound.digest, self.record.digest)
        self.assertEqual(snapshot.task_directory(KEY).joinpath("payload.tar.gz").read_bytes(),
                         b"immutable fixture")

    def test_discard_is_terminal_idempotent_retains_payload_and_never_connects(self) -> None:
        self.assertEqual(self.command("task-discard", KEY)[0], 0)
        self.assertEqual(self.command("task-discard", KEY)[0], 0)
        with patch.object(client, "remote_for", side_effect=AssertionError("Never connect")):
            self.assertEqual(self.command("resume", KEY)[0], 1)
            self.assertEqual(self.command("task", KEY, "--wait")[0], 0)
        self.assertEqual(self.database.get(KEY).state, "DISCARDED")
        self.assertTrue((snapshot.task_directory(KEY) / "payload.tar.gz").is_file())
        with self.assertRaises(ValueError):
            self.database.observed(KEY, "QUEUED", None, "")

    def test_mutations_refuse_every_nonpending_state_and_ever_received_receipt(self) -> None:
        for state in STATES:
            if state in ("LOCAL_PENDING", "DISCARDED"):
                continue
            self.database.update(KEY, state=state)
            with self.subTest(state=state), self.assertRaises(ValueError):
                task_admin.rebind(self.database, KEY, self.other)
            with self.subTest(state=state), self.assertRaises(ValueError):
                task_admin.discard(self.database, KEY)
        self.database.observed(KEY, "QUEUED", None, "")
        self.database.update(KEY, state="LOCAL_PENDING")
        with self.assertRaises(ValueError):
            task_admin.discard(self.database, KEY)
        with self.assertRaises(ValueError):
            task_admin.rebind(self.database, KEY, self.other)

    def test_upload_attempt_refuses_mutation_even_after_missing_observation(self) -> None:
        record = self.database.bind(KEY, "identity", "boot-a")
        self.database.begin_delivery(record)
        self.database.observed(KEY, "LOCAL_PENDING", None, "")
        self.assertTrue(self.database.get(KEY).delivery_attempted)
        with self.assertRaisesRegex(ValueError, "unknown"):
            task_admin.rebind(self.database, KEY, self.other)
        with self.assertRaisesRegex(ValueError, "unknown"):
            task_admin.discard(self.database, KEY)

    def test_mutation_wins_before_upload_and_fences_stale_resume(self) -> None:
        for operation in ("rebind", "discard"):
            self.database.update(KEY, state="LOCAL_PENDING")
            record = self.database.bind(KEY, "identity", "boot-a")
            with self.subTest(operation=operation), concurrent.futures.ThreadPoolExecutor() as pool:
                if operation == "rebind":
                    pool.submit(task_admin.rebind, self.database, KEY, self.other).result(timeout=5)
                else:
                    pool.submit(task_admin.discard, self.database, KEY).result(timeout=5)
                with self.assertRaisesRegex(ValueError, "delivery refused"):
                    pool.submit(self.database.begin_delivery, record).result(timeout=5)

    def test_upload_wins_under_transaction_and_concurrent_mutations_refuse(self) -> None:
        entered, release = threading.Event(), threading.Event()
        record = self.database.bind(KEY, "identity", "boot-a")
        transaction = self.database.transaction
        @contextlib.contextmanager
        def held_transaction() -> Iterator[sqlite3.Connection]:
            with transaction() as connection:
                yield connection
                entered.set()
                self.assertTrue(release.wait(5))
        with patch.object(self.database, "transaction", held_transaction), \
                concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            uploading = pool.submit(self.database.begin_delivery, record)
            self.assertTrue(entered.wait(5))
            rebinding = pool.submit(task_admin.rebind, self.database, KEY, self.other)
            discarding = pool.submit(task_admin.discard, self.database, KEY)
            release.set()
            uploading.result(timeout=5)
            for result in (rebinding, discarding):
                with self.assertRaisesRegex(ValueError, "unknown"):
                    result.result(timeout=5)
        self.assertEqual(self.database.get(KEY).spec, record.spec)


if __name__ == "__main__":
    unittest.main()
