# Durable foreground warnings and existing-acceptance boundary regressions.
# Exercises real journals, result ingestion and receivers with local fault injection.
import contextlib
import io
import json
import unittest
from dataclasses import replace
from unittest.mock import Mock, patch

from rbox import cli, runner, tasks
from rbox.delivery import reconstruct
from rbox.delivery.resume import send_accept
from rbox.tasks import client, receive
from rbox.tasks.store import Store
import test_task_results
import test_task_rollback


class CachedWarningTests(unittest.TestCase):
    setUp = test_task_results.ResultTests.setUp
    body = test_task_results.ResultTests.body
    accept = test_task_results.ResultTests.accept

    def test_background_completion_then_cached_task_warns_once_each_invocation(self) -> None:
        key = self.record.spec.id
        self.inbox.database.observed(key, 'RUNNING', None, '', markers={'token': 'old', 'attempts': 1})
        self.remote = replace(self.remote, token='new', attempts=2)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertTrue(self.accept(self.body(b'done'))['complete'])
        warning = 'attempt changed: old → new; the command may have run more than once'
        for wait in (False, True, False):
            output, error = io.StringIO(), io.StringIO()
            offline = AssertionError('cached task contacted box')
            with patch.object(client, 'journal', return_value=Store(self.inbox.database.path)), \
                    patch.object(client, 'remote_for', side_effect=offline), \
                    patch.object(tasks, 'wake_task'), \
                    contextlib.redirect_stdout(output), contextlib.redirect_stderr(error):
                args = ['task', key, *(['--wait'] if wait else [])]
                self.assertEqual(cli.main(args), 7 if wait else 0)
            self.assertEqual(error.getvalue().splitlines(), [warning])
            self.assertEqual(json.loads(output.getvalue()).get('attempt_change'), warning)

    def test_legacy_and_same_token_updates_preserve_diagnostic(self) -> None:
        database, key = self.inbox.database, self.record.spec.id
        for markers in ({'token': 'old'}, {'token': 'new'}, {'token': 'new'}, {}):
            database.observed(key, 'RUNNING', None, '', markers=markers)
        self.assertIn('old → new', Store(database.path).get(key).receipt().get('attempt_change', ''))

    def test_existing_journal_migrates_diagnostic_as_unknown(self) -> None:
        database = self.inbox.database
        with database.transaction() as connection:
            columns = {row['name'] for row in connection.execute('PRAGMA table_info(tasks)')}
            if 'attempt_change' in columns:
                connection.execute('ALTER TABLE tasks DROP COLUMN attempt_change')
        self.assertEqual(Store(database.path).get(self.record.spec.id).receipt().get('attempt_change'), '')


class ExistingAcceptanceTests(unittest.TestCase):
    setUp = test_task_rollback.RollbackTests.setUp
    publish = test_task_rollback.RollbackTests.publish

    def send(self, delta: bool) -> None:
        key = self.spec.id
        self.local.bind(key, 'fixture-binding', 'boot-a')
        record = self.local.get(key)
        self.local.begin_delivery(record)
        def execute(*args: object, **kwargs: object) -> runner.Result:
            try:
                if delta:
                    raw = reconstruct.delta_request('delta-accept', self.inbox, key, record.digest,
                                                     ['1', 'e' * 64, 'f' * 64, '1', 'boot-a'])
                else:
                    raw = receive.accept(self.inbox, key, record.digest, 1, 'boot-a')
                return runner.Result(0, json.dumps(raw).encode())
            except OSError as error:
                raw = {'error': str(error)}
                if getattr(error, 'accept_refused', False):
                    raw['accept_refused'] = True
                return runner.Result(1, json.dumps(raw).encode(), str(error).encode())
        remote = Mock()
        remote.execute.side_effect = execute
        with self.assertRaises((ValueError, RuntimeError)):
            send_accept(remote, record, 'fixture acceptance')
        self.assertIs(self.local.get(key).accept_sent, True)

    def test_existing_row_kick_failure_full_and_delta_remains_uncertain(self) -> None:
        self.publish()
        for delta in (False, True):
            with self.subTest(delta=delta), \
                    patch.object(receive, 'kick', side_effect=OSError('fixture kick failure')):
                self.send(delta)

    def test_existing_full_receipt_then_temporary_cleanup_failure_remains_uncertain(self) -> None:
        self.publish()
        original = receive.tempfile.TemporaryDirectory.cleanup
        def cleanup(temporary: object) -> None:
            original(temporary)
            raise OSError('fixture cleanup failure')
        with patch.object(receive, 'kick'), \
                patch.object(receive.tempfile.TemporaryDirectory, 'cleanup', cleanup):
            self.send(False)

    def test_existing_delta_receipt_then_partial_cleanup_failure_remains_uncertain(self) -> None:
        self.publish()
        inspect = receive.inspect
        close = reconstruct.os.close
        calls = 0
        def raced(*args: object, **kwargs: object) -> dict[str, object]:
            nonlocal calls
            calls += 1
            return {'state': 'MISSING'} if calls == 1 else inspect(*args, **kwargs)
        def closing(descriptor: int) -> None:
            close(descriptor)
            raise OSError('fixture partial cleanup failure')
        with patch.object(receive, 'inspect', side_effect=raced), patch.object(receive, 'kick'), \
                patch.object(reconstruct.os, 'close', side_effect=closing):
            self.send(True)

    def test_existing_receipt_during_reconstruction_never_reenters_accept(self) -> None:
        self.publish()
        inspect = receive.inspect
        calls = 0
        def raced(*args: object, **kwargs: object) -> dict[str, object]:
            nonlocal calls
            calls += 1
            return {'state': 'MISSING'} if calls <= 2 else inspect(*args, **kwargs)
        failure = OSError('fixture inner accept refusal')
        failure.accept_refused = True
        refused = patch.object(receive, 'accept', side_effect=failure)
        with patch.object(receive, 'inspect', side_effect=raced), patch.object(receive, 'kick'), \
                patch.object(receive, 'receive'), refused as accept:
            raw = reconstruct.delta_request('delta-accept', self.inbox, self.spec.id, self.record.digest,
                                            ['1', 'e' * 64, 'f' * 64, '1', 'boot-a'])
        self.assertEqual(raw['state'], 'QUEUED')
        accept.assert_not_called()
