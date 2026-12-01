# Integration regressions for fenced chunk uploads and shipped rebound acceptance.
# Uses real SQLite, receiver subprocesses and legacy payloads with substituted transport.
import fcntl
import io
import json
import shlex
import sys
import tarfile
import unittest
from dataclasses import replace
from unittest.mock import Mock, patch

import test_stamp_tasks
import test_task_delivery
from rbox import config, ensure, runner, task_admin
from rbox.delivery import upload
from rbox.tasks import client, snapshot
from rbox.tasks.files import digest, durable_write
from rbox.tasks.model import Spec
from rbox.tasks.store import Store


class FencedDeliveryTests(unittest.TestCase):
    setUp = test_task_delivery.DeliveryTests.setUp

    def test_stamp_refusal_precedes_fence_and_keeps_task_mutable(self) -> None:
        self.remote.box = self.box
        def execute(command: str, **kwargs: object) -> runner.Result:
            if command == 'cat "$HOME/.rbox/stamp" 2>/dev/null || true':
                return runner.Result(0, b"d" * 64)
            return self.execute(command, **kwargs)
        self.remote.execute.side_effect = execute
        with patch.object(client, "remote_for", return_value=self.remote), \
                patch.object(ensure, "stamp", return_value="e" * 64), \
                patch.object(ensure, "require") as require:
            with self.assertRaisesRegex(RuntimeError, "was frozen under stamp"):
                client.resume(self.record.spec.id)
        require.assert_not_called()
        self.assertFalse(snapshot.journal().get(self.record.spec.id).delivery_attempted)
        self.assertEqual(self.offsets, [])
        self.remote.transfer.assert_not_called()
        self.assertEqual(task_admin.discard(snapshot.journal(), self.record.spec.id).state, "DISCARDED")

    def execute(self, command: str, **kwargs: object) -> runner.Result:
        if command.startswith("python3 -c"):
            operation = shlex.split(command)[3]
            if operation in ("offset", "chunk"):
                database = Store(snapshot.journal().path)
                self.assertTrue(database.get(self.record.spec.id).delivery_attempted)
                with database.transaction() as connection:
                    self.assertEqual(connection.execute("PRAGMA synchronous").fetchone()[0], 3)
                with (self.package.parent / "delivery.lock").open("a") as lock:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return test_task_delivery.DeliveryTests.execute(self, command, **kwargs)

    def test_durable_fence_and_local_lock_precede_offset_and_every_chunk(self) -> None:
        self.drop_chunk = False
        with patch.object(client, "remote_for", return_value=self.remote), \
                patch.object(upload, "CHUNK_SIZE", 8), \
                patch.object(upload, "transport", return_value=""), \
                patch("sys.stderr", new=io.StringIO()):
            self.assertEqual(client.resume(self.record.spec.id)["state"], "QUEUED")
        self.assertEqual(self.offsets, [0, 8, 16, 24])
        acceptance = shlex.split(self.remote.execute.call_args.args[0])
        self.assertEqual(acceptance[3], "accept")
        self.assertEqual(len(acceptance), 8)  # No overlay for an unrebound task.

    def test_receipt_winning_fence_returns_without_offset_or_chunk(self) -> None:
        def inspected(*args: object, **kwargs: object) -> dict[str, object]:
            snapshot.journal().observed(self.record.spec.id, "QUEUED", None, "")
            return {"id": self.record.spec.id, "state": "MISSING"}
        with patch.object(client, "remote_for", return_value=self.remote), \
                patch.object(client, "query", side_effect=inspected):
            self.assertEqual(client.resume(self.record.spec.id)["state"], "QUEUED")
        self.assertEqual([call.args[0] for call in self.remote.execute.call_args_list],
                         ["cat /proc/sys/kernel/random/boot_id",
                          'cat "$HOME/.rbox/stamp" 2>/dev/null || true'])
        self.assertEqual(self.offsets, [])

    def test_discarded_task_never_contacts_remote(self) -> None:
        task_admin.discard(snapshot.journal(), self.record.spec.id)
        with patch.object(client, "remote_for", side_effect=AssertionError("No delivery")):
            with self.assertRaisesRegex(ValueError, "Discarded"):
                client.resume(self.record.spec.id)
        self.remote.execute.assert_not_called()


class ShippedReboundTests(unittest.TestCase):
    setUp = test_stamp_tasks.StampTaskTests.setUp
    freeze = test_stamp_tasks.StampTaskTests.freeze

    def legacy_package(self, key: str, payload: bytes) -> None:
        output = io.BytesIO()
        with tarfile.open(fileobj=io.BytesIO(payload), mode="r:*") as source, \
                tarfile.open(fileobj=output, mode="w:gz") as target:
            for member in source:
                if not member.name.startswith("runtime/rbox/delivery/"):
                    target.addfile(member, source.extractfile(member))
        package = snapshot.task_directory(key) / "payload.tar.gz"
        (package.parent / "payload.tar").unlink()
        durable_write(package, output.getvalue())
        with snapshot.journal().transaction() as connection:
            connection.execute("UPDATE tasks SET digest=? WHERE id=?", (digest(package), key))

    def execute(self, command: str, *, data: bytes | None = None,
                timeout: float = runner.REMOTE_TIMEOUT) -> runner.Result:
        if command == "cat /proc/sys/kernel/random/boot_id":
            return runner.Result(0, b"boot-b")
        if command == 'cat "$HOME/.rbox/stamp" 2>/dev/null || true':
            return runner.Result(0, (self.root / ".rbox/stamp").read_bytes())
        argv = shlex.split(command)
        self.operations.append(argv[3])
        argv[0] = sys.executable
        argv.insert(1, "-I")
        argv[3] = argv[3].replace("from rbox.tasks.files import boot_id", 'boot_id = lambda: "boot-b"')
        argv[3] = argv[3].replace('\nif __name__ == "__main__":',
                                '\nkick = lambda *args: None\nif __name__ == "__main__":')
        return runner.run(argv, data=data, timeout=timeout)

    def test_rebound_chunk_upload_applies_overlay_in_shipped_receiver_without_delivery_runtime(self) -> None:
        key, payload = self.freeze()
        self.legacy_package(key, payload)
        before = snapshot.journal().get(key)
        other = replace(self.box, name=config.BoxName("box-b"), min_free_gib=0)
        remote = Mock()
        remote.peer = self.peers[1]
        remote.execute.side_effect = self.execute
        self.operations: list[str] = []
        root = self.root / ".rbox"
        root.mkdir()
        from rbox import ensure
        (root / "stamp").write_text(ensure.stamp(other))
        with patch.object(client, "load", return_value=[other]), \
                patch.object(client, "remote_for", return_value=remote), \
                patch.object(upload, "transport", return_value=""), \
                patch("sys.stderr", new=io.StringIO()):
            receipt = client.resume(key, "box-b")
        after = snapshot.journal().get(key)
        self.assertEqual(self.operations, ["inspect", "offset", "chunk", "accept"])
        self.assertEqual(receipt["state"], "QUEUED")
        self.assertEqual(receipt["spec_digest"], after.spec_digest)
        self.assertEqual(receipt["payload_hash"], before.digest)
        accepted = root / "inbox/objects" / key
        self.assertEqual(Spec.decode((accepted / "spec.json").read_bytes()), after.spec)
        self.assertEqual(json.loads((accepted / "runtime/stamp-components.json").read_bytes()),
                         after.components)
        self.assertFalse((accepted / "runtime/rbox/delivery").exists())


if __name__ == "__main__":
    unittest.main()
