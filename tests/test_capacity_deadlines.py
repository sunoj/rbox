# Regression coverage for child deadlines and journal writers during pressure reclamation.
# Uses isolated stdlib journals and subprocesses without a remote transport.
from contextlib import closing
from pathlib import Path
import signal
import json
import shlex
import sqlite3
import subprocess
import sys
from unittest.mock import patch

from clean_support import CleanFixture
from rbox.clean import inputs, task_work
from rbox.delivery.admission import acceptance_guard
from rbox.delivery.capacity import capacity_source
from rbox.tasks import client
from rbox.tasks.model import Record, Spec
import test_task_work_clean


class CapacityDeadlineTests(CleanFixture):
    task = test_task_work_clean.TaskWorkCleanTests.task

    def test_child_monotonic_deadline_stops_even_without_free_space(self) -> None:
        self.task(1)
        source = capacity_source().split('if not enough(0):')[0]
        source += """
from unittest.mock import patch
with patch('time.monotonic', side_effect=[34.9, 35]), \
        patch('shutil.disk_usage', return_value=types.SimpleNamespace(free=0)):
    assert not enough(0)
    assert enough(0)
"""
        source = source.replace('deadline = time.monotonic() + 25', 'deadline = 35')
        source = source.replace('signal.alarm(30)', 'assert signal.alarm(30) == 0')
        result = subprocess.run([sys.executable, '-I', '-c', source, str(self.root), '100'],
                                capture_output=True, timeout=4, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_child_alarm_terminates_blocked_reclamation_without_parent(self) -> None:
        self.task(1)
        source = capacity_source().replace('signal.alarm(30)', 'signal.alarm(1)')
        source = source.replace('if not enough(0):', 'while True: pass\nif not enough(0):', 1)
        result = subprocess.run([sys.executable, '-I', '-c', source, str(self.root), '100'],
                                capture_output=True, timeout=4, check=False)
        self.assertEqual(result.returncode, -signal.SIGALRM)

    def write_journal(self) -> None:
        with closing(sqlite3.connect(self.root / 'inbox/tasks.sqlite', timeout=0)) as writer, writer:
            writer.execute('UPDATE tasks SET detail=?', ('concurrent writer',))

    def test_writers_can_commit_during_du_and_removal_for_work_and_inputs(self) -> None:
        path = self.task(1)
        directory = self.root / 'inbox/objects' / path.name / 'input'
        directory.mkdir()
        (directory / 'payload').write_text('frozen')
        original = task_work.remove_confined
        calls = []

        def measure(*args: object, **kwargs: object) -> bytes:
            self.write_journal()
            calls.append('du')
            return b'4 path'

        def remove(*args: object, **kwargs: object) -> None:
            self.write_journal()
            calls.append('remove')
            original(*args, **kwargs)

        with patch.object(task_work.subprocess, 'check_output', side_effect=measure), \
                patch.object(task_work, 'remove_confined', side_effect=remove):
            task_work.clean(self.root, float('inf'), '', False, '')
            inputs.clean(self.root, float('inf'), '', False, '')
        self.assertEqual(calls, ['du', 'remove', 'du', 'remove'])
        self.assertFalse(path.exists())
        self.assertFalse(directory.exists())

    def test_state_is_refreshed_after_log_lock_for_work_and_inputs(self) -> None:
        path = self.task(1)
        directory = self.root / 'inbox/objects' / path.name / 'input'
        directory.mkdir()
        original = task_work.fcntl.flock

        def lock(fd: int, operation: int) -> None:
            original(fd, operation)
            with closing(sqlite3.connect(self.root / 'inbox/tasks.sqlite', timeout=0)) as writer, writer:
                writer.execute("UPDATE tasks SET state='RUNNING'")

        with patch.object(task_work.fcntl, 'flock', side_effect=lock):
            task_work.clean(self.root, float('inf'), '', False, '')
            inputs.clean(self.root, float('inf'), '', False, '')
        self.assertTrue(path.exists())
        self.assertTrue(directory.exists())

    def test_publish_sqlite_contention_maps_to_existing_error_type(self) -> None:
        with self.assertRaisesRegex(RuntimeError, 'Task journal unavailable: database is locked'):
            with acceptance_guard():
                raise sqlite3.OperationalError('database is locked')

    def test_shipped_accept_endpoint_returns_json_for_publish_contention(self) -> None:
        spec = Spec('a' * 32, 'box-a', 'builder', 'demo', 'b' * 40, ('true',), (),
                    1, 'c' * 64, 0, 1)
        source = shlex.split(client.endpoint('accept', Record(spec, 'd' * 64, 'LOCAL_PENDING')))[2]
        source = source.replace('main(sys.argv[1:])',
                                "with acceptance_guard():\n"
                                "            raise sqlite3.OperationalError('database is locked')")
        result = subprocess.run([sys.executable, '-I', '-c', source, 'accept'],
                                capture_output=True, timeout=4, check=False)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(result.stdout)['error'],
                         'Task journal unavailable: database is locked')
        self.assertNotIn(b'Traceback', result.stderr)
