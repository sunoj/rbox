# Hermetic resume/receiver integration tests for rebound specs and uncertain delivery.
# Exercises real SQLite and archives with substituted remote transport and no worker processes.
import base64
import concurrent.futures
import io
import json
import sqlite3
import shlex
import tarfile
import threading
import unittest
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, patch

from rbox import config, runner, task_admin
from rbox.remote import Remote
from rbox.state import State
from rbox.tasks import client, receive, snapshot
from rbox.tasks.files import digest, durable_write
from rbox.tasks.model import Spec
import test_core

KEY = "a" * 32


class TaskRebindTests(unittest.TestCase):
    def setUp(self) -> None:
        test_core.CoreTests.setUp(self)
        self.spec = Spec(KEY, "box-a", "builder", "demo", "b" * 40, ("true",), (), 1, "c" * 64, 0, 1)
        self.package = snapshot.task_directory(KEY) / "payload.tar.gz"
        durable_write(self.package, b"frozen fixture")
        self.database = snapshot.journal()
        self.record = self.database.accept(self.spec, digest(self.package), "LOCAL_PENDING")
        self.other = replace(self.box, name=config.BoxName("box-b"))
        self.remote = Mock(spec=Remote)
        self.remote.box = self.box
        self.remote.state = State(self.box.name)
        self.remote.peer = self.peers[1]
        self.accept = Mock()
        self.remote.execute.side_effect = self.execute
        upload = patch("rbox.delivery.upload.upload", return_value=None)
        upload.start()
        self.addCleanup(upload.stop)

    def execute(self, command: str, **kwargs: object) -> runner.Result:
        if command == "cat /proc/sys/kernel/random/boot_id":
            self.frozen_stamp = self.database.get(KEY).spec.stamp
            return runner.Result(0, b"boot-b")
        if command == 'cat "$HOME/.rbox/stamp" 2>/dev/null || true':
            return runner.Result(0, self.frozen_stamp.encode())
        if shlex.split(command)[3] == "inspect":
            return runner.Result(0, json.dumps({"id": KEY, "state": "MISSING"}).encode())
        self.assertEqual(shlex.split(command)[3], "accept")
        return self.accept(command, **kwargs)

    def test_resume_rebind_sends_new_spec_separately_and_uses_unchanged_archive(self) -> None:
        def accepted(*args: object, **kwargs: object) -> runner.Result:
            record = self.database.get(KEY)
            self.assertTrue(record.delivery_attempted)
            import shlex
            envelope = json.loads(base64.b64decode(shlex.split(str(args[0]))[-1]))
            self.assertEqual(envelope["spec_digest"], record.spec_digest)
            self.assertEqual(Spec.decode(envelope["spec"]), record.spec)
            self.assertEqual(record.digest, self.record.digest)
            receipt = record.receipt() | {"state": "QUEUED"}
            return runner.Result(0, json.dumps(receipt).encode())
        self.accept.side_effect = accepted
        with patch.object(client, "load", return_value=[self.other]), \
                patch.object(client, "remote_for", return_value=self.remote):
            receipt = client.resume(KEY, "box-b")
        self.assertEqual(receipt["box"], "box-b")
        self.assertTrue(self.database.get(KEY).receipt_received)
        self.assertEqual(self.package.read_bytes(), b"frozen fixture")
        with self.assertRaises(ValueError):
            task_admin.discard(self.database, KEY)

    def test_lost_upload_response_refuses_rebind_and_discard_after_reopen(self) -> None:
        self.accept.side_effect = runner.CommandTimeout("ssh", 1, runner.Result(-9))
        with patch.object(client, "remote_for", return_value=self.remote):
            with self.assertRaises(runner.CommandTimeout):
                client.resume(KEY)
        with self.assertRaisesRegex(ValueError, "unknown"):
            task_admin.rebind(snapshot.journal(), KEY, self.other)
        with self.assertRaisesRegex(ValueError, "unknown"):
            task_admin.discard(snapshot.journal(), KEY)
        self.assertEqual(self.database.get(KEY).state, "LOCAL_PENDING")

    def test_offline_before_upload_still_allows_rebind(self) -> None:
        self.remote.execute.side_effect = RuntimeError("box-a: offline")
        with patch.object(client, "remote_for", return_value=self.remote):
            with self.assertRaises(RuntimeError):
                client.resume(KEY)
        rebound = task_admin.rebind(self.database, KEY, self.other)
        self.assertEqual(rebound.spec.box, "box-b")
        self.assertFalse(rebound.delivery_attempted)

    def test_resume_current_box_after_attempt_uses_original_delivery_path(self) -> None:
        record = self.database.bind(KEY, json.dumps(self.remote.peer.identity), "boot-b")
        self.database.begin_delivery(record)
        self.accept.return_value = runner.Result(
            0, json.dumps(record.receipt() | {"state": "QUEUED"}).encode())
        with patch.object(client, "load", return_value=[self.box]), \
                patch.object(client, "remote_for", return_value=self.remote), \
                patch.object(task_admin.ensure, "components", side_effect=AssertionError("No rebind")):
            self.assertEqual(client.resume(KEY, "box-a")["state"], "QUEUED")
        self.accept.assert_called_once()

    def test_concurrent_mutations_refuse_while_resume_upload_is_in_flight(self) -> None:
        entered, release = threading.Event(), threading.Event()
        def transfer(*args: object, **kwargs: object) -> runner.Result:
            entered.set()
            self.assertTrue(release.wait(5))
            return runner.Result(0, json.dumps(self.record.receipt() | {"state": "QUEUED"}).encode())
        self.accept.side_effect = transfer
        with patch.object(client, "remote_for", return_value=self.remote), \
                concurrent.futures.ThreadPoolExecutor() as pool:
            pending = pool.submit(client.resume, KEY)
            self.assertTrue(entered.wait(5))
            for mutation in (lambda: task_admin.rebind(self.database, KEY, self.other),
                             lambda: task_admin.discard(self.database, KEY)):
                with self.assertRaisesRegex(ValueError, "unknown"):
                    mutation()
            release.set()
            self.assertEqual(pending.result(timeout=5)["state"], "QUEUED")

    def test_concurrent_receipt_after_missing_query_does_not_fail_or_reupload(self) -> None:
        def inspection(*args: object, **kwargs: object) -> dict[str, object]:
            self.database.observed(KEY, "QUEUED", None, "")
            return {"id": KEY, "state": "MISSING"}
        with patch.object(client, "remote_for", return_value=self.remote), \
                patch.object(client, "query", side_effect=inspection):
            self.assertEqual(client.resume(KEY)["state"], "QUEUED")
        self.accept.assert_not_called()

    def test_concurrent_mutation_after_inspection_prevents_resume_upload(self) -> None:
        for operation in ("discard", "rebind"):
            with self.subTest(operation=operation):
                self.database.update(KEY, state="LOCAL_PENDING", binding="", generation="")
                entered, release = threading.Event(), threading.Event()
                def inspection(*args: object, **kwargs: object) -> dict[str, object]:
                    entered.set()
                    self.assertTrue(release.wait(5))
                    return {"id": KEY, "state": "MISSING"}
                self.remote.execute.side_effect = self.execute
                with patch.object(client, "remote_for", return_value=self.remote), \
                        patch.object(client, "query", side_effect=inspection), \
                        concurrent.futures.ThreadPoolExecutor() as pool:
                    pending = pool.submit(client.resume, KEY)
                    self.assertTrue(entered.wait(5))
                    if operation == "discard":
                        task_admin.discard(self.database, KEY)
                    else:
                        task_admin.rebind(self.database, KEY, self.other)
                    release.set()
                    message = ("Discarded task cannot receive remote observations" if operation == "discard"
                               else "delivery refused")
                    with self.assertRaisesRegex(ValueError, message):
                        pending.result(timeout=5)
                self.accept.assert_not_called()

    def test_legacy_binding_migration_conservatively_refuses_mutation(self) -> None:
        self.database.bind(KEY, "identity", "boot-a")
        with closing(sqlite3.connect(self.database.path)) as connection, connection:
            for column in ("submitted_at", "delivery_attempted", "receipt_received",
                           "previous_boxes", "components"):
                connection.execute(f"ALTER TABLE tasks DROP COLUMN {column}")
        migrated = snapshot.journal()
        self.assertIsNone(migrated.get(KEY).submitted_at)
        with self.assertRaisesRegex(ValueError, "unknown"):
            task_admin.discard(migrated, KEY)

    def envelope(self, spec: Spec, components: dict[str, str]) -> str:
        import hashlib
        return base64.b64encode(json.dumps({"spec": spec.encode(), "components": components,
                    "spec_digest": hashlib.sha256(spec.encode().encode()).hexdigest()}).encode()).decode()

    def test_receiver_verifies_and_persists_effective_spec_with_original_payload_hash(self) -> None:
        rebound = task_admin.rebind(self.database, KEY, self.other)
        with tarfile.open(self.package, "w:gz") as archive:
            for name, data in (("spec.json", self.spec.encode().encode()),
                               ("runtime/stamp-components.json", b"{}")):
                member = tarfile.TarInfo(name)
                member.size = len(data)
                archive.addfile(member, io.BytesIO(data))
        payload_hash = digest(self.package)
        root = self.root / "remote/.rbox/inbox"
        root.parent.mkdir(parents=True)
        envelope = self.envelope(rebound.spec, rebound.components or {})
        with receive.partial(root, KEY, payload_hash, self.package.stat().st_size) as partial:
            partial.write_bytes(self.package.read_bytes())
        stream = SimpleNamespace(buffer=io.BytesIO(self.package.read_bytes()))
        with patch.object(receive.sys, "stdin", stream), \
                patch.object(receive, "imports"), patch.object(receive, "kick"), \
                patch("rbox.tasks.files.boot_id", return_value="boot-b"), \
                patch.object(receive.shutil, "disk_usage", return_value=SimpleNamespace(free=10 ** 15)), \
                patch.object(receive, "check_stamp") as stamp:
            receipt = receive.accept(root, KEY, payload_hash, self.package.stat().st_size, "boot-b", envelope)
        self.assertEqual(receipt["payload_hash"], payload_hash)
        self.assertEqual(receipt["spec_digest"], rebound.spec_digest)
        self.assertEqual(Spec.decode((root / "objects" / KEY / "spec.json").read_bytes()), rebound.spec)
        stamp.assert_called_once_with(rebound.spec.stamp, rebound.components, root.parent.parent, "box-b")
        with patch.object(receive, "kick"):
            self.assertEqual(receive.inspect(root, KEY, payload_hash, 0)["spec_digest"], rebound.spec_digest)

    def test_receiver_refuses_changed_frozen_command_and_inconsistent_stamp(self) -> None:
        staging = self.root / "staging"
        durable_write(staging / "spec.json", self.spec.encode().encode())
        changed = replace(self.spec, command=("false",))
        with self.assertRaisesRegex(ValueError, "frozen task inputs"):
            receive.effective_spec(staging, self.envelope(changed, {}))
        with self.assertRaisesRegex(ValueError, "stamp mismatch"):
            receive.effective_spec(staging, self.envelope(self.spec, {}))
        raw = {"spec": self.spec.encode(), "components": {}, "spec_digest": "d" * 64}
        with self.assertRaisesRegex(ValueError, "digest mismatch"):
            receive.effective_spec(staging, base64.b64encode(json.dumps(raw).encode()).decode())


if __name__ == "__main__":
    unittest.main()
