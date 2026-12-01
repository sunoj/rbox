# Offset-query diagnostics keep historical evidence separate from current wire authority.
# Uses the real journal and uploader with controlled transport replies.
import contextlib
import io
import json
import unittest
from unittest.mock import patch

import test_task_delivery
from rbox import runner
from rbox.delivery import diagnostics, upload
from rbox.tasks import client, snapshot

KEY = test_task_delivery.KEY
CHUNK = 4 * 1024 * 1024


class OffsetEvidenceTests(unittest.TestCase):
    setUp = test_task_delivery.DeliveryTests.setUp
    execute = test_task_delivery.DeliveryTests.execute

    def seed_history(self) -> dict[str, object]:
        history = {'acknowledged': CHUNK, 'wire_total': CHUNK * 2,
                   'wire_digest': 'd' * 64, 'observed_at': 123.0}
        with snapshot.journal().transaction() as connection:
            connection.execute('UPDATE tasks SET delivery_error=? WHERE id=?',
                               (json.dumps({'historical_ack': history}), KEY))
        return history

    def test_failed_query_sends_nothing_and_retains_history_across_failures(self) -> None:
        history = self.seed_history()
        self.remote.execute.side_effect = TimeoutError()
        for _ in range(2):
            with self.assertRaises(TimeoutError) as caught, diagnostics.tracking(KEY), \
                    contextlib.redirect_stderr(io.StringIO()) as output:
                upload.upload(self.remote, self.record, self.package)
            error = snapshot.journal().get(KEY).delivery_error
            self.assertIsNone(error['acknowledged'])
            self.assertEqual(error['historical_ack'], history)
            self.assertIn('current offset unknown', caught.exception.delivery_message)
            self.assertIn('querying receiver offset', output.getvalue())
        self.assertEqual(self.remote.execute.call_count, 2)

    def test_confirmed_four_mib_controls_first_chunk_not_history(self) -> None:
        self.seed_history()
        self.package.write_bytes(b'x' * (CHUNK * 2))
        self.remote.execute.side_effect = [runner.Result(0, b'{"offset":4194304}'), TimeoutError()]
        with self.assertRaises(TimeoutError), diagnostics.tracking(KEY), \
                patch.object(client, 'endpoint', side_effect=lambda *args: args):
            upload.upload(self.remote, self.record, self.package)
        command = self.remote.execute.call_args.args[0]
        self.assertEqual(command[-2:], (str(CHUNK), str(CHUNK)))
        error = snapshot.journal().get(KEY).delivery_error
        self.assertEqual(error['acknowledged'], CHUNK)
        self.assertEqual(error['historical_ack']['wire_digest'], self.record.digest)

    def test_offline_before_selection_reports_payload_unknown_wire_and_history(self) -> None:
        history = self.seed_history()
        with patch.object(client, 'remote_for', side_effect=RuntimeError('box offline')), \
                self.assertRaises(RuntimeError) as caught:
            client.resume(KEY)
        error = snapshot.journal().get(KEY).delivery_error
        self.assertEqual(error['payload_total'], 32)
        self.assertIsNone(error['wire_total'])
        self.assertIsNone(error['wire_digest'])
        self.assertIsNone(error['acknowledged'])
        self.assertEqual(error['historical_ack'], history)
        self.assertIn('wire bytes unknown', caught.exception.delivery_message)

    def test_confirmed_zero_is_explicit_and_replaces_historical_cursor(self) -> None:
        self.seed_history()
        self.remote.execute.side_effect = [runner.Result(0, b'{"offset":0}'), TimeoutError()]
        with self.assertRaises(TimeoutError), diagnostics.tracking(KEY), \
                contextlib.redirect_stderr(io.StringIO()) as output:
            upload.upload(self.remote, self.record, self.package)
        self.assertIn('receiver-confirmed offset 0', output.getvalue())
        self.assertEqual(snapshot.journal().get(KEY).delivery_error['acknowledged'], 0)
