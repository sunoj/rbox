# Hermetic completion receiver and sender tests for authentication, durable chunks and lost ACKs.
# Exercises files and SQLite directly; HTTP is mocked and no server or remote process is started.
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from rbox.results import outbox, protocol
from rbox.results.inbox import Inbox, Unauthorized
from rbox.tasks.files import durable_write
from rbox.tasks.model import Record, Spec
from rbox.tasks.store import Store

KEY = "a" * 32
TOKEN = "0" * 64


class ResultTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.inbox = Inbox(self.root / "local")
        spec = Spec(KEY, "box-a", "builder", "demo", "b" * 40, ("true",), (), 1, "c" * 64, 0, 1)
        self.record = self.inbox.database.accept(spec, "d" * 64, "LOCAL_PENDING")
        self.inbox.database.update(KEY, state="RUNNING", binding="original")
        self.directory = self.root / "local/objects" / KEY
        self.descriptor = json.dumps({"url": "http://127.0.0.1:8768/rbox-results", "secret": TOKEN}).encode()
        durable_write(self.directory / "callback.json", self.descriptor)
        self.remote = Record(spec, "d" * 64, "FAILED", command_exit=7)

    def body(self, data: bytes, offset: int = 0, chunk: bytes | None = None) -> bytes:
        manifest = {"receipt": self.remote.receipt(), "log_size": len(data),
                    "log_hash": hashlib.sha256(data).hexdigest()}
        return protocol.encode(manifest, offset, data if chunk is None else chunk)

    def accept(self, data: bytes) -> dict[str, object]:
        record = self.inbox.authenticate(KEY, "Bearer " + TOKEN)
        return self.inbox.accept(record, data)

    def test_wrong_capability_and_unbound_task_cannot_update_a_result(self) -> None:
        with self.assertRaises(Unauthorized):
            self.inbox.authenticate(KEY, "Bearer invalid")
        self.inbox.database.update(KEY, binding="")
        with self.assertRaises(Unauthorized):
            self.inbox.authenticate(KEY, "Bearer " + TOKEN)
        self.assertEqual(self.inbox.database.get(KEY).state, "RUNNING")

    def test_wrong_frozen_source_and_nonterminal_receipts_are_rejected(self) -> None:
        for change in ({"head": "e" * 40}, {"payload_hash": "e" * 64},
                       {"box": "box-b"}, {"state": "RUNNING", "command_exit": None}):
            body = json.loads(self.body(b"log\n"))
            body["receipt"].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.accept(json.dumps(body).encode())
        self.assertEqual(self.inbox.database.get(KEY).state, "RUNNING")

    def test_missing_prefix_and_duplicate_chunk_preserve_the_exact_log(self) -> None:
        data = b"x" * protocol.CHUNK + b"tail\n"
        tail = self.body(data, protocol.CHUNK, b"tail\n")
        self.assertEqual(self.accept(tail)["offset"], 0)
        self.assertEqual(self.inbox.database.get(KEY).state, "RUNNING")
        first = self.body(data, 0, data[:protocol.CHUNK])
        self.assertFalse(self.accept(first)["complete"])
        self.assertFalse(self.accept(first)["complete"])
        self.assertTrue(self.accept(tail)["complete"])
        self.assertTrue(self.accept(tail)["complete"])
        self.assertEqual((self.directory / "collected.log").read_bytes(), data)
        self.assertEqual(self.inbox.database.get(KEY).command_exit, 7)

    def test_log_digest_failure_never_confirms_completion(self) -> None:
        body = json.loads(self.body(b"log\n"))
        body["log_hash"] = "e" * 64
        with self.assertRaisesRegex(ValueError, "digest mismatch"):
            self.accept(json.dumps(body).encode())
        self.assertEqual(self.inbox.database.get(KEY).state, "RUNNING")

    def test_conflicting_completed_result_cannot_replace_the_original(self) -> None:
        self.accept(self.body(b"log\n"))
        body = json.loads(self.body(b"log\n"))
        body["receipt"].update(state="SUCCEEDED", command_exit=0)
        with self.assertRaisesRegex(ValueError, "Conflicting original completion"):
            self.accept(json.dumps(body).encode())
        self.assertEqual(self.inbox.database.get(KEY).command_exit, 7)

    def test_lost_durable_ack_retries_delivery_without_duplicating_bytes(self) -> None:
        remote = self.root / "remote"
        durable_write(remote / "callback.json", self.descriptor)
        durable_write(remote / "log", b"log\n")
        calls: list[bool] = []

        def post(callback: protocol.Callback, key: str, body: bytes) -> dict[str, object]:
            receipt = self.accept(body)
            if not calls:
                calls.append(True)
                raise OSError("Synthetic lost ACK")
            return receipt

        with patch.object(outbox, "request", side_effect=post), \
                patch.object(outbox.time, "time", return_value=0):
            outbox.deliver(remote, self.remote, 0)
            self.assertEqual(self.inbox.database.get(KEY).state, "FAILED")
            self.assertFalse(json.loads((remote / "result-delivery.json").read_text())["acked"])
            outbox.deliver(remote, self.remote, 100)
        self.assertTrue(json.loads((remote / "result-delivery.json").read_text())["acked"])
        self.assertEqual((self.directory / "collected.log").read_bytes(), b"log\n")

    def test_failed_delivery_backoff_survives_restart_and_does_not_call_early(self) -> None:
        remote = self.root / "remote"
        durable_write(remote / "callback.json", self.descriptor)
        durable_write(remote / "log", b"log\n")
        with patch.object(outbox, "request", side_effect=OSError()) as send:
            outbox.deliver(remote, self.remote, 0)
            control = json.loads((remote / "result-delivery.json").read_text())
            self.assertGreater(control["next_attempt"], 0)
            self.assertEqual(control["offset"], 0)
            outbox.deliver(remote, self.remote, 0)
        self.assertEqual(send.call_count, 1)

    def preparing(self) -> Store:
        database = Store(self.root / "remote/tasks.sqlite")
        with patch("rbox.tasks.store.boot_id", return_value="boot-a"):
            database.accept(self.remote.spec, self.remote.digest, "QUEUED", "boot-a")
        database.transition(KEY, "", ("QUEUED",), "PREPARING", token="original")
        return database

    def test_startup_publication_delivers_final_log_even_after_a_lost_ack(self) -> None:
        database = self.preparing()
        remote = database.path.parent / "objects" / KEY
        durable_write(remote / "callback.json", self.descriptor)
        durable_write(remote / "log", b"original\n")
        transition = database.transition
        deliveries: list[bytes] = []

        def interleave(*args: object, **kwargs: object) -> bool:
            changed = transition(*args, **kwargs)
            outbox.deliver(remote, database.get(KEY), 0)
            return changed

        def post(callback: protocol.Callback, key: str, body: bytes) -> dict[str, object]:
            response = self.accept(body)
            deliveries.append(body)
            if len(deliveries) == 1:
                raise OSError("Synthetic lost ACK")
            return response

        with patch.object(database, "transition", side_effect=interleave), \
                patch.object(outbox, "request", side_effect=post), \
                patch.object(outbox.time, "time", return_value=0):
            database.not_started(KEY, "original", "startup failure")
            for now in (100, 200, 300):
                outbox.deliver(remote, database.get(KEY), now)
        self.assertEqual(len(deliveries), 2)
        self.assertTrue(json.loads((remote / "result-delivery.json").read_text())["acked"])
        self.assertEqual((self.directory / "collected.log").read_bytes(), b"original\nstartup failure\n")
        self.assertEqual(self.inbox.database.get(KEY).state, "NOT_STARTED")
        self.assertIsNone(self.inbox.database.get(KEY).command_exit)

    def test_failure_before_any_log_exists_creates_a_deliverable_completion(self) -> None:
        database = self.preparing()
        remote = database.path.parent / "objects" / KEY
        self.assertFalse(remote.exists())
        database.not_started(KEY, "original", "preparation failed")
        self.assertEqual(database.get(KEY).state, "NOT_STARTED")
        self.assertEqual((remote / "log").read_bytes(), b"preparation failed\n")
        durable_write(remote / "callback.json", self.descriptor)
        with patch.object(outbox, "request", side_effect=lambda callback, key, body: self.accept(body)):
            outbox.deliver(remote, database.get(KEY), 0)
        self.assertTrue(json.loads((remote / "result-delivery.json").read_text())["acked"])
        self.assertEqual((self.directory / "collected.log").read_bytes(), b"preparation failed\n")

    def test_no_callback_credentials_are_forwarded_to_external_http_endpoints(self) -> None:
        for url in ("http://example.test:80/rbox-results", "https://example.test:443/rbox-results",
                    "https://secret@node.example.ts.net:9443/rbox-results"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                protocol.endpoint(url)


if __name__ == "__main__":
    unittest.main()
