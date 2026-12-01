# Queue integration regressions for definitive startup failures, large scripts and bounded retries.
# Uses real private files and SQLite with a substituted runner; no box or command is contacted.
import errno
import json
import os
import sqlite3
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from rbox.runner import Result
from rbox.tasks import agent, client, receive, worker
from rbox.tasks.files import durable_write
from rbox.tasks.model import Spec
from rbox.tasks.store import Store

KEY = "a" * 32
NEXT = "b" * 32
HASH = "c" * 64


class StartupTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.root = self.home / ".rbox/inbox"
        self.database = Store(self.root / "tasks.sqlite")
        self.spec = Spec(KEY, "box-a", "builder", "demo", "d" * 40, ("true",), (), 1, HASH, 0, 1024)
        for target in ("pathlib.Path.home", "rbox.tasks.store.boot_id", "rbox.tasks.worker.boot_id",
                       "rbox.tasks.agent.boot_id", "rbox.tasks.worker.process_start",
                       "rbox.tasks.agent.process_start", "rbox.tasks.worker.alive"):
            value = self.home if target.endswith("home") else False if target.endswith("alive") else "boot-a"
            mocked = patch(target, return_value=value)
            mocked.start()
            self.addCleanup(mocked.stop)
        self.calls: list[str] = []
        self.error: Exception | None = None
        self.fail_at = "bash"

    def accept(self, spec: Spec) -> None:
        self.database.accept(spec, HASH, "QUEUED", "boot-a")
        directory = self.root / "objects" / spec.id
        durable_write(directory / "input/frozen", b"payload retained")
        durable_write(directory / "runtime/frozen", b"runtime retained")
        durable_write(directory / "log", b"original log\n")

    def spawn(self, argv: list[str], *, output: Path, **kwargs: object) -> Mock:
        key = output.parent.name
        if argv[0] != "/bin/bash":
            self.calls.append(argv[-2])
            if self.error is not None and argv[-2] == KEY and self.fail_at == "agent":
                raise self.error
            code = agent.main(argv[argv.index("rbox.tasks.agent") + 1:])
            return Mock(poll=Mock(return_value=code))
        if key == KEY and self.error is not None:
            raise self.error
        if any(len(argument.encode()) >= 128 * 1024 for argument in argv):
            raise OSError(errno.E2BIG, "synthetic argument limit")
        self.assertEqual(len(argv), 2)
        path = Path(argv[1])
        self.assertEqual(path.parent, output.parent)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.stat().st_uid, os.getuid())
        source = path.read_text()
        self.assertIn("rbox.tasks.agent register", source)
        self.assertIn("env -i ", source)
        record = self.database.get(key)
        self.assertIn(record.spec.command[-1], source)
        for operation, arguments in (("register", ["123"]), ("start", []), ("running", [])):
            self.assertEqual(agent.dispatch(operation, self.database.get(key), arguments), 0)
        agent.dispatch("finish", self.database.get(key), ["0", "1"])
        return Mock(wait=Mock(return_value=0))

    def coordinate(self) -> None:
        stop = Mock()
        stop.is_set.side_effect = lambda: not self.database.active() or stop.wait.call_count >= 12
        runtime = Path(worker.__file__).resolve().parents[2]
        with patch.object(worker, "stopped", stop.is_set), \
                patch.object(worker, "pause", stop.wait), \
                patch.object(worker.runner, "spawn", side_effect=self.spawn), \
                patch.object(worker, "newest_runtime", return_value=runtime):
            worker.coordinate(self.root)
        self.assertLess(stop.wait.call_count, 12, "queue must drain without endless startup replay")

    def assert_failed_then_healthy(self) -> None:
        failed = self.database.get(KEY)
        self.assertEqual(failed.state, "NOT_STARTED")
        self.assertIsNone(failed.command_exit)
        self.assertEqual(failed.spec, self.spec)
        self.assertEqual(failed.digest, HASH)
        self.assertEqual(failed.attempts, 1)
        self.assertIn(type(self.error).__name__, failed.detail)
        self.assertNotIn("synthetic-private-value", failed.detail)
        self.assertIn(failed.detail, (self.root / "objects" / KEY / "log").read_text())
        self.assertEqual((self.root / "objects" / KEY / "input/frozen").read_bytes(), b"payload retained")
        self.assertEqual((self.root / "objects" / KEY / "runtime/frozen").read_bytes(), b"runtime retained")
        self.assertEqual(self.database.get(NEXT).state, "SUCCEEDED")
        self.assertEqual(self.database.get(NEXT).command_exit, 0)
        self.assertEqual(self.calls, [KEY, NEXT])

    def test_definitive_bash_errors_dequeue_and_preserve_custody(self) -> None:
        self.error = OSError(errno.E2BIG, "synthetic-private-value")
        self.accept(self.spec)
        self.accept(replace(self.spec, id=NEXT))
        self.coordinate()
        self.assert_failed_then_healthy()
        self.assertIn("errno=7", self.database.get(KEY).detail)

    def test_missing_executor_is_terminal_and_next_task_completes(self) -> None:
        self.error = FileNotFoundError(errno.ENOENT, "synthetic-private-value")
        self.fail_at = "agent"
        self.accept(self.spec)
        self.accept(replace(self.spec, id=NEXT))
        self.coordinate()
        self.assert_failed_then_healthy()

    def test_oversized_command_generates_private_script_and_completes(self) -> None:
        self.spec = replace(self.spec, command=("fixture-command", "x" * (300 * 1024)))
        self.accept(self.spec)
        self.coordinate()
        self.assertEqual(self.database.get(KEY).state, "SUCCEEDED")
        self.assertGreater((self.root / "objects" / KEY / "attempt.sh").stat().st_size, 256 * 1024)
        self.assertEqual(self.calls, [KEY])

    def test_repeated_resume_and_observation_retain_startup_failure_without_attempts(self) -> None:
        self.error = PermissionError(errno.EACCES, "synthetic-private-value")
        self.accept(self.spec)
        self.coordinate()
        record = self.database.get(KEY)
        package = self.home / "payload.tar.gz"
        package.write_bytes(b"frozen fixture")
        remote = Mock()
        remote.peer.identity = ("box-a", "fixture")
        remote.execute.side_effect = lambda command, **kwargs: self.response(command)
        with patch.object(client, "journal", return_value=self.database), \
                patch.object(client, "task_directory", return_value=self.home), \
                patch.object(client, "digest", return_value=HASH), \
                patch.object(client, "remote_for", return_value=remote), \
                patch.object(receive, "kick") as kick:
            for _ in range(4):
                self.assertEqual(client.resume(KEY)["detail"], record.detail)
                receipt, code = client.observe(KEY, True, 1)
                self.assertEqual(receipt["state"], "NOT_STARTED")
                self.assertEqual(code, 125)
        remote.transfer.assert_not_called()
        kick.assert_not_called()
        self.assertEqual(self.database.get(KEY).attempts, 1)
        self.assertEqual(self.calls, [KEY])

    def response(self, command: str) -> Result:
        if command.startswith("cat "):
            return Result(0, b"boot-a\n")
        receipt = receive.inspect(self.root, KEY, HASH, 0)
        return Result(0, json.dumps(receipt).encode())

    def test_dead_preparation_retries_stop_at_three_claims_after_reopen(self) -> None:
        self.accept(self.spec)
        self.accept(replace(self.spec, id=NEXT))
        for attempt in range(1, 4):
            self.database = Store(self.database.path)
            with patch.object(worker.runner, "spawn", return_value=Mock()):
                worker.launch(self.root, self.database, self.database.get(KEY))
            self.assertEqual(self.database.get(KEY).attempts, attempt)
            worker.reconcile(self.database, self.database.get(KEY))
            expected = "QUEUED" if attempt < 3 else "NOT_STARTED"
            self.assertEqual(self.database.get(KEY).state, expected)
        record = self.database.get(KEY)
        self.assertEqual(record.detail, "startup retries exhausted")
        self.assertIsNone(record.command_exit)
        self.coordinate()
        self.assertEqual(self.database.get(NEXT).state, "SUCCEEDED")
        self.assertEqual(self.database.get(KEY).attempts, 3)
        self.assertEqual(self.database.active(), [])

    def test_stale_reconcile_cannot_requeue_a_recorded_definitive_failure(self) -> None:
        self.accept(self.spec)
        self.database.transition(KEY, "", ("QUEUED",), "PREPARING", token="original")
        stale = self.database.get(KEY)
        with patch.object(agent.runner, "spawn", side_effect=OSError(errno.E2BIG, "fixture")):
            agent.dispatch("execute", stale, [])
        worker.reconcile(self.database, stale)
        self.assertEqual(self.database.get(KEY).state, "NOT_STARTED")
        self.assertEqual(self.database.get(KEY).attempts, 1)

    def test_script_write_error_is_terminal_without_fabricated_exit(self) -> None:
        self.accept(self.spec)
        self.database.transition(KEY, "", ("QUEUED",), "PREPARING", token="original")
        with patch.object(agent, "durable_write", side_effect=PermissionError(errno.EACCES, "fixture")), \
                patch.object(agent.runner, "spawn") as spawn:
            agent.dispatch("execute", self.database.get(KEY), [])
        spawn.assert_not_called()
        self.assertEqual(self.database.get(KEY).state, "NOT_STARTED")
        self.assertIsNone(self.database.get(KEY).command_exit)

    def test_existing_preparing_record_migrates_with_one_prior_attempt(self) -> None:
        self.accept(self.spec)
        self.database.update(KEY, state="PREPARING", token="original")
        connection = sqlite3.connect(self.database.path)
        try:
            columns = {row[1] for row in connection.execute("PRAGMA table_info(tasks)")}
            if "attempts" in columns:
                connection.execute("ALTER TABLE tasks DROP COLUMN attempts")
            connection.commit()
        finally:
            connection.close()
        migrated = Store(self.database.path)
        self.assertEqual(migrated.get(KEY).attempts, 1)
        worker.reconcile(migrated, migrated.get(KEY))
        self.assertEqual(migrated.get(KEY).state, "QUEUED")
        self.assertEqual(migrated.get(KEY).attempts, 1)


if __name__ == "__main__":
    unittest.main()
