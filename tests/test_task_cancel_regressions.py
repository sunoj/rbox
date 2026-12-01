# Cancellation ordering and callback fences against real task records.
# Reuses the hermetic SQLite fixture and generated Bash completion path.
import json
import os
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from rbox.tasks import agent, worker
from rbox.tasks.custody import log_writer
from shell_support import run_script
import test_task_cancel

KEY = test_task_cancel.KEY


class CancelRegressionTests(unittest.TestCase):
    setUp = test_task_cancel.TaskCancelTests.setUp
    preparing = test_task_cancel.TaskCancelTests.preparing
    running = test_task_cancel.TaskCancelTests.running
    request = test_task_cancel.TaskCancelTests.request

    def test_prelaunch_completion_before_cancel_preserves_startup_detail(self) -> None:
        self.preparing()
        # Keep the completion unpublished while cancellation is recorded.
        with log_writer(self.directory):
            self.database.not_started(KEY, 'attempt', 'stamp mismatch')
            with patch.object(Path, 'home', return_value=self.home):
                agent.finish(self.database.get(KEY), 1, False)
            self.request()
        self.assertTrue(self.database.settle(KEY, 'attempt'))
        record = self.database.get(KEY)
        self.assertEqual((record.state, record.command_exit, record.detail),
                         ('NOT_STARTED', 1, 'stamp mismatch'))

    def test_recover_does_not_touch_cancelled_attempt_for_any_active_state(self) -> None:
        self.preparing()
        from dataclasses import replace
        record = self.database.get(KEY)
        for state in ('PREPARING', 'STARTING', 'RUNNING'):
            database = Mock(path=self.database.path)
            worker.recover(database, replace(record, state=state, cancel_requested_at=1))
            database.transition.assert_not_called()

    def test_register_checks_cancel_recorded_after_transition(self) -> None:
        self.preparing()
        record = self.database.get(KEY)
        database = Mock()
        database.transition.return_value = True
        from dataclasses import replace
        database.get.return_value = replace(record, cancel_requested_at=1)
        with patch.object(agent, 'store', return_value=database), \
                patch.object(agent, 'boot_id', return_value='boot-a'), \
                patch.object(agent, 'process_start', return_value='start'):
            self.assertEqual(agent.dispatch('register', record, ['123']), 75)
        database.transition.assert_called_once()

    def test_cancelled_completion_keeps_warm_duration_and_extends_expiry(self) -> None:
        self.running()
        record = self.database.get(KEY)
        source = agent.completion(record)
        source = source.replace(agent.callback('register', record) + ' "$$" || exit 75', ':')
        source += ('\nlaunched=1\nrbox_stop_command() { :; }\nrbox_close_leases() { :; }'
                   '\nrbox_cancel_signal=1\nexit 143\n')
        job = self.home / '.rbox/jobs' / KEY
        job.mkdir(parents=True)
        (job / 'directory').write_text(str(self.home / 'checkout'))
        warm = self.home / '.rbox/warm/demo'
        warm.parent.mkdir()
        warm.write_text(json.dumps({'duration': 900, 'expires': 1}))
        result = run_script(source, env={**os.environ, 'HOME': str(self.home),
                                        'PYTHONPATH': str(Path.cwd())})
        self.assertEqual(result.code, 143, result.stderr)
        value = json.loads(warm.read_text())
        self.assertEqual(value['duration'], 900)
        self.assertGreater(value['expires'], 1)
