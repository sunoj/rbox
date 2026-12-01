# Mixed-version shared-journal and standalone cancel receiver regressions.
# Runs frozen Git source in isolated Python processes against real SQLite.
import json
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

from rbox.tasks import agent, client
from rbox.tasks.model import wait_code
from shell_support import run_script
import test_task_cancel

KEY = test_task_cancel.KEY
HASH = test_task_cancel.HASH


class CancelCompatibilityTests(unittest.TestCase):
    setUp = test_task_cancel.TaskCancelTests.setUp
    request = test_task_cancel.TaskCancelTests.request
    preparing = test_task_cancel.TaskCancelTests.preparing

    def test_standalone_cancel_endpoint_uses_current_publication(self) -> None:
        runtime = self.directory / 'runtime/rbox'
        shutil.copytree(Path(agent.__file__).parents[1], runtime, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns('__pycache__'))
        record = self.database.get(KEY)
        environment = dict(os.environ, HOME=str(self.home), PYTHONPATH=str(self.directory / 'runtime'))
        for _ in range(2):
            result = run_script(client.endpoint('cancel', record), env=environment)
            self.assertEqual(result.code, 0, result.stderr)
            raw = json.loads(result.stdout)
            self.assertEqual((raw['state'], wait_code(raw['state'], raw['command_exit'])), ('CANCELLED', 79))
        self.assertIsNotNone(self.database.get(KEY).cancel_requested_at)

    def sparse_runtime(self) -> dict[str, str]:
        runtime = self.directory / 'runtime/rbox'
        shutil.copytree(Path(agent.__file__).parents[1], runtime, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns('__pycache__'))
        for name in ('store_identity.py', 'journal_rows.py', 'observation_state.py',
                     'task_publication.py', 'tasks/files.py', 'tasks/custody.py', 'task_agent_cancel.py'):
            (runtime / name).unlink()
        return dict(os.environ, HOME=str(self.home), PYTHONPATH=str(runtime.parent))

    def test_sparse_old_runtime_queued_cancel_uses_self_contained_helpers(self) -> None:
        environment = self.sparse_runtime()
        result = run_script(client.endpoint('cancel', self.database.get(KEY)), env=environment)
        self.assertEqual(result.code, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['state'], 'CANCELLED')

    def test_active_old_runtime_refused_before_missing_helpers_are_imported(self) -> None:
        environment = self.sparse_runtime()
        test_task_cancel.TaskCancelTests.running(self)
        result = run_script(client.endpoint('cancel', self.database.get(KEY)), env=environment)
        self.assertEqual(result.code, 1)
        self.assertIn('predates cancel support', json.loads(result.stdout)['error'])
        self.assertNotIn(b'Traceback', result.stderr)
        self.assertIsNone(self.database.get(KEY).cancel_requested_at)

    def test_old_decoder_skips_cancelled_and_old_store_can_insert(self) -> None:
        (self.directory / 'runtime/rbox/task_agent_cancel.py').unlink()
        self.request()
        runtime = self.home / 'old'
        shutil.copytree(Path(agent.__file__).parents[1], runtime / 'rbox',
                        ignore=shutil.ignore_patterns('__pycache__'))
        fixtures = Path(__file__).with_name('fixtures')
        for name, target in (('model', 'tasks/model.py'), ('rows', 'journal_rows.py'),
                             ('store', 'tasks/store.py')):
            source = fixtures / f'task-cancel-{name}-0889d15.txt'
            (runtime / 'rbox' / target).write_bytes(source.read_bytes())
        program = '''from pathlib import Path
from dataclasses import replace
from rbox.tasks.store import Store
from rbox.journal_rows import scan
from rbox.tasks.model import Spec
s = Store(Path.home()/'.rbox/inbox/tasks.sqlite')
with s.transaction() as c:
    rows = c.execute('SELECT * FROM tasks').fetchall()
assert list(scan(rows, s.decode)) == []
try:
    s.get('a'*32)
except ValueError as e:
    assert 'CANCELLED' in str(e)
else:
    raise AssertionError('old decoder accepted unknown state')
spec = Spec.decode(rows[0]['spec'])
s.accept(replace(spec, id='f'*32), 'b'*64, 'LOCAL_PENDING')
assert s.get('f'*32).state == 'LOCAL_PENDING'
'''
        result = subprocess.run([sys.executable, '-P', '-c', program], capture_output=True,
                                cwd=self.home, env=dict(os.environ, HOME=str(self.home),
                                                        PYTHONPATH=str(runtime)))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(b'skipping undecodable', result.stderr)
        self.assertEqual(self.database.get(KEY).state, 'CANCELLED')
