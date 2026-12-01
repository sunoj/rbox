# Hermetic interrupted-delivery regressions through the real client, partial files and journal.
# Fake transport drops a chunk or its acknowledgement; no box or worker execution occurs.
import io
import json
import shlex
import unittest
import tempfile
from unittest.mock import Mock, patch

from rbox import runner
from rbox.delivery import upload
from rbox.tasks import client, receive, snapshot
from rbox.tasks.files import digest, durable_write
from rbox.tasks.model import Spec
import test_core

KEY = "a" * 32


class DeliveryTests(unittest.TestCase):
    def setUp(self) -> None:
        test_core.CoreTests.setUp(self)
        self.package = snapshot.task_directory(KEY) / "payload.tar.gz"
        durable_write(self.package, b"01234567" * 4)
        spec = Spec(KEY, "box-a", "builder", "demo", "b" * 40, ("true",), (), 1, "c" * 64, 0, 1)
        self.record = snapshot.journal().accept(spec, digest(self.package), "LOCAL_PENDING")
        self.inbox = self.root / "box/.rbox/inbox"
        self.remote = Mock()
        self.remote.peer = self.peers[0]
        self.remote.execute.side_effect = self.execute
        self.remote.transfer.side_effect = AssertionError("Full payload transfer used instead of chunks")
        self.offsets: list[int] = []
        self.accepts = 0
        self.drop_chunk = True
        self.lose_ack = False

    def execute(self, command: str, *, data: bytes | None = None,
                timeout: float = runner.REMOTE_TIMEOUT) -> runner.Result:
        if command == "cat /proc/sys/kernel/random/boot_id":
            return runner.Result(0, b"boot-a\n")
        if command == 'cat "$HOME/.rbox/stamp" 2>/dev/null || true':
            return runner.Result(0, self.record.spec.stamp.encode())
        operation, key, expected, *arguments = shlex.split(command)[3:]
        size = self.package.stat().st_size
        if operation == "inspect":
            raw = {"id": key, "state": "MISSING"}
        elif operation == "offset":
            raw = receive.upload_offset(self.inbox, key, expected, size)
        elif operation == "chunk":
            offset, length = map(int, arguments[1:])
            self.offsets.append(offset)
            self.assertEqual(timeout, upload.CHUNK_TIMEOUT)
            assert data is not None
            drop = offset == 16 and self.drop_chunk
            delivered = data[:4] if drop and not self.lose_ack else data
            with tempfile.TemporaryFile() as incoming:
                incoming.write(delivered)
                incoming.seek(0)
                with patch.object(receive.sys, "stdin", incoming):
                    try:
                        raw = receive.append_chunk(self.inbox, key, expected, size, offset, length)
                    except ValueError:
                        if not drop:
                            raise
            if drop:
                self.drop_chunk = False
                raise ConnectionResetError("Connection reset by peer")
        else:
            self.assertEqual(operation, "accept")
            self.accepts += 1
            raw = self.record.receipt()
            raw["state"] = "QUEUED"
        return runner.Result(0, json.dumps(raw).encode())

    def resumed(self, lost_ack: bool) -> None:
        self.lose_ack = lost_ack
        output = io.StringIO()
        with patch.object(client, "remote_for", return_value=self.remote), \
                patch.object(upload, "CHUNK_SIZE", 8), \
                patch.object(upload, "transport", return_value="relay (DERP sin)"), \
                patch("sys.stderr", output):
            with self.assertRaises(ConnectionResetError):
                client.resume(KEY)
            self.assertEqual(snapshot.journal().get(KEY).state, "LOCAL_PENDING")
            self.assertEqual(self.accepts, 0)
            receipt = client.resume(KEY)
        self.assertEqual(receipt["state"], "QUEUED")
        self.assertEqual(self.offsets, [0, 8, 16, 24] if lost_ack else [0, 8, 16, 16, 24])
        self.assertEqual(self.accepts, 1)
        self.remote.transfer.assert_not_called()
        with receive.partial(self.inbox, KEY, self.record.digest, 32) as package:
            self.assertEqual(package.read_bytes(), self.package.read_bytes())
        self.assertIn(f"resume: {24 if lost_ack else 16} / 32 bytes via relay (DERP sin)", output.getvalue())
        self.assertIn("resume: 32 / 32 bytes", output.getvalue())

    def test_interrupted_chunk_resumes_from_box_offset(self) -> None:
        self.resumed(False)

    def test_lost_chunk_ack_resumes_after_fsynced_chunk(self) -> None:
        self.resumed(True)

    def test_offset_mismatch_refused_without_changing_partial(self) -> None:
        with receive.partial(self.inbox, KEY, self.record.digest, 32) as package:
            package.write_bytes(b"01234567")
        with self.assertRaisesRegex(ValueError, "offset mismatch"):
            receive.append_chunk(self.inbox, KEY, self.record.digest, 32, 0, 8)
        self.assertEqual(receive.upload_offset(self.inbox, KEY, self.record.digest, 32), {"offset": 8})

    def test_digest_mismatch_discards_partial_before_publication(self) -> None:
        with receive.partial(self.inbox, KEY, self.record.digest, 32) as package:
            package.write_bytes(b"x" * 32)
        with self.assertRaisesRegex(ValueError, "digest or size mismatch"):
            receive.accept(self.inbox, KEY, self.record.digest, 32, "boot-a")
        self.assertFalse(package.exists())
        self.assertFalse((self.inbox / "tasks.sqlite").exists())
        self.assertEqual(receive.upload_offset(self.inbox, KEY, self.record.digest, 32), {"offset": 0})

    def test_oversized_payload_and_chunks_refused(self) -> None:
        with self.assertRaisesRegex(ValueError, "storage limit"):
            receive.upload_offset(self.inbox, KEY, self.record.digest, receive.MAX_PAYLOAD + 1)
        for offset, length in ((0, receive.CHUNK_SIZE + 1), (31, 2), (-1, 1)):
            with self.assertRaisesRegex(ValueError, "storage limit"):
                receive.append_chunk(self.inbox, KEY, self.record.digest, 32, offset, length)
        self.assertFalse(self.inbox.parent.exists())

    def test_progress_omits_unavailable_transport(self) -> None:
        with patch.object(upload, "transport", return_value=""), \
                patch("sys.stderr", new=io.StringIO()) as out:
            upload.progress(self.remote, 16, 32)
        self.assertEqual(out.getvalue(), "resume: 16 / 32 bytes; unknown rate; ETA unknown\n")

    def test_acceptance_racing_offset_or_chunk_uses_existing_receipt(self) -> None:
        receipt = self.record.receipt()
        receipt["state"] = "QUEUED"
        accepted = runner.Result(0, json.dumps(receipt).encode())
        missing = runner.Result(0, json.dumps({"id": KEY, "state": "MISSING"}).encode())
        for chunk in (False, True):
            # Each race starts from an independent, unaccepted local record.
            with snapshot.journal().transaction() as connection:
                connection.execute("UPDATE tasks SET state='LOCAL_PENDING', receipt_received=0 WHERE id=?",
                                   (KEY,))
            responses = [runner.Result(0, b"boot-a\n"), missing,
                         runner.Result(0, self.record.spec.stamp.encode())]
            if chunk:
                responses.append(runner.Result(0, b'{"offset": 0}'))
            responses.append(accepted)
            self.remote.execute.side_effect = responses
            with patch.object(client, "remote_for", return_value=self.remote), \
                    patch.object(upload, "transport", return_value=""), \
                    patch("sys.stderr", new=io.StringIO()):
                self.assertEqual(client.resume(KEY)["state"], "QUEUED")
            operations = [shlex.split(call.args[0])[3] for call in self.remote.execute.call_args_list
                          if call.args[0].startswith("python3 -c")]
            self.assertEqual(operations, ["inspect", "offset", "chunk"] if chunk else
                             ["inspect", "offset"])
            self.remote.execute.reset_mock()


if __name__ == "__main__":
    unittest.main()
