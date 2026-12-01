# Hermetic completed-work, queue and read-failure regressions for the shipped collector.
# Uses the real task-table schema, temporary artifacts and stdlib SQLite only.
import os
import sqlite3
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from bootstrap import hiboss_work as work
from rbox.tasks.store import SCHEMA


class WorkTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.root = self.home / ".rbox"
        self.database = self.root / "inbox/tasks.sqlite"
        self.now = 200000.0

    def database_connection(self) -> sqlite3.Connection:
        self.database.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.database)
        connection.execute(SCHEMA)
        self.addCleanup(connection.close)
        return connection

    def task(self, number: int, state: str, code: int | None = None) -> str:
        key = f"{number:032x}"
        with self.database_connection() as connection:
            connection.execute("INSERT INTO tasks(id,spec,digest,state,command_exit) VALUES(?,?,?,?,?)",
                               (key, "{}", "synthetic", state, code))
        return key

    def artifact(self, path: Path, text: str, finished: float | None = None) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        stamp = self.now if finished is None else finished
        os.utime(path, (stamp, stamp))

    def job(self, number: int, code: str, finished: float | None = None) -> str:
        key = f"{number:032x}"
        self.artifact(self.root / "jobs" / key / "exit", code, finished)
        return key

    def test_mixed_tasks_and_jobs_count_each_id_once_with_state_failures(self) -> None:
        self.job(1, "0\n")
        self.job(2, "7\n")
        for number, state, code in ((3, "SUCCEEDED", 0), (4, "FAILED", 1),
                                    (5, "NOT_STARTED", 0), (6, "UNKNOWN", None)):
            key = self.task(number, state, code)
            self.artifact(self.root / "inbox/objects" / key / "log", "log")
            if state != "UNKNOWN":
                self.job(number, str(code))
        for number, state in ((7, "QUEUED"), (8, "QUEUED"), (9, "PREPARING"),
                              (10, "STARTING"), (11, "RUNNING"), (12, "LOCAL_PENDING")):
            self.task(number, state)
        self.job(11, "0")  # A stale active journal snapshot must not become a legacy completion.
        (self.root / "jobs" / f"{13:032x}").mkdir()
        self.assertEqual(work.collect(self.home, self.now), {
            "completed": "6 total · 2 ok / 4 failed", "queued": "2 queued · 1 preparing"})

    def test_cancelled_task_counts_as_failed_without_obscuring_queue(self) -> None:
        key = self.task(1, "CANCELLED", 143)
        self.artifact(self.root / "inbox/objects" / key / "log", "cancelled")
        self.task(2, "QUEUED")
        self.assertEqual(work.collect(self.home, self.now), {
            "completed": "1 total · 0 ok / 1 failed", "queued": "1 queued"})

    def test_24_hour_window_includes_boundary_and_excludes_old_and_future(self) -> None:
        for number, finished in enumerate((self.now - work.DAY - 1, self.now - work.DAY,
                                           self.now, self.now + 1), 1):
            self.job(number, "0", finished)
            key = self.task(number + 4, "SUCCEEDED", 0)
            self.artifact(self.root / "inbox/objects" / key / "log", "log", finished)
        self.assertEqual(work.collect(self.home, self.now)["completed"], "4 total · 4 ok / 0 failed")

    def test_exit_time_precedes_log_fallback_and_nonzero_exit_is_failed(self) -> None:
        key = self.task(1, "SUCCEEDED", 0)
        self.job(1, "2", self.now - work.DAY - 1)
        self.artifact(self.root / "inbox/objects" / key / "log", "log")
        self.assertEqual(work.collect(self.home, self.now)["completed"], "0 total · 0 ok / 0 failed")
        self.job(1, "2")
        self.assertEqual(work.collect(self.home, self.now)["completed"], "1 total · 0 ok / 1 failed")

    def test_absent_database_counts_legacy_jobs_without_creating_inbox(self) -> None:
        self.assertEqual(work.collect(self.home, self.now), {
            "completed": "0 total · 0 ok / 0 failed", "queued": "0 queued"})
        self.job(1, "0")
        self.assertEqual(work.collect(self.home, self.now)["completed"], "1 total · 1 ok / 0 failed")
        self.assertFalse(self.database.parent.exists())

    def test_locked_database_returns_unknown_promptly_and_recovers(self) -> None:
        self.task(1, "QUEUED")
        connection = self.database_connection()
        connection.execute("BEGIN EXCLUSIVE")
        try:
            started = time.monotonic()
            with patch.object(work.sqlite3, "connect", wraps=sqlite3.connect) as connect:
                self.assertEqual(work.collect(self.home, self.now), {"completed": "?", "queued": "?"})
            # SQLite's default busy wait is 5 s; a prompt answer stays well below it.
            self.assertLess(time.monotonic() - started, 4)
            self.assertEqual(connect.call_args.kwargs["timeout"], 0)
        finally:
            connection.rollback()
        self.assertEqual(work.collect(self.home, self.now)["queued"], "1 queued")

    def test_reads_use_read_only_uri_and_leave_artifacts_unchanged(self) -> None:
        self.task(1, "QUEUED")
        before = self.database.read_bytes(), self.database.stat().st_mtime_ns
        with patch.object(work.sqlite3, "connect", wraps=sqlite3.connect) as connect:
            work.collect(self.home, self.now)
        self.assertTrue(connect.call_args.args[0].endswith("?mode=ro"))
        self.assertEqual(connect.call_args.kwargs, {"uri": True, "timeout": 0})
        self.assertEqual((self.database.read_bytes(), self.database.stat().st_mtime_ns), before)

    def test_corrupt_database_and_task_rows_return_unknown(self) -> None:
        self.artifact(self.database, "not sqlite")
        self.assertEqual(work.collect(self.home, self.now), {"completed": "?", "queued": "?"})
        self.database.unlink()
        self.task(1, "invalid")
        self.assertEqual(work.collect(self.home, self.now), {"completed": "?", "queued": "?"})

    def test_corrupt_exit_and_missing_terminal_artifact_only_obscure_completed(self) -> None:
        self.task(1, "QUEUED")
        for text in ("", "invalid", "256", "-1", "1\n2", "0" + " " * 64 + "invalid"):
            with self.subTest(text=text):
                self.job(2, text)
                self.assertEqual(work.collect(self.home, self.now), {"completed": "?", "queued": "1 queued"})
        (self.root / "jobs" / f"{2:032x}" / "exit").unlink()
        self.task(3, "NOT_STARTED")
        self.assertEqual(work.collect(self.home, self.now), {"completed": "?", "queued": "1 queued"})

    def test_read_errors_and_nonregular_exit_do_not_escape_collection(self) -> None:
        with patch.object(work, "tasks", side_effect=PermissionError):
            self.assertEqual(work.collect(self.home, self.now), {"completed": "?", "queued": "?"})
        self.task(1, "PREPARING")
        with patch.object(work, "completed", side_effect=PermissionError):
            self.assertEqual(work.collect(self.home, self.now), {
                "completed": "?", "queued": "0 queued · 1 preparing"})
        path = self.root / "jobs" / f"{2:032x}" / "exit"
        path.parent.mkdir(parents=True)
        os.mkfifo(path)
        self.assertEqual(work.collect(self.home, self.now)["completed"], "?")


if __name__ == "__main__":
    unittest.main()
