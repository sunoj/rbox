# Regression coverage for cheap retention sweeps and best-effort post-accept cleanup.
# Uses real journals and CLI delivery with synthetic filesystem fixtures and injected failures.
import contextlib
import io
import sqlite3
import unittest
from unittest.mock import Mock, patch

import test_local_task_retention
from rbox import local_task_retention as retention
from rbox.tasks import client, snapshot
from rbox.tasks.store import Store


class RetentionCostTests(unittest.TestCase):
    setUp = test_local_task_retention.LocalRetentionTests.setUp
    task = test_local_task_retention.LocalRetentionTests.task
    freeze = test_local_task_retention.LocalRetentionTests.freeze

    def test_prune_never_hashes_retained_archives(self) -> None:
        packages = [self.task(number) for number in range(1, 7)]
        with patch('hashlib.file_digest', side_effect=AssertionError('Retention read payload bytes')):
            retention.prune()
        self.assertEqual([path.exists() for path in packages], [False, False, True, True, True, True])

    def test_metadata_only_tasks_skip_locks_and_per_task_journal_access(self) -> None:
        packages = [self.task(number, compressed=True) for number in range(1, 9)]
        retention.prune()
        self.assertFalse(any(path.exists() for path in packages))
        database = snapshot.journal()
        with patch.object(retention, 'artifact_lock', side_effect=AssertionError('Unnecessary lock')), \
                patch.object(Store, 'get', side_effect=AssertionError('Unnecessary task read')), \
                patch.object(snapshot, 'journal', return_value=database) as opened:
            retention.prune()
        opened.assert_called_once_with()

    def test_metadata_only_latest_binding_still_excludes_older_bases(self) -> None:
        old = self.task(1, binding='old')
        newest = self.task(2, binding='new')
        newest.unlink()
        (newest.parent / 'delta-fixture').unlink()
        retention.prune()
        self.assertFalse(old.exists())
        self.assertTrue((newest.parent / 'spec.json').exists())

    def test_cleanup_exceptions_cannot_reject_a_durably_accepted_submission(self) -> None:
        for error in (sqlite3.OperationalError('private database error'),
                      RuntimeError('private failure\nsecond private line')):
            with self.subTest(error=type(error).__name__), \
                    patch.object(retention, 'prune', side_effect=error), \
                    contextlib.redirect_stderr(io.StringIO()) as diagnostic:
                key, payload = self.freeze()
            self.assertEqual(snapshot.journal().get(key).state, 'LOCAL_PENDING')
            self.assertTrue(payload)
            self.assertEqual(diagnostic.getvalue(),
                             'submit: local task cleanup failed; accepted task retained\n')

    def test_broken_diagnostic_stream_cannot_reject_accepted_submission(self) -> None:
        stream = Mock()
        stream.write.side_effect = RuntimeError('broken diagnostic stream')
        with patch.object(retention, 'prune', side_effect=RuntimeError('cleanup failed')), \
                patch.object(snapshot.sys, 'stderr', stream):
            key, _ = self.freeze()
        self.assertEqual(snapshot.journal().get(key).state, 'LOCAL_PENDING')

    def test_discarded_resume_refuses_before_payload_or_transport_access(self) -> None:
        package = self.task(1, 'DISCARDED')
        for removed in (False, True):
            if removed:
                package.unlink()
            with self.subTest(payload_removed=removed), patch.object(client, 'remote_for',
                    side_effect=AssertionError('Discarded task contacted remote')):
                with self.assertRaisesRegex(ValueError, '^Discarded task cannot be delivered$'):
                    client.resume(package.parent.name)


if __name__ == '__main__':
    unittest.main()
