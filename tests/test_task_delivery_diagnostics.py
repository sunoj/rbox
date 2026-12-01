# Regression tests for sanitized per-step delivery errors, journal persistence and estimates.
# Exercises real resume and receiver chunks through a hermetic substituted transport.
import contextlib
import io
import shlex
import sqlite3
import unittest
from dataclasses import replace
from unittest.mock import Mock, patch

import test_task_delivery
from rbox import cli, fleet, resolver, runner, task_admin
from rbox.delivery import rates, upload
from rbox.tasks import client, snapshot
from rbox.tasks.store import Store

KEY = test_task_delivery.KEY


class DiagnosticsTests(unittest.TestCase):
    setUp = test_task_delivery.DeliveryTests.setUp
    execute = test_task_delivery.DeliveryTests.execute

    def failing_execute(self, target: str, command: str, **kwargs: object) -> runner.Result:
        operation = ('boot-id' if command.startswith('cat /proc') else
                     'stamp check' if command.startswith('cat "$HOME') else shlex.split(command)[3])
        if operation == 'accept':
            self.assertTrue(snapshot.journal().get(KEY).accept_sent)
        if operation == target or (target == 'chunk 3' and operation == 'chunk'
                                   and shlex.split(command)[7] == '16'):
            raise TimeoutError('private transport output example.ts.net')
        return self.execute(command, **kwargs)

    def failure(self, target: str) -> str:
        self.remote.execute.side_effect = lambda command, **kw: self.failing_execute(target, command, **kw)
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(client, 'remote_for', return_value=self.remote))
            stack.enter_context(patch.object(upload, 'CHUNK_SIZE', 8))
            stack.enter_context(patch.object(upload, 'transport', return_value='relay (DERP iad)'))
            if target == 'transport/probe':
                stack.enter_context(patch.object(client, 'remote_for', side_effect=TimeoutError()))
            if target == 'bind':
                stack.enter_context(patch.object(Store, 'bind', side_effect=TimeoutError()))
            with contextlib.redirect_stderr(io.StringIO()) as output:
                self.assertEqual(cli.main(['resume', KEY]), 75)
        return output.getvalue()

    def test_each_failure_names_step_classification_and_acknowledged_progress(self) -> None:
        for target, label in (('transport/probe', 'transport/probe'), ('boot-id', 'boot-id'),
                              ('bind', 'bind'), ('inspect', 'inspection'),
                              ('stamp check', 'stamp check'), ('offset', 'upload offset'),
                              ('chunk 3', 'chunk 3'), ('accept', 'accept')):
            with self.subTest(step=target):
                with snapshot.journal().transaction() as connection:
                    connection.execute("UPDATE tasks SET binding='',generation='',delivery_attempted=0,"
                                       "receipt_received=0,state='LOCAL_PENDING' WHERE id=?", (KEY,))
                self.drop_chunk = False
                text = self.failure(target)
                self.assertIn('rbox: delivery unconfirmed; original task retained; '
                              f'use resume with the same id (at {label}: ', text)
                self.assertIn(': timeout)', text)
                self.assertNotIn('private transport output', text)
                error = snapshot.journal().get(KEY).delivery_error
                self.assertEqual(error['step'], label)
                self.assertEqual(error['classification'], 'timeout')
                acknowledged = 16 if target == 'chunk 3' else 32 if target == 'accept' else None
                self.assertEqual(error['acknowledged'], acknowledged)
                self.assertEqual(error['payload_total'], 32)
                expected_total = 32 if target in ('offset', 'chunk 3', 'accept') else None
                self.assertEqual(error['wire_total'], expected_total)
                self.assertEqual(task_admin.inventory(snapshot.journal())[0]['delivery_error'], error)
                self.assertEqual(snapshot.journal().get(KEY).receipt()['delivery_error'], error)
                if target in ('chunk 3', 'accept'):
                    self.assertIn('via relay (DERP iad)', text)

    def test_simular_failure_retains_resume_id_and_sanitizes_report(self) -> None:
        for message in ("simular: stream truncated", "simular: transport unavailable",
                        "Simular MCP request failed"):
            with self.subTest(message=message), patch.object(
                    client, 'remote_for', side_effect=RuntimeError(message + " private-body")), \
                    contextlib.redirect_stderr(io.StringIO()) as output:
                self.assertEqual(cli.main(['resume', KEY]), 75)
            self.assertIn('original task retained; use resume with the same id', output.getvalue())
            self.assertNotIn('private-body', output.getvalue())
            self.assertEqual(snapshot.journal().get(KEY).state, 'LOCAL_PENDING')
            self.assertEqual(snapshot.journal().get(KEY).delivery_error['classification'],
                             'transport error')

    def test_diagnostic_write_failure_preserves_original_error_message_and_exit(self) -> None:
        from rbox.delivery import diagnostics
        original = TimeoutError('fixture transport failure')
        failed = Mock(spec=Store)
        failed.transaction.side_effect = sqlite3.OperationalError('journal failure')
        with patch.object(client, 'journal', side_effect=(snapshot.journal(), failed)):
            with self.assertRaises(TimeoutError) as caught:
                with diagnostics.tracking(KEY):
                    raise original
            self.assertIs(caught.exception, original)
            self.assertIn('delivery unconfirmed', original.delivery_message)
        with patch.object(diagnostics, 'observation_lock', side_effect=RuntimeError('journal failure')):
            self.drop_chunk = False
            text = self.failure('accept')
            self.assertIn('at accept:', text)
            self.assertIn(': timeout)', text)

    def test_acceptance_clears_error_and_first_line_uses_saved_rate(self) -> None:
        self.failure('accept')
        rates.measured('box-a', 32, 4)
        self.drop_chunk = False
        self.remote.execute.side_effect = self.execute
        with patch.object(client, 'remote_for', return_value=self.remote), \
                patch.object(upload, 'transport', return_value='direct'), \
                contextlib.redirect_stderr(io.StringIO()) as output:
            receipt = client.resume(KEY)
        self.assertIsNone(receipt['delivery_error'])
        self.assertIn('resume: unknown (querying receiver offset) / 32 bytes via direct; '
                      '8 bytes/s; ETA 4s', output.getvalue())
        self.assertGreater(rates.rate('box-a'), 0)

    def test_acknowledged_chunk_measures_rate_and_remaining_eta(self) -> None:
        self.drop_chunk = False
        with patch.object(upload, 'CHUNK_SIZE', 8), \
                patch.object(upload, 'transport', return_value='direct'), \
                patch.object(upload.time, 'monotonic', side_effect=(0, 2, 2, 4, 4, 6, 6, 8)), \
                contextlib.redirect_stderr(io.StringIO()) as output:
            upload.upload(self.remote, self.record, self.package)
        self.assertIn('resume: 8 / 32 bytes via direct; 4 bytes/s; ETA 6s', output.getvalue())
        self.assertEqual(rates.rate('box-a'), 4)

    def test_status_uses_discovery_path_and_local_rate_without_extra_transport(self) -> None:
        peer = replace(self.peers[0], path='relay (DERP iad)')
        rates.measured('box-a', 100, 2)
        with patch.object(fleet, 'attempt', return_value=fleet.BoxStatus('box-a')), \
                patch.object(runner, 'run', side_effect=AssertionError('Extra network request')):
            result = fleet.encode(fleet.collect([self.box], [peer])[0])
        self.assertEqual(result['path'], 'relay (DERP iad)')
        self.assertEqual(result['delivery_rate_bytes_s'], 50)
        self.assertEqual(resolver.peer_path({'CurAddr': 'fixture'}), 'direct')

    def test_stale_failed_delivery_cannot_overwrite_concurrent_acceptance(self) -> None:
        def fail(command: str, **kwargs: object) -> runner.Result:
            snapshot.journal().observed(KEY, 'RUNNING', None, '')
            raise TimeoutError()
        self.remote.execute.side_effect = fail
        with patch.object(client, 'remote_for', return_value=self.remote):
            with self.assertRaises(TimeoutError):
                client.resume(KEY)
        self.assertIsNone(snapshot.journal().get(KEY).delivery_error)
        self.assertEqual(snapshot.journal().get(KEY).state, 'RUNNING')


if __name__ == '__main__':
    unittest.main()
