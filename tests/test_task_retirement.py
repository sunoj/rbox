# Receiver and client retirement regressions with real staging files and local journals.
# Covers generation fences, accepted custody and standalone inlining without a frozen runtime.
import json
import shlex
import shutil
import sys
import unittest
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch
from pathlib import Path

import test_task_admin
from rbox import runner, task_admin
from rbox.delivery import fence
from rbox.tasks import client, receive
from rbox.tasks.store import Store

KEY = test_task_admin.KEY
WIRE = 'a' * 64


class RetirementTests(unittest.TestCase):
    setUp = test_task_admin.TaskAdminTests.setUp

    def attempted(self) -> None:
        record = self.database.bind(KEY, json.dumps(['node-a', 'fixture-key']), 'boot-a')
        self.database.begin_delivery(record)
        self.inbox = self.root / '.rbox/inbox'
        self.remote = Mock()
        self.remote.execute.side_effect = self.execute

    def execute(self, command: str, **kwargs: object) -> runner.Result:
        operation, key, expected, size, generation = shlex.split(command)[3:]
        self.assertEqual(operation, 'fence')
        result = fence.fence(self.inbox, key, expected, int(size), generation)
        return runner.Result(0, json.dumps(result).encode())

    def test_fence_survives_staging_cleanup_and_refuses_offset_chunk_accept(self) -> None:
        self.attempted()
        with patch.object(fence, 'receiver_generation', return_value='boot-a'):
            result = fence.fence(self.inbox, KEY, self.record.digest, 17, 'boot-a')
            self.assertTrue(result['fenced'])
            shutil.rmtree(self.inbox.parent / f'sync.task-{KEY}-{self.record.digest}')
            for operation in (lambda: receive.upload_offset(self.inbox, KEY, self.record.digest, 17),
                              lambda: receive.append_chunk(self.inbox, KEY, self.record.digest, 17, 0, 1),
                              lambda: receive.accept(self.inbox, KEY, self.record.digest, 17, 'boot-a')):
                with self.assertRaisesRegex(ValueError, 'delivery fenced'):
                    operation()
            self.assertTrue(fence.fence(self.inbox, KEY, self.record.digest, 17, 'boot-a')['fenced'])
        with patch.object(fence, 'receiver_generation', return_value='boot-b'):
            self.assertEqual(receive.upload_offset(self.inbox, KEY, self.record.digest, 17), {'offset': 0})
        with self.assertRaisesRegex(ValueError, 'generation changed'), \
                patch.object(fence, 'receiver_generation', return_value='boot-b'):
            fence.fence(self.inbox, KEY, self.record.digest, 17, 'boot-a')

    def test_confirmed_fence_authorizes_discard_and_rebind(self) -> None:
        for operation in ('discard', 'rebind'):
            with self.subTest(operation=operation):
                self.database.update(KEY, state='LOCAL_PENDING', binding='', generation='')
                self.attempted()
                with self.database.transaction() as connection:
                    connection.execute('UPDATE tasks SET accept_sent=1 WHERE id=?', (KEY,))
                with patch.object(client, 'remote_for', return_value=self.remote), \
                        patch.object(fence, 'receiver_generation', return_value='boot-a'):
                    record = (task_admin.discard(self.database, KEY) if operation == 'discard' else
                              task_admin.rebind(self.database, KEY, self.other))
                self.assertEqual(record.state, 'DISCARDED' if operation == 'discard' else 'LOCAL_PENDING')
                if operation == 'rebind':
                    self.assertFalse(record.delivery_attempted)
                    self.assertEqual(record.binding, '')
                    self.assertEqual(record.previous_boxes, ('box-a',))
                with patch.object(fence, 'receiver_generation', return_value='boot-a'):
                    with self.assertRaisesRegex(ValueError, 'delivery fenced'):
                        receive.upload_offset(self.inbox, KEY, self.record.digest, 17)

    def test_generation_change_unreachable_and_every_nonmissing_state_refuse_mutation(self) -> None:
        self.attempted()
        states = ('QUEUED', 'PREPARING', 'STARTING', 'RUNNING',
                  'SUCCEEDED', 'FAILED', 'NOT_STARTED', 'UNKNOWN')
        for reason in ('generation changed', 'unreachable', *states):
            for operation in ('discard', 'rebind'):
                with self.subTest(reason=reason, operation=operation):
                    before = self.database.get(KEY)
                    if reason == 'unreachable':
                        self.remote.execute.side_effect = OSError(113, 'No route to host')
                    elif reason == 'generation changed':
                        self.remote.execute.side_effect = self.execute
                    else:
                        self.remote.execute.side_effect = None
                        self.remote.execute.return_value = runner.Result(
                            0, json.dumps({'state': reason}).encode())
                    with patch.object(client, 'remote_for', return_value=self.remote), \
                            patch.object(fence, 'receiver_generation', return_value='boot-b'):
                        with self.assertRaisesRegex(ValueError, reason):
                            if operation == 'discard':
                                task_admin.discard(self.database, KEY)
                            else:
                                task_admin.rebind(self.database, KEY, self.other)
                    self.assertEqual(self.database.get(KEY), before)

    def test_receiver_refuses_accepted_row_even_without_runtime_and_published_object(self) -> None:
        self.attempted()
        remote_store = Store(self.inbox / 'tasks.sqlite')
        remote_store.accept(self.record.spec, self.record.digest, 'LOCAL_PENDING')
        for published in (False, True):
            if published:
                with remote_store.transaction() as connection:
                    connection.execute('DELETE FROM tasks')
                (self.inbox / 'objects' / KEY).mkdir(parents=True)
            with patch.object(fence, 'receiver_generation', return_value='boot-a'):
                with self.assertRaisesRegex(ValueError, 'accepted or published'):
                    fence.fence(self.inbox, KEY, self.record.digest, 17, 'boot-a')
        self.assertFalse((self.inbox / 'refusals.sqlite').exists())

    def test_standalone_fence_and_later_operations_need_no_task_runtime(self) -> None:
        self.attempted()
        source = shlex.split(client.endpoint('fence', self.database.get(KEY)))[2]
        source = source.replace("Path('/proc/sys/kernel/random/boot_id').read_text().strip()", '"boot-a"')
        for operation, arguments in (('fence', ['17', 'boot-a']), ('offset', ['17']),
                                      ('chunk', ['17', '0', '1']), ('accept', ['17', 'boot-a']),
                                      ('delta-offset', ['9', WIRE]),
                                      ('delta-chunk', ['9', WIRE, '0', '1']),
                                      ('delta-accept', ['9', WIRE, WIRE, '17', 'boot-a'])):
            result = runner.run([sys.executable, '-I', '-c', source, operation, KEY,
                                 self.record.digest, *arguments])
            self.assertEqual(result.code, 0 if operation == 'fence' else 1, result.stderr)
            if operation != 'fence':
                self.assertIn(b'delivery fenced', result.stderr)

    def test_lost_fence_response_retains_journal_and_retry_uses_same_id(self) -> None:
        self.attempted()
        def lose(command: str) -> runner.Result:
            self.execute(command)
            raise TimeoutError()
        self.remote.execute.side_effect = lose
        before = self.database.get(KEY)
        with patch.object(client, 'remote_for', return_value=self.remote), \
                patch.object(fence, 'receiver_generation', return_value='boot-a'):
            with self.assertRaisesRegex(ValueError, 'timeout'):
                task_admin.discard(self.database, KEY)
            self.assertEqual(self.database.get(KEY), before)
            self.remote.execute.side_effect = self.execute
            self.assertEqual(task_admin.discard(self.database, KEY).state, 'DISCARDED')

    def test_fence_holds_staging_lock_until_marker_is_durable(self) -> None:
        self.attempted()
        entered, release = threading.Event(), threading.Event()
        original = fence.refusal
        def held(root: Path, key: str, *, write: bool = False) -> None:
            if write:
                entered.set()
                self.assertTrue(release.wait(5))
            return original(root, key, write=write)
        with patch.object(fence, 'receiver_generation', return_value='boot-a'), \
                patch.object(fence, 'refusal', side_effect=held), ThreadPoolExecutor(2) as pool:
            retiring = pool.submit(fence.fence, self.inbox, KEY, self.record.digest, 17, 'boot-a')
            try:
                self.assertTrue(entered.wait(5))
                offset = pool.submit(receive.upload_offset, self.inbox, KEY, self.record.digest, 17)
                self.assertFalse(offset.done())
            finally:
                release.set()
            self.assertTrue(retiring.result(timeout=5)['fenced'])
            with self.assertRaisesRegex(ValueError, 'delivery fenced'):
                offset.result(timeout=5)

    def test_changed_journal_basis_refuses_confirmed_fence_mutation(self) -> None:
        self.attempted()
        def changed(command: str) -> runner.Result:
            result = self.execute(command)
            self.database.observed(KEY, 'RUNNING', None, '')
            return result
        self.remote.execute.side_effect = changed
        with patch.object(client, 'remote_for', return_value=self.remote), \
                patch.object(fence, 'receiver_generation', return_value='boot-a'):
            with self.assertRaisesRegex(ValueError, 'mutation refused'):
                task_admin.discard(self.database, KEY)
        self.assertEqual(self.database.get(KEY).state, 'RUNNING')

    def test_rollback_prone_retirement_requires_client_proof_accept_never_sent(self) -> None:
        self.attempted()
        self.assertFalse(self.database.get(KEY).accept_sent)
        with self.database.transaction() as connection:
            connection.execute('ALTER TABLE tasks DROP COLUMN accept_sent')
        self.database = Store(self.database.path)
        self.assertIsNone(self.database.get(KEY).accept_sent)
        launch = self.root / 'launch-id'
        launch.write_text('launch-a')
        with patch.object(receive, 'LAUNCH_PATH', launch), \
                patch.object(client, 'remote_for', return_value=self.remote), \
                patch.object(fence, 'receiver_generation', return_value='boot-a'):
            for sent in (1, None):
                for operation in ('discard', 'rebind'):
                    with self.subTest(sent=sent, operation=operation):
                        with self.database.transaction() as connection:
                            connection.execute('UPDATE tasks SET accept_sent=? WHERE id=?', (sent, KEY))
                        before = self.database.get(KEY)
                        with self.assertRaisesRegex(ValueError, 'accept was sent to a rollback-prone box'):
                            if operation == 'discard':
                                task_admin.discard(self.database, KEY)
                            else:
                                task_admin.rebind(self.database, KEY, self.other)
                        self.assertEqual(self.database.get(KEY), before)
            from rbox.task_admin.retirement import confirm
            launch.unlink()
            confirm(self.database.get(KEY), client.task_directory(KEY) / 'payload.tar.gz')
            launch.write_text('launch-b')
            with self.database.transaction() as connection:
                connection.execute('UPDATE tasks SET accept_sent=0 WHERE id=?', (KEY,))
            self.assertEqual(task_admin.discard(self.database, KEY).state, 'DISCARDED')

    def test_first_attempt_of_legacy_row_records_accept_not_sent(self) -> None:
        for attempted, expected in ((0, False), (1, None)):
            with self.subTest(attempted=attempted):
                with self.database.transaction() as connection:
                    connection.execute("UPDATE tasks SET binding='',generation='',accept_sent=NULL,"
                                       "delivery_attempted=? WHERE id=?", (attempted, KEY))
                record = self.database.bind(KEY, json.dumps(['node-a', 'fixture-key']), 'boot-a')
                self.assertTrue(self.database.begin_delivery(record))
                self.assertIs(self.database.get(KEY).accept_sent, expected)

    def test_confirmed_fence_can_retire_legacy_attempt_binding(self) -> None:
        self.attempted()
        with self.database.transaction() as connection:
            connection.execute('UPDATE tasks SET fenced=0,accept_sent=NULL WHERE id=?', (KEY,))
        with patch.object(client, 'remote_for', return_value=self.remote), \
                patch.object(fence, 'receiver_generation', return_value='boot-a'):
            self.assertEqual(task_admin.discard(self.database, KEY).state, 'DISCARDED')


if __name__ == '__main__':
    unittest.main()
