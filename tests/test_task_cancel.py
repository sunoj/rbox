# Real SQLite regressions for cancellation fences, terminal publication and client observations.
# Exercises receiver digest/capability checks and generated Bash completion without a box.
import io
import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from rbox import runner, task_cancel
from rbox.delivery.cancellation import cancel_task
from rbox.tasks import agent, client, worker
from rbox.tasks.custody import log_writer
from rbox.tasks.files import durable_write
from rbox.tasks.model import Spec, wait_code
from rbox.tasks.store import Store
from shell_support import run_script

KEY, HASH = 'a' * 32, 'b' * 64


class TaskCancelTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.root = self.home / '.rbox/inbox'
        self.database = Store(self.root / 'tasks.sqlite')
        self.spec = Spec(KEY, 'box-a', 'builder', 'demo', 'c' * 40, ('true',), (), 1, HASH, 0, 1)
        with patch('rbox.tasks.store.boot_id', return_value='boot-a'):
            self.database.accept(self.spec, HASH, 'QUEUED', 'boot-a')
        self.directory = self.root / 'objects' / KEY
        durable_write(self.directory / 'runtime/rbox/task_agent_cancel.py', b'# capability\n')
        durable_write(self.directory / 'log', b'original\n')

    def request(self) -> None:
        cancel_task(self.root, KEY, HASH)

    def preparing(self) -> None:
        self.assertTrue(self.database.transition(KEY, '', ('QUEUED',), 'PREPARING', token='attempt'))

    def running(self) -> None:
        self.preparing()
        self.assertTrue(self.database.transition(KEY, 'attempt', ('PREPARING',), 'STARTING'))
        self.assertTrue(self.database.transition(KEY, 'attempt', ('STARTING',), 'RUNNING'))

    def completion(self, code: int, cancelled: bool = False) -> None:
        with patch.object(Path, 'home', return_value=self.home):
            agent.finish(self.database.get(KEY), code, True, cancelled)

    def test_queued_never_claimed_and_repeat_is_noop(self) -> None:
        self.request()
        record = self.database.get(KEY)
        self.assertEqual((record.state, wait_code(record.state, record.command_exit)), ('CANCELLED', 79))
        self.assertIn(b'cancelled before start', (self.directory / 'log').read_bytes())
        self.request()
        self.assertEqual(self.database.get(KEY), record)
        self.assertFalse(self.database.transition(KEY, '', ('QUEUED',), 'PREPARING', token='new'))
        self.assertEqual([r.state for r in self.database.completed()], ['CANCELLED'])
        self.assertEqual(self.database.active(), [])

    def test_recorded_request_blocks_claim_even_before_publication(self) -> None:
        with log_writer(self.directory):
            self.request()
            self.assertEqual(self.database.get(KEY).state, 'QUEUED')
            self.assertFalse(self.database.transition(KEY, '', ('QUEUED',), 'PREPARING', token='new'))
        self.assertTrue(self.database.settle(KEY, ''))
        self.assertEqual(self.database.get(KEY).state, 'CANCELLED')

    def test_coordinator_publishes_pending_queued_cancel_after_client_leaves(self) -> None:
        stale = self.database.get(KEY)
        with log_writer(self.directory):
            self.request()
            self.assertIsNone(worker.launch(self.root, self.database, stale))
        stop = Mock(side_effect=[False, True])
        runtime = Path(worker.__file__).resolve().parents[2]
        with patch.object(worker, 'stopped', stop), patch.object(worker, 'pause'), \
                patch.object(worker, 'boot_id', return_value='boot-a'), \
                patch.object(worker, 'newest_runtime', return_value=runtime), \
                patch.object(worker, 'spawn_attempt') as spawn:
            worker.coordinate(self.root)
        spawn.assert_not_called()
        self.assertEqual(self.database.get(KEY).state, 'CANCELLED')

    def test_stale_startup_retry_cannot_requeue_recorded_cancel(self) -> None:
        self.preparing()
        stale = self.database.get(KEY)
        with log_writer(self.directory):
            self.request()
            self.assertFalse(self.database.transition(KEY, 'attempt', ('PREPARING',), 'QUEUED'))
            self.assertFalse(self.database.transition(KEY, 'attempt', ('PREPARING',), 'STARTING'))
        with patch.object(worker, 'alive', return_value=False):
            worker.reconcile(Store(self.database.path), stale)
        self.assertEqual(self.database.get(KEY).state, 'CANCELLED')
        self.assertEqual(self.database.get(KEY).attempts, 1)

    def test_reboot_cancel_publishes_without_relaunch(self) -> None:
        self.running()
        with log_writer(self.directory):
            self.request()
        with patch.object(worker, 'alive', return_value=False), \
                patch.object(worker, 'spawn_attempt') as spawn:
            worker.reconcile(Store(self.database.path), self.database.get(KEY))
        spawn.assert_not_called()
        self.assertEqual(self.database.get(KEY).state, 'CANCELLED')

    def test_natural_completion_keeps_its_code_after_request(self) -> None:
        self.running()
        with log_writer(self.directory):
            self.completion(23)
            self.request()
        self.database.settle(KEY, 'attempt')
        record = self.database.get(KEY)
        self.assertEqual((record.state, record.command_exit), ('FAILED', 23))
        self.request()
        self.assertEqual(record, self.database.get(KEY))

    def test_running_cancel_requires_signal_flag_and_143(self) -> None:
        self.running()
        with log_writer(self.directory):
            self.request()
            self.completion(143, True)
        self.database.settle(KEY, 'attempt')
        self.assertEqual(self.database.get(KEY).state, 'CANCELLED')

    def test_unrelated_143_without_signal_flag_is_failed(self) -> None:
        self.running()
        with log_writer(self.directory):
            self.request()
            self.completion(143)
        self.database.settle(KEY, 'attempt')
        self.assertEqual(self.database.get(KEY).state, 'FAILED')

    def test_frozen_old_runtime_is_refused_without_recording(self) -> None:
        self.running()
        (self.directory / 'runtime/rbox/task_agent_cancel.py').unlink()
        with self.assertRaisesRegex(ValueError, 'predates cancel support'):
            self.request()
        self.assertIsNone(self.database.get(KEY).cancel_requested_at)
        self.assertEqual(self.database.get(KEY).state, 'RUNNING')

    def test_digest_mismatch_is_refused_without_recording(self) -> None:
        with self.assertRaisesRegex(ValueError, 'digest mismatch'):
            cancel_task(self.root, KEY, 'd' * 64)
        self.assertIsNone(self.database.get(KEY).cancel_requested_at)

    def test_unknown_and_undelivered_client_refusals(self) -> None:
        other = replace(self.spec, id='d' * 32)
        self.database.accept(other, HASH, 'LOCAL_PENDING')
        with patch.object(client, 'journal', return_value=self.database):
            for key, message in ((other.id, 'task-discard'), ('e' * 32, 'Unknown')):
                receipt, code = task_cancel.cancel(key)
                self.assertEqual(code, 77)
                self.assertIn(message, receipt['error'])

    def test_unreachable_cancel_leaves_journal_untouched(self) -> None:
        before = self.database.path.read_bytes()
        remote = Mock()
        remote.execute.side_effect = OSError('offline')
        with patch.object(client, 'journal', return_value=self.database), \
                patch.object(client, 'task_directory', return_value=self.home), \
                patch.object(client, 'remote_for', return_value=remote), \
                patch('sys.stderr', new=io.StringIO()):
            self.assertEqual(task_cancel.cancel(KEY)[1], 75)
        self.assertEqual(self.database.path.read_bytes(), before)

    def test_cancel_receipt_uses_observed_and_completed_shortcut(self) -> None:
        raw = self.database.get(KEY).receipt()
        raw.update(state='CANCELLED', command_exit=None)
        remote = Mock(execute=Mock(return_value=runner.Result(0, json.dumps(raw).encode())))
        with patch.object(client, 'journal', return_value=self.database), \
                patch.object(client, 'task_directory', return_value=self.home), \
                patch.object(client, 'remote_for', return_value=remote):
            self.assertEqual(task_cancel.cancel(KEY)[1], 79)
            self.assertEqual(task_cancel.cancel(KEY)[1], 79)
            self.assertEqual(client.observe(KEY, True, 1)[1], 79)
        self.assertEqual(remote.execute.call_count, 1)

    def test_generated_acquisition_never_reinstalls_exiting_signal_traps(self) -> None:
        source = agent.script(self.database.get(KEY))
        self.assertNotIn("trap 'exit 143' TERM", source)
        self.assertNotIn("trap 'exit 130' INT", source)

    def test_term_storm_at_generated_completion_entry_publishes_natural_result(self) -> None:
        self.running()
        record = self.database.get(KEY)
        source = agent.completion(record)
        source = source.replace('    code=$?\n', '    code=$?\n    kill -TERM $$\n    kill -TERM $$\n')
        # Real callbacks and generated completion, with lease/record helpers supplied by the harness.
        source = source.replace(agent.callback('register', record) + ' "$$" || exit 75', ':')
        source += '\nlaunched=1\nrbox_stop_command() { :; }\nrbox_close_leases() { :; }\nexit 23\n'
        (self.home / '.rbox/jobs' / KEY).mkdir(parents=True)
        result = run_script(source, env={**os.environ, 'HOME': str(self.home),
                                        'PYTHONPATH': str(Path.cwd())})
        self.assertEqual(result.code, 23, result.stderr)
        self.assertTrue(self.database.settle(KEY, 'attempt'))
        self.assertEqual(self.database.get(KEY).command_exit, 23)
