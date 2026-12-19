# Receiver pressure regression tests using real confined deletion in a child process.
# Isolated journals cover recent inputs, output retention and busy attempt custody.
import fcntl
from contextlib import closing
import json
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace

from clean_support import CleanFixture
from rbox.delivery.capacity import capacity_source, result_capacity
import test_task_work_clean


class ReceiveCapacityTests(CleanFixture):
    task = test_task_work_clean.TaskWorkCleanTests.task

    def source(self, path: Path) -> str:
        source = capacity_source()
        marker = 'root = Path(sys.argv[1])'
        return source.replace(marker, marker + '\nshutil.disk_usage = lambda root: '
                              f'types.SimpleNamespace(free=0 if Path({str(path)!r}).exists() else 200)')

    def test_recent_work_and_frozen_inputs_reclaimed_before_recheck(self) -> None:
        path = self.task(1, 'SUCCEEDED')
        inputs = self.root / 'inbox/objects' / path.name / 'input'
        inputs.mkdir()
        (inputs / 'payload').write_text('frozen')
        with patch('shutil.disk_usage', side_effect=lambda root:
                   SimpleNamespace(free=0 if inputs.exists() else 200)):
            result_capacity(self.root / 'inbox', 100, self.source(inputs))
        self.assertFalse(path.exists())
        self.assertFalse(inputs.exists())

    def test_busy_terminal_task_is_retained_and_refusal_reports_floor(self) -> None:
        path = self.task(1, 'SUCCEEDED')
        with (self.root / 'inbox/objects' / path.name / 'log').open() as lease:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch('shutil.disk_usage', return_value=SimpleNamespace(free=0)):
                with self.assertRaisesRegex(ValueError, 'Insufficient task result capacity: '
                                            '0 bytes free; requires 100 bytes'):
                    result_capacity(self.root / 'inbox', 100, self.source(path))
        self.assertTrue(path.exists())

    def test_unfetched_outputs_retained_without_reader_lock(self) -> None:
        path = self.task(1, 'SUCCEEDED')
        with closing(sqlite3.connect(self.root / 'inbox/tasks.sqlite')) as connection, connection:
            spec = json.loads(connection.execute('SELECT spec FROM tasks').fetchone()[0])
            spec['outputs'] = ['artifact']
            connection.execute('UPDATE tasks SET spec=?', (json.dumps(spec),))
        with patch('shutil.disk_usage', return_value=SimpleNamespace(free=0)):
            with self.assertRaisesRegex(ValueError, 'Insufficient task result capacity'):
                result_capacity(self.root / 'inbox', 100, self.source(path))
        self.assertTrue(path.exists())

    def test_fresh_inbox_without_journal_refuses_without_cleanup_traceback(self) -> None:
        inbox = self.root / 'fresh/inbox'
        inbox.mkdir(parents=True)
        with patch('shutil.disk_usage', return_value=SimpleNamespace(free=0)), \
                tempfile.TemporaryFile('w+') as stderr, patch('sys.stderr', stderr):
            with self.assertRaisesRegex(ValueError, '0 bytes free; requires 100 bytes'):
                result_capacity(inbox, 100, self.source(inbox))
            stderr.seek(0)
            output = stderr.read()
            self.assertNotIn('Traceback', output)
            self.assertIn('rbox: capacity cleanup skipped: no task journal yet', output)
        self.assertFalse((inbox / 'tasks.sqlite').exists())

    def test_timeout_rechecks_space_and_preserves_refusal_signal(self) -> None:
        (self.root / 'inbox').mkdir()
        with patch('shutil.disk_usage', return_value=SimpleNamespace(free=0)), \
                patch('rbox.delivery.capacity.CLEANUP_TIMEOUT', 0.1):
            with self.assertRaisesRegex(ValueError, '0 bytes free; requires 100 bytes'):
                result_capacity(self.root / 'inbox', 100, 'while True: pass')

    def test_nonterminal_unknown_and_unacknowledged_tasks_are_retained(self) -> None:
        paths = [self.task(1, 'RUNNING'), self.task(2, 'QUEUED'),
                 self.task(3, 'UNKNOWN'), self.task(4, acked=False)]
        with patch('shutil.disk_usage', return_value=SimpleNamespace(free=0)):
            with self.assertRaisesRegex(ValueError, 'Insufficient task result capacity'):
                result_capacity(self.root / 'inbox', 100, self.source(paths[0]))
        self.assertTrue(all(path.exists() for path in paths))

    def test_timeout_releases_descendant_reader_custody(self) -> None:
        lease = self.root / 'descendant-lock'
        marker = self.root / 'descendant-ready'
        descendant = (f'import fcntl\nfrom pathlib import Path\n'
                      f'lease = open({str(lease)!r}, "w")\n'
                      'fcntl.flock(lease, fcntl.LOCK_EX)\n'
                      f'Path({str(marker)!r}).touch()\nwhile True: pass')
        (self.root / 'inbox').mkdir()
        source = (f'import subprocess\nsubprocess.Popen([{sys.executable!r}, "-c", '
                  f'{descendant!r}])\nwhile True: pass')
        with patch('shutil.disk_usage', return_value=SimpleNamespace(free=0)), \
                patch('rbox.delivery.capacity.CLEANUP_TIMEOUT', 2):
            with self.assertRaisesRegex(ValueError, 'Insufficient task result capacity'):
                result_capacity(self.root / 'inbox', 100, source)
        self.assertTrue(marker.exists())
        probe = (f'import fcntl\nlease = open({str(lease)!r})\n'
                 'fcntl.flock(lease, fcntl.LOCK_EX)')
        result = subprocess.run([sys.executable, '-I', '-c', probe], timeout=2, check=False)
        self.assertEqual(result.returncode, 0)
