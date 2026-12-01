# Hermetic stamp-rejection regressions through real attempt scripts and durable callbacks.
# Uses synthetic homes and mocked admission/transport; exercises receipt and log collection.
import json
import os
import shlex
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from subprocess import Popen
from typing import BinaryIO
from unittest.mock import Mock, patch

from rbox import runner
from rbox.tasks import agent, client, files, receive, worker
from rbox.tasks.custody import log_writer
from rbox.tasks.model import Record, Spec
from rbox.tasks.store import Store

KEY = "a" * 32
EXPECTED = "b" * 64
DIGEST = "c" * 64


class StampTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.root = self.home / ".rbox/inbox"
        self.directory = self.root / "objects" / KEY
        (self.directory / "runtime").mkdir(parents=True)
        self.job = self.home / ".rbox/jobs" / KEY
        self.job.mkdir(parents=True)
        self.database = Store(self.root / "tasks.sqlite")
        command_file = self.home / "command.sh"
        command_file.write_text('# Synthetic command fixture that records launch under the temporary home.\n'
                                '# Invoked as a file so script contents never enter argv.\n'
                                'printf launched > "$HOME/command-ran"\n')
        command = ("/bin/sh", str(command_file))
        spec = Spec(KEY, "box-a", "builder", "demo", "d" * 40, command, (), 1, EXPECTED, 0, 1)
        with patch("rbox.tasks.store.boot_id", return_value="boot-a"):
            self.database.accept(spec, DIGEST, "QUEUED", "boot-a")
        self.database.transition(KEY, "", ("QUEUED",), "PREPARING", token="original")
        self.local = Store(self.home / "local/tasks.sqlite")
        self.local.accept(spec, DIGEST, "LOCAL_PENDING")
        self.local.update(KEY, state="QUEUED", binding="synthetic")
        self.collected = self.home / "local/objects" / KEY
        self.collected.mkdir(parents=True)

    def execute(self, stamp: str | None, direct: Record | None = None) -> int:
        if stamp is not None:
            (self.home / ".rbox/stamp").write_text(stamp)
        environment = {**os.environ, "HOME": str(self.home),
                       "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
                       "PATH": str(Path(sys.executable).parent) + ":/usr/bin:/bin"}
        callback = agent.callback
        spawn = runner.spawn

        def local_callback(operation: str, record: Record) -> str:
            return ":" if operation == "register" or (direct is not None and operation == "guard") \
                else callback(operation, record)

        def local_spawn(argv: list[str], *, output: Path,
                        output_stream: BinaryIO | None = None) -> Popen[bytes]:
            self.assertEqual(len(argv), 2, "attempt scripts must be files, not argv strings")
            return spawn(argv, env=environment, output=output, output_stream=output_stream)

        with patch.object(Path, "home", return_value=self.home), \
                patch.object(agent, "callback", side_effect=local_callback), \
                patch.object(agent.runner, "spawn", side_effect=local_spawn), \
                patch.object(agent.scheduling, "record_tool", return_value=
                             'rbox_record() { printf "%s\\n" "$1" >> "$HOME/cleanup"; }'), \
                patch.object(agent.scheduling, "maintenance", return_value=":"), \
                patch.object(agent.scheduling, "acquire", return_value=":"), \
                patch.object(agent.scheduling, "admission", return_value='touch "$HOME/admitted"'), \
                patch.object(agent.transfer, "apply_payload", return_value='cd "$HOME"'):
            if direct is not None:
                path = self.directory / "attempt.sh"
                files.durable_write(path, agent.script(direct).encode())
                return local_spawn(["/bin/bash", str(path)], output=self.directory / "log").wait(timeout=120)
            return agent.execute(self.database.get(KEY))

    def retrieve(self) -> tuple[dict[str, object], int, bytes]:
        remote = Mock()

        def response(command: str, **kwargs: object) -> runner.Result:
            offset = int(shlex.split(command)[6])
            raw = receive.inspect(self.root, KEY, DIGEST, offset)
            return runner.Result(0, json.dumps(raw).encode())

        remote.execute.side_effect = response
        with patch.object(client, "journal", return_value=Store(self.local.path)), \
                patch.object(client, "task_directory", return_value=self.collected), \
                patch.object(client, "remote_for", return_value=remote):
            receipt, code = client.observe(KEY, True, 30)
            log = client.collect(KEY)
            self.assertEqual(client.collect(KEY), log)
        with patch.object(client, "journal", return_value=Store(self.local.path)), \
                patch.object(client, "remote_for", side_effect=AssertionError("Use cached receipt")):
            self.assertEqual(client.observe(KEY, True, 30)[0]["detail"], receipt["detail"])
        return receipt, code, log

    def assert_rejected(self, stamp: str | None, actual: str) -> None:
        self.assertEqual(self.execute(stamp), 1)
        self.assertFalse((self.home / "command-ran").exists())
        self.assertFalse((self.home / "admitted").exists())
        self.assertEqual((self.job / "exit").read_text(), "1\n")
        self.assertEqual((self.home / "cleanup").read_text(), "finish\nremove\n")
        stored = Store(self.database.path).get(KEY)
        self.assertEqual((stored.state, stored.command_exit), ("NOT_STARTED", 1))
        detail = (f"Environment stamp mismatch: expected {EXPECTED[:12]}, actual {actual}; "
                  "command not started. Run rbox ensure box-a with a matching configuration, "
                  "then submit again.")
        self.assertEqual(stored.detail, detail)
        receipt, code, log = self.retrieve()
        self.assertEqual((receipt["state"], code, receipt["detail"]), ("NOT_STARTED", 1, detail))
        self.assertEqual(log, (detail + "\n").encode())
        with patch.object(worker, "alive", return_value=False):
            worker.reconcile(self.database, stored)
        self.assertEqual(self.database.get(KEY).attempts, 1)
        self.assertEqual((self.directory / "log").read_bytes(), log)
        self.assertEqual((self.home / ".rbox/stamp").read_bytes() if stamp is not None else None,
                         stamp.encode() if stamp is not None else None)

    def test_mismatched_stamp_keeps_reason_without_launching(self) -> None:
        self.assert_rejected("e" * 64 + "\n", "e" * 12)

    def test_missing_stamp_keeps_reason_without_launching(self) -> None:
        self.assert_rejected(None, "missing")

    def test_empty_stamp_is_reported_as_missing(self) -> None:
        self.assert_rejected("", "missing")

    def test_matching_prefix_still_rejects_different_full_stamp(self) -> None:
        self.assert_rejected(EXPECTED[:12] + "e" * 52, EXPECTED[:12])

    def test_malformed_stamp_cannot_expose_private_contents(self) -> None:
        self.assert_rejected("synthetic-private-config\n/path/to/synthetic-user\n", "invalid")

    def test_stamp_with_nul_bytes_cannot_match(self) -> None:
        self.assert_rejected("\0" + EXPECTED, "invalid")

    def test_stamp_with_crlf_is_invalid(self) -> None:
        self.assert_rejected(EXPECTED + "\r\n", "invalid")

    def test_unreadable_stamp_is_invalid(self) -> None:
        (self.home / ".rbox/stamp").mkdir()
        self.assertEqual(self.execute(None), 1)
        self.assertIn("actual invalid;", self.database.get(KEY).detail)
        self.assertFalse((self.home / "command-ran").exists())

    def test_oversized_stamp_cannot_overflow_callback_arguments(self) -> None:
        self.assert_rejected("x" * (1024 ** 2), "invalid")

    def test_oversized_stamp_with_matching_prefix_cannot_bypass_guard(self) -> None:
        self.assert_rejected(EXPECTED + "\n\n" + "x" * (1024 ** 2), "invalid")

    def test_stamp_reason_is_pending_until_completion_releases_log_custody(self) -> None:
        with log_writer(self.directory), patch.object(Path, "home", return_value=self.home):
            record = self.database.get(KEY)
            self.assertEqual(self.execute(None, direct=record), 1)
            pending = self.database.get(KEY)
            self.assertEqual(pending.state, "PREPARING")
            detail, logged = files.pending_startup(self.directory, record.token)
            self.assertIn("actual missing;", detail)
            self.assertTrue(logged)
            self.assertEqual((self.directory / "log").read_bytes(), (detail + "\n").encode())
            self.assertFalse(self.database.settle(KEY, "original"))
        self.assertTrue(self.database.settle(KEY, "original"))
        stored = self.database.get(KEY)
        self.assertEqual((stored.state, stored.command_exit), ("NOT_STARTED", 1))
        self.assertEqual((self.directory / "log").read_bytes(), (stored.detail + "\n").encode())

    def test_matching_stamp_launches_normally_without_diagnostic(self) -> None:
        self.assertEqual(self.execute(EXPECTED + "\n"), 0)
        self.assertEqual((self.home / "command-ran").read_text(), "launched")
        self.assertTrue((self.home / "admitted").exists())
        self.assertEqual((self.job / "exit").read_text(), "0\n")
        receipt, code, log = self.retrieve()
        self.assertEqual((receipt["state"], code, receipt["detail"]), ("SUCCEEDED", 0, ""))
        self.assertEqual(log, b"")
        self.assertFalse(files.startup_path(self.directory, "original").exists())

    def test_matching_stamp_without_newline_launches_normally(self) -> None:
        self.assertEqual(self.execute(EXPECTED), 0)
        self.assertEqual(self.database.get(KEY).state, "SUCCEEDED")
        self.assertEqual((self.directory / "log").read_bytes(), b"")

    def reject_with_locked_store(self, completion: bool) -> None:
        record = self.database.get(KEY)
        with closing(sqlite3.connect(self.database.path)) as lock:
            lock.execute("BEGIN IMMEDIATE")
            with log_writer(self.directory):
                self.assertEqual(self.execute(None, direct=record), 1)
                detail, logged = files.pending_startup(self.directory, record.token)
                self.assertIn("actual missing;", detail)
                self.assertTrue(logged)
                log = (self.directory / "log").read_bytes()
                self.assertTrue(log.startswith((detail + "\n").encode()))
                self.assertIn(b"database is locked", log, "real finish callback entered the locked store")
                pending = files.startup_path(self.directory, record.token)
                self.assertLess(pending.stat().st_size, 4096)
                self.assertEqual(pending.stat().st_mode & 0o777, 0o600)
                self.assertFalse(self.database.settle(KEY, record.token))
                worker.recover(self.database, record)
        self.assertEqual(self.database.get(KEY).detail, "", "first SQLite verdict write failed")
        reopened = Store(self.database.path)
        if completion:
            with patch.object(Path, "home", return_value=self.home):
                self.assertEqual(agent.main(["finish", KEY, record.token, "1", "0"]), 0)
            self.assertTrue(reopened.settle(KEY, record.token))
        with patch.object(worker, "alive", return_value=False):
            worker.reconcile(reopened, record)
            worker.reconcile(reopened, record)
        stored = reopened.get(KEY)
        self.assertEqual((stored.state, stored.command_exit), ("NOT_STARTED", 1 if completion else None))
        self.assertEqual(stored.detail, detail)
        self.assertEqual(stored.attempts, 1)
        self.assertEqual((self.directory / "log").read_bytes(), log)
        self.assertFalse((self.home / "command-ran").exists())
        self.assertFalse((self.home / "admitted").exists())

    def test_shell_stamp_verdict_survives_locked_store_and_later_completion(self) -> None:
        self.reject_with_locked_store(True)

    def test_shell_stamp_and_locked_completion_never_requeue(self) -> None:
        self.reject_with_locked_store(False)

    def assert_oversized_box_reason(self, stamp: str | None, actual: str) -> None:
        oversized = replace(self.database.get(KEY).spec, box="box-a" + "x" * 1024 ** 2)
        with self.database.transaction() as connection:
            connection.execute("UPDATE tasks SET spec=? WHERE id=?", (oversized.encode(), KEY))
        record = self.database.get(KEY)
        with log_writer(self.directory), patch.object(Path, "home", return_value=self.home):
            self.assertEqual(self.execute(stamp, direct=record), 1)
        self.assertTrue(self.database.settle(KEY, record.token))
        stored = self.database.get(KEY)
        self.assertEqual((stored.state, stored.command_exit, stored.attempts), ("NOT_STARTED", 1, 1))
        self.assertEqual(len(stored.detail), 300)
        self.assertIn(f"expected {EXPECTED[:12]}, actual {actual};", stored.detail)
        self.assertIn("Run rbox ensure box-a", stored.detail)
        self.assertTrue(stored.detail.endswith("... with a matching configuration, then submit again."))
        self.assertEqual((self.directory / "log").read_bytes(), (stored.detail + "\n").encode())
        self.assertLess(files.startup_path(self.directory, record.token).stat().st_size, 4096)

    def test_oversized_box_name_preserves_prefixes_and_bounds_detail(self) -> None:
        self.assert_oversized_box_reason("e" * 64, "e" * 12)

    def test_oversized_box_name_bounds_missing_stamp_reason(self) -> None:
        self.assert_oversized_box_reason(None, "missing")

    def test_oversized_box_name_bounds_invalid_stamp_reason(self) -> None:
        self.assert_oversized_box_reason("synthetic-private-config", "invalid")

    def test_previous_attempt_file_cannot_reject_the_current_attempt(self) -> None:
        record = self.database.get(KEY)
        self.assertEqual(self.execute(None, direct=record), 1)
        self.database.update(KEY, state="PREPARING", token="replacement", detail="", command_exit=None)
        current = self.database.get(KEY)
        self.assertFalse(self.database.settle(KEY, current.token))
        with patch.object(worker, "alive", return_value=False):
            worker.reconcile(self.database, current)
        self.assertEqual(self.database.get(KEY).state, "QUEUED")


if __name__ == "__main__":
    unittest.main()
