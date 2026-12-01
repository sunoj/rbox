# Regression coverage for undecodable journal rows across CLI, delivery and worker scans.
# Uses scratch SQLite journals and mocked transport only; never contacts a build box.
import contextlib
import io
import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from rbox import cli, local_task_retention
from rbox.delivery import selection
from rbox.results import sender
from rbox.tasks import snapshot
from rbox.tasks.model import Spec


class JournalIsolationTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        environment = patch.dict(os.environ, {'XDG_STATE_HOME': temporary.name})
        environment.start()
        self.addCleanup(environment.stop)
        self.database = snapshot.journal()
        self.bad = Spec('a' * 32, 'box-a', 'builder', 'demo', 'b' * 40,
                        ('true',), (), 1, 'c' * 64, 0, 1)
        self.database.accept(self.bad, 'd' * 64, 'SUCCEEDED')
        self.good = self.database.accept(replace(self.bad, id='e' * 32), 'f' * 64, 'LOCAL_PENDING')
        self.corrupt(replace(self.bad, version=2).encode())
        self.reason = f'task {self.bad.id}: spec version 2 is not supported (this release reads version 1)'

    def corrupt(self, encoded: str) -> None:
        with self.database.transaction() as connection:
            connection.execute('UPDATE tasks SET spec=? WHERE id=?', (encoded, self.bad.id))

    def command(self, *args: str) -> tuple[int, str, str]:
        with contextlib.redirect_stdout(io.StringIO()) as out, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            code = cli.main(list(args))
        return code, out.getvalue(), err.getvalue()

    def test_resume_selection_falls_back_to_full_upload(self) -> None:
        package = snapshot.task_directory(self.good.spec.id) / 'payload.tar'
        with contextlib.redirect_stderr(io.StringIO()) as err, \
                patch('rbox.delivery.selection.upload.upload', return_value={'accepted': True}) as upload:
            from types import SimpleNamespace
            remote = SimpleNamespace(box=SimpleNamespace(trust='high'))
            result = selection.deliver_payload(remote, self.good, package, [])
        self.assertEqual(result, {'accepted': True})
        upload.assert_called_once_with(remote, self.good, package)
        self.assertEqual(err.getvalue().count(self.reason), 1)

    def test_inventory_text_and_json_report_both_rows(self) -> None:
        for options in ((), ('--json',)):
            code, output, error = self.command('tasks', *options)
            self.assertEqual(code, 0)
            self.assertIn(self.good.spec.id, output)
            self.assertIn(self.bad.id, output)
            self.assertEqual(error.count(self.reason), 1)
            if options:
                bad = next(row for row in json.loads(output) if row['id'] == self.bad.id)
                self.assertEqual(bad, {'id': self.bad.id, 'state': 'SUCCEEDED', 'error': self.reason})
            else:
                self.assertIn('undecodable: ' + self.reason, output)

    def test_filtered_inventory_survives_damaged_json(self) -> None:
        self.corrupt('{broken')
        code, output, error = self.command('tasks', '--repo', 'demo', '--json')
        self.assertEqual(code, 0)
        self.assertIn(self.good.spec.id, output)
        self.assertIn(self.bad.id, output)
        self.assertIn('spec', error)

    def test_retention_preserves_bad_payload_and_prunes_discarded(self) -> None:
        paths = []
        for key in (self.bad.id, self.good.spec.id):
            path = snapshot.task_directory(key) / 'payload.tar'
            path.parent.mkdir(parents=True)
            path.write_bytes(b'payload')
            paths.append(path)
        self.database.update(self.good.spec.id, state='DISCARDED')
        with contextlib.redirect_stderr(io.StringIO()) as err:
            local_task_retention.prune()
        self.assertTrue(paths[0].exists())
        self.assertFalse(paths[1].exists())
        self.assertEqual(err.getvalue().count(self.reason), 1)

    def test_box_scans_skip_and_rate_limit_across_store_instances(self) -> None:
        for state, method in (('SUCCEEDED', 'completed'), ('QUEUED', 'active')):
            with self.database.transaction() as connection:
                connection.execute('UPDATE tasks SET state=?', (state,))
            with contextlib.redirect_stderr(io.StringIO()) as err:
                for _ in range(3):
                    records = getattr(snapshot.journal(), method)()
                    self.assertEqual([record.spec.id for record in records], [self.good.spec.id])
            self.assertLessEqual(err.getvalue().count(self.reason), 1)
            if state == 'SUCCEEDED':
                self.assertEqual(err.getvalue().count(self.reason), 1)

    def test_sender_delivers_valid_task_despite_bad_row(self) -> None:
        self.database.update(self.good.spec.id, state='SUCCEEDED')
        with patch.object(sender, 'service_identity'), patch.object(sender, 'pause'), \
                patch.object(sender, 'stopped', side_effect=[False, False, True]), \
                patch.object(sender, 'deliver') as deliver, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            sender.send(self.database.path.parent)
        self.assertEqual(deliver.call_args.args[1].spec.id, self.good.spec.id)
        self.assertEqual(deliver.call_count, 1)
        self.assertEqual(err.getvalue().count(self.reason), 1)

    def test_single_task_commands_fail_precisely(self) -> None:
        for command in ('task', 'resume', 'task-log'):
            code, _, error = self.command(command, self.bad.id)
            self.assertNotEqual(code, 0)
            self.assertIn(self.reason, error)

    def test_decode_errors_name_field_and_value(self) -> None:
        for field, value in (('version', 2), ('repo', 'bad/repo'), ('jobs', -1),
                             ('head', 'wrong'), ('user', 'root'), ('command', [])):
            raw = json.loads(self.bad.encode())
            raw[field] = value
            with self.subTest(field=field), self.assertRaises(ValueError) as raised:
                Spec.decode(json.dumps(raw))
            self.assertIn(field, str(raised.exception))
            self.assertIn(str(value), str(raised.exception))
        self.corrupt('{broken')
        with self.assertRaises(ValueError) as raised:
            self.database.get(self.bad.id)
        self.assertIn(self.bad.id, str(raised.exception))
        self.assertIn('spec', str(raised.exception))
        self.assertIn('{broken', str(raised.exception))

    def test_existing_bad_row_cannot_be_accepted_again(self) -> None:
        with self.assertRaisesRegex(ValueError, 'version 2'):
            self.database.accept(self.bad, 'd' * 64, 'LOCAL_PENDING')
