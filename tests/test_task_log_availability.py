# Terminal log availability and byte-preserving CLI diagnostics.
# Exercises the real collector with substituted inspection and local receipt files.
import base64
import contextlib
import hashlib
import io
import json
import subprocess
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from rbox import cli, config, wake
from rbox.tasks import client, snapshot
from rbox.results import protocol
import test_task_client

KEY = test_task_client.KEY


class LogAvailabilityTests(unittest.TestCase):
    setUp = test_task_client.TaskClientTests.setUp

    def test_discarded_cli_has_no_log_and_never_wakes_or_connects(self) -> None:
        output, errors = io.TextIOWrapper(io.BytesIO()), io.StringIO()
        box = replace(self.box, wake=wake.Wake("https://example.invalid/wake", "fixture-token"))
        with patch.object(config, "load", return_value=[box]), \
                patch.object(wake, "wake") as wake_call, \
                patch.object(client, "remote_for") as remote, \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            self.assertEqual(cli.main(["task-discard", KEY]), 0)
            before = snapshot.journal().get(KEY)
            output.seek(0)
            output.truncate()
            code = cli.main(["task-log", KEY])
        output.flush()
        self.assertNotEqual(code, 0)
        self.assertEqual(output.buffer.getvalue(), b"")
        self.assertIn("log unavailable", errors.getvalue())
        self.assertNotIn("log complete", errors.getvalue())
        wake_call.assert_not_called()
        remote.assert_not_called()
        self.assertEqual(snapshot.journal().get(KEY), before)

    def test_terminal_summary_follows_payload_in_merged_subprocess_stream(self) -> None:
        script = """
from types import SimpleNamespace
from unittest.mock import patch
from rbox import task_logs
from rbox.tasks import client
with patch.object(client, 'collect', return_value=b'payload\\n'), patch.object(client, 'journal') as journal:
    journal.return_value.get.return_value = SimpleNamespace(state='FAILED', command_exit=1)
    raise SystemExit(task_logs.print_log('a' * 32))
"""
        result = subprocess.run([sys.executable, "-c", script], stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, check=False)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b"payload\nrbox: FAILED; exit code 1; log complete with 8 bytes\n")

    def run_log(self, data: bytes, **fields: object) -> tuple[int, bytes, str]:
        database = snapshot.journal()
        database.bind(KEY, json.dumps(self.peers[0].identity), "boot-a")
        database.update(KEY, state="FAILED", command_exit=1)
        raw = {**database.get(KEY).receipt(), "log": base64.b64encode(data).decode(),
               "offset": 0, "next_offset": len(data), "log_size": len(data), **fields}
        output, errors = io.TextIOWrapper(io.BytesIO()), io.StringIO()
        with patch.object(client, "remote_for"), \
                patch.object(client, "inspect_and_remember", return_value=(raw, raw)), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            code = cli.main(["task-log", KEY])
        output.flush()
        return code, output.buffer.getvalue(), errors.getvalue()

    def test_missing_remote_is_unavailable(self) -> None:
        code, data, error = self.run_log(b"", state="MISSING")
        self.assertNotEqual(code, 0)
        self.assertEqual(data, b"")
        self.assertIn("log unavailable", error)

    def test_missing_unreadable_and_truncated_are_unavailable(self) -> None:
        for fields in ({"log_error": "missing"}, {"log_error": "unreadable"}, {"log_size": 10}):
            with self.subTest(fields=fields):
                code, _, error = self.run_log(b"", **fields)
                self.assertNotEqual(code, 0)
                self.assertIn("log unavailable", error)

    def test_complete_empty_and_internal_only_logs_have_one_summary(self) -> None:
        for data in (b"", b"rbox: waiting for lock\n", b"diagnostic\n", b"\xff\x00"):
            with self.subTest(data=data):
                (snapshot.task_directory(KEY) / "collected.log").unlink(missing_ok=True)
                code, actual, error = self.run_log(data)
                self.assertEqual((code, actual), (0, data))
                self.assertEqual(error.count("log complete"), 1)
                self.assertIn(f"log complete with {len(data)} bytes", error)
                self.assertIn("FAILED", error)
                self.assertIn("exit code 1", error)
                if not data:
                    self.assertIn("empty", error)

    def test_missing_unreadable_truncated_and_corrupt_pushed_log_are_unavailable(self) -> None:
        database = snapshot.journal()
        database.update(KEY, state="FAILED", command_exit=1)
        directory = snapshot.task_directory(KEY)
        body = {"receipt": database.get(KEY).receipt(), "log_size": 4,
                "log_hash": hashlib.sha256(b"full").hexdigest()}
        (directory / "result-receipt.json").write_bytes(protocol.encode(body, 0, b"full"))
        path = directory / "collected.log"
        for content in (b"f", b"xxxx", None, "directory"):
            with self.subTest(content=content):
                path.unlink(missing_ok=True)
                if isinstance(content, bytes):
                    path.write_bytes(content)
                elif content == "directory":
                    path.mkdir()
                code, _, error = self.run_log(b"")
                self.assertNotEqual(code, 0)
                self.assertIn("log unavailable", error)
                if path.is_dir():
                    path.rmdir()

    def test_complete_empty_pushed_log_does_not_need_remote(self) -> None:
        database = snapshot.journal()
        database.update(KEY, state="FAILED", command_exit=1)
        directory = snapshot.task_directory(KEY)
        body = {"receipt": database.get(KEY).receipt(), "log_size": 0,
                "log_hash": hashlib.sha256(b"").hexdigest()}
        (directory / "result-receipt.json").write_bytes(protocol.encode(body, 0, b""))
        (directory / "collected.log").write_bytes(b"")
        code, data, error = self.run_log(b"", state="MISSING")
        self.assertEqual((code, data), (0, b""))
        self.assertIn("log complete with 0 bytes", error)
        self.assertIn("empty", error)

    def test_missing_during_multichunk_pull_preserves_prefix_but_fails(self) -> None:
        database = snapshot.journal()
        database.bind(KEY, json.dumps(self.peers[0].identity), "boot-a")
        database.update(KEY, state="FAILED", command_exit=1)
        data = b"x" * 65536
        raw = {**database.get(KEY).receipt(), "log": base64.b64encode(data).decode(),
               "offset": 0, "next_offset": len(data), "log_size": 70000}
        missing = {"id": KEY, "state": "MISSING"}
        output, errors = io.TextIOWrapper(io.BytesIO()), io.StringIO()
        with patch.object(client, "remote_for"), \
                patch.object(client, "inspect_and_remember", side_effect=[(raw, raw), (missing, missing)]), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            self.assertEqual(cli.main(["task-log", KEY]), 1)
        output.flush()
        self.assertEqual(output.buffer.getvalue(), b"")
        self.assertIn("log unavailable", errors.getvalue())
        self.assertEqual((snapshot.task_directory(KEY) / "collected.log").read_bytes(), data)


class ReceiverLogTests(unittest.TestCase):
    from test_task_rollback import RollbackTests
    setUp = RollbackTests.setUp
    publish = RollbackTests.publish

    def inspect_terminal(self, offset: int = 0) -> dict[str, object]:
        from rbox.tasks import receive
        self.remote.update(self.spec.id, state="FAILED", command_exit=1)
        return receive.inspect(self.inbox, self.spec.id, self.record.digest, offset, launch_path=self.launch)

    def test_terminal_missing_and_unreadable_files_report_availability(self) -> None:
        self.publish()
        self.assertIn("log_error", self.inspect_terminal())
        path = self.inbox / "objects" / self.spec.id / "log"
        path.mkdir()
        self.assertIn("log_error", self.inspect_terminal())

    def test_terminal_log_smaller_than_cursor_or_manifest_is_unavailable(self) -> None:
        self.publish()
        path = self.inbox / "objects" / self.spec.id / "log"
        path.write_bytes(b"x")
        self.assertIn("log_error", self.inspect_terminal(2))
        path.with_name("result.json").write_text(json.dumps({"log_size": 10}))
        self.assertIn("log_error", self.inspect_terminal())

    def test_empty_file_and_silent_shell_failure_are_valid(self) -> None:
        import subprocess
        self.publish()
        path = self.inbox / "objects" / self.spec.id / "log"
        with path.open("wb") as stream:
            result = subprocess.run(["bash", "-c", "set -e; false"], stdout=stream, stderr=stream)
        self.assertEqual(result.returncode, 1)
        receipt = self.inspect_terminal()
        self.assertNotIn("log_error", receipt)
        self.assertEqual(receipt.get("log_size"), 0)
        self.assertEqual(receipt["log"], "")
