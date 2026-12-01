# Identity-change diagnostics for classification, delivery and refused task retirement.
# Uses fixture journals and substituted transports without changing retry decisions.
import unittest
from unittest.mock import patch

import test_task_retirement
from rbox import task_admin
from rbox.delivery import diagnostics
from rbox.tasks import client

KEY = test_task_retirement.KEY
MESSAGE = ('box identity changed since binding (old/new identity unavailable); '
           'the original instance cannot be fenced')


class IdentityClassificationTests(unittest.TestCase):
    setUp = test_task_retirement.RetirementTests.setUp
    attempted = test_task_retirement.RetirementTests.attempted
    execute = test_task_retirement.RetirementTests.execute

    def error(self) -> RuntimeError:
        return RuntimeError('Box identity changed during operation; retry after ensure')

    def test_classifier_names_identity_change_without_retry_advice(self) -> None:
        error = self.error()
        self.assertEqual(client.observation_error(error), {
            'classification': 'identity changed', 'message': MESSAGE})
        self.assertFalse(client.transient(error))

    def test_delivery_diagnostics_preserve_error_and_record_identity_change(self) -> None:
        self.attempted()
        before = self.database.get(KEY)
        error = self.error()
        with self.assertRaises(RuntimeError) as caught:
            with diagnostics.tracking(KEY):
                raise error
        self.assertIs(caught.exception, error)
        self.assertIn(MESSAGE, error.delivery_message)
        self.assertNotIn('use resume', error.delivery_message)
        after = self.database.get(KEY)
        self.assertEqual(after.delivery_error['classification'], 'identity changed')
        self.assertEqual(after.state, before.state)
        self.assertEqual(after.binding, before.binding)

    def test_discard_and_rebind_still_refuse_without_changing_journal(self) -> None:
        self.attempted()
        self.remote.execute.side_effect = self.error()
        before = self.database.get(KEY)
        with patch.object(client, 'remote_for', return_value=self.remote):
            for operation in ('discard', 'rebind'):
                with self.subTest(operation=operation), self.assertRaises(ValueError) as caught:
                    if operation == 'discard':
                        task_admin.discard(self.database, KEY)
                    else:
                        task_admin.rebind(self.database, KEY, self.other)
                self.assertIn(MESSAGE, str(caught.exception))
                self.assertIn('mutation refused', str(caught.exception))
                self.assertEqual(self.database.get(KEY), before)
