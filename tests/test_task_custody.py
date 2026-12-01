# Hermetic log-custody regressions for unregistered writers and interrupted publication.
# Uses temporary files, SQLite and fixture subprocesses; no box, transport or submitted command.
import os
import select
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from rbox import runner
from rbox.tasks import agent, worker
from rbox.tasks.custody import log_writer
from rbox.tasks.files import durable_write
from rbox.tasks.model import Spec
from rbox.tasks.store import Store

KEY = "a" * 32
HASH = "b" * 64


class CustodyTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.database = Store(self.home / ".rbox/inbox/tasks.sqlite")
        spec = Spec(KEY, "box-a", "builder", "demo", "c" * 40, ("true",), (), 1, HASH, 0, 1)
        with patch("rbox.tasks.store.boot_id", return_value="boot-a"):
            self.database.accept(spec, HASH, "QUEUED", "boot-a")
        self.database.transition(KEY, "", ("QUEUED",), "PREPARING", token="original")
        self.directory = self.database.path.parent / "objects" / KEY

    def test_unregistered_bash_writer_fences_recovery_and_startup_publication(self) -> None:
        with log_writer(self.directory) as lease:
            self.assertIsNotNone(lease)
            descriptor = os.dup(lease.fileno())
        try:
            with patch.object(worker, "alive", return_value=False):
                worker.reconcile(self.database, self.database.get(KEY))
            self.assertEqual(self.database.get(KEY).state, "PREPARING")
            self.database.not_started(KEY, "original", "startup failure")
            record = self.database.get(KEY)
            self.assertEqual(record.pid, 0)
            with patch.object(worker, "alive", return_value=False):
                worker.reconcile(self.database, record)
            self.assertEqual(self.database.get(KEY).state, "PREPARING")
            self.assertEqual(self.database.completed(), [])
            os.write(descriptor, b"late callback traceback\n")
        finally:
            os.close(descriptor)
        with patch.object(worker, "alive", return_value=False):
            worker.reconcile(self.database, self.database.get(KEY))
        self.assertEqual(self.database.get(KEY).state, "NOT_STARTED")
        self.assertEqual((self.directory / "log").read_bytes(), b"late callback traceback\nstartup failure\n")

    def test_shell_finish_is_pending_until_its_last_log_writer_closes(self) -> None:
        self.database.transition(KEY, "original", ("PREPARING",), "STARTING")
        with log_writer(self.directory) as lease:
            with patch.object(Path, "home", return_value=self.home):
                agent.finish(self.database.get(KEY), 7, True)
            self.assertEqual(self.database.get(KEY).state, "STARTING")
            self.assertFalse(self.database.settle(KEY, "original"))
            lease.write(b"after finish callback\n")
        reopened = Store(self.database.path)
        with patch.object(worker, "alive", return_value=False):
            worker.reconcile(reopened, reopened.get(KEY))
        self.assertEqual(reopened.get(KEY).state, "FAILED")
        self.assertEqual(reopened.get(KEY).command_exit, 7)
        self.assertEqual((self.directory / "log").read_bytes(), b"after finish callback\n")
        self.assertEqual((self.home / ".rbox/jobs" / KEY / "exit").read_bytes(), b"7\n")

    def test_stdout_retains_the_lease_without_an_extra_inherited_descriptor(self) -> None:
        ready_read, ready_write = os.pipe()
        release_read, release_write = os.pipe()
        fixture = self.home / "writer.py"
        fixture.write_text("import os, sys\nos.write(1, b'writer ready\\n')\n"
                           "os.write(int(sys.argv[1]), b'1')\n"
                           "os.read(int(sys.argv[2]), 1)\nos.write(2, b'writer finished\\n')\n")
        descriptors = (ready_read, ready_write, release_read, release_write)
        child = None
        spawn = runner.subprocess.Popen
        try:
            with log_writer(self.directory) as lease:
                # A fixture subprocess retains only its stdio log description and control pipes.
                with patch.object(runner.subprocess, "Popen", side_effect=lambda argv, **kwargs:
                                  spawn(argv, pass_fds=(ready_write, release_read), **kwargs)):
                    child = runner.spawn([sys.executable, str(fixture), str(ready_write), str(release_read)],
                                         output=self.directory / "log", output_stream=lease)
            self.assertTrue(select.select([ready_read], [], [], 5)[0], "fixture did not become ready")
            self.assertEqual(os.read(ready_read, 1), b"1")
            self.database.not_started(KEY, "original", "startup failure")
            self.assertEqual(self.database.get(KEY).state, "PREPARING")
            os.write(release_write, b"1")
            self.assertEqual(child.wait(timeout=5), 0)
            self.assertTrue(self.database.settle(KEY, "original"))
            self.assertEqual((self.directory / "log").read_bytes(),
                             b"writer ready\nwriter finished\nstartup failure\n")
        finally:
            if child is not None and child.poll() is None:
                child.kill()
                child.wait(timeout=5)
            for descriptor in descriptors:
                os.close(descriptor)

    def test_inaccessible_log_retains_pending_detail_and_recovers_without_replay(self) -> None:
        with patch("rbox.tasks.custody.private_directory", side_effect=PermissionError("fixture")):
            self.database.not_started(KEY, "original", "startup failure")
        reopened = Store(self.database.path)
        self.assertEqual(reopened.get(KEY).state, "PREPARING")
        self.assertEqual(reopened.get(KEY).detail, "startup failure")
        with patch.object(worker, "alive", return_value=False):
            worker.reconcile(reopened, reopened.get(KEY))
        self.assertEqual(reopened.get(KEY).state, "NOT_STARTED")
        self.assertEqual(reopened.get(KEY).attempts, 1)
        self.assertEqual((self.directory / "log").read_bytes(), b"startup failure\n")

    def test_stale_failure_cannot_append_to_a_finalized_log(self) -> None:
        durable_write(self.directory / "log", b"original log\n")
        self.database.not_started(KEY, "original", "original failure")
        original = (self.directory / "log").read_bytes()
        self.database.not_started(KEY, "original", "late duplicate")
        self.database.not_started(KEY, "revoked", "stale failure")
        self.assertEqual((self.directory / "log").read_bytes(), original)

    def test_interrupted_log_sync_cannot_publish_and_reopen_finishes_the_pending_verdict(self) -> None:
        durable_write(self.directory / "log", b"original log\n")
        with patch("rbox.tasks.store.flush_directory", side_effect=OSError("fixture sync failure")):
            self.database.not_started(KEY, "original", "startup failure")
        self.assertEqual(self.database.get(KEY).state, "PREPARING")
        self.assertEqual(self.database.completed(), [])
        reopened = Store(self.database.path)
        with patch.object(worker, "alive", return_value=False):
            worker.reconcile(reopened, reopened.get(KEY))
        self.assertEqual(reopened.get(KEY).state, "NOT_STARTED")
        self.assertEqual(reopened.get(KEY).attempts, 1)
        log = (self.directory / "log").read_bytes()
        self.assertTrue(log.startswith(b"original log\n"))
        self.assertTrue(log.endswith(b"startup failure\n"))
