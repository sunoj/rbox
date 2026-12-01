# Queued-task receipts, live holder inventory and immediate lock-wait output.
# Uses real SQLite journals and mocked identities in isolated managed homes; no network.
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from rbox import cli, config, fleet, pick, scheduling
from rbox.panel import view
from rbox.scheduling import records
from rbox.tasks import client, receive
from rbox.tasks.model import Spec
from rbox.tasks.store import Store

A, B, C = (letter * 32 for letter in 'abc')
HASH = 'd' * 64


class SlotVisibility(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / '.rbox'
        self.inbox = self.root / 'inbox'
        self.database = Store(self.inbox / 'tasks.sqlite')
        self.spec = Spec(A, 'box-a', 'builder', 'repo-a', 'e' * 40, ('true',), (), 1, HASH, 0, 1)
        for key, repo in ((A, 'repo-a'), (B, 'repo-b'), (C, 'repo-c')):
            with patch('rbox.tasks.store.boot_id', return_value='boot-a'):
                self.database.accept(replace(self.spec, id=key, repo=repo), HASH, 'QUEUED', 'boot-a')
            (self.inbox / 'objects' / key / 'runtime').mkdir(parents=True)

    def test_slots_default_validate_and_stamp_capacity_changes(self) -> None:
        from rbox import ensure
        box = config.parse_box({'name': 'box-a'})
        self.assertEqual(box.slots, 1)
        self.assertEqual(ensure.stamp(box), ensure.stamp(replace(box, slots=1)))
        self.assertNotEqual(ensure.stamp(box), ensure.stamp(replace(box, slots=2)))
        for value in (True, 0, -1, 1.5, '2'):
            with self.assertRaisesRegex(ValueError, 'slots'):
                config.parse_box({'name': 'box-a', 'slots': value})

    def test_queued_receipt_names_active_and_earlier_queued_tasks(self) -> None:
        self.database.update(A, state='RUNNING')
        with patch.object(receive, 'kick'):
            value = receive.inspect(self.inbox, C, HASH, 0)
        self.assertEqual(value['queue_position'], 3)
        self.assertEqual([(r['id'], r['repo'], r['state']) for r in value['ahead']],
                         [(A, 'repo-a', 'RUNNING'), (B, 'repo-b', 'QUEUED')])
        self.assertTrue(all(r['age_s'] >= 0 for r in value['ahead']))

    def test_queued_wait_timeout_keeps_position_and_holders_ahead(self) -> None:
        self.database.update(A, state='RUNNING')
        self.database.update(B, binding='["box-a","fixture"]')
        with patch.object(receive, 'kick'):
            raw = receive.inspect(self.inbox, B, HASH, 0)
        with patch.object(client, 'journal', return_value=self.database), \
                patch.object(client, 'task_directory', return_value=self.inbox / 'objects' / B), \
                patch.object(client, 'remote_for'), patch.object(client, 'query', return_value=raw):
            value, code = client.observe(B, True, 0.05)
        self.assertEqual(code, 124)
        self.assertEqual(value['state'], 'QUEUED')
        self.assertEqual(value['queue_position'], 2)
        self.assertEqual(value['ahead'][0]['id'], A)

    def test_waiting_counts_inbox_and_legacy_waiters(self) -> None:
        self.database.update(A, state='RUNNING')
        self.database.update(C, state='SUCCEEDED')
        (self.root / 'queue').mkdir()
        (self.root / 'queue' / ('f' * 32)).write_text(json.dumps({'repo': 'repo-d'}))
        with patch.object(records, 'alive', return_value=True):
            sample = records.snapshot(self.root, '', False)
        self.assertEqual(sample['waiting'], 2)
        (self.root / 'queue' / ('f' * 32)).unlink()
        self.assertEqual(records.snapshot(self.root, '', False)['waiting'], 1)

    def test_all_holders_free_capacity_and_panel_are_visible(self) -> None:
        (self.root / 'slots').write_text('3')
        for index, key in enumerate((A, B)):
            path = self.root / 'holder' if index == 0 else self.root / 'holders' / str(index)
            records.write(self.root, path, {'job': key, 'repo': 'repo-' + key[0], 'slot': index,
                                          'pid': 42, 'identity': 'fixture',
                                          'started': records.time.time() - 9})
        with patch.object(records, 'identity', return_value='fixture'):
            value = records.snapshot(self.root, '', True)
            detail = records.holder_detail(self.root)
        self.assertEqual(value['free_slots'], 1)
        self.assertEqual(len(value['holders']), 2)
        for key in (A, B):
            self.assertIn(key, detail)
        holders = fleet.decode_holders(value['holders'])
        box = fleet.BoxStatus('box-a', online=True, free_gib=20, probe='ok',
                              holders=holders, slots=3, free_slots=1)
        for text in (cli.free_column(box), str(view.row(box))):
            self.assertIn(A, text)
            self.assertIn(B, text)
            self.assertIn('1/3', text)

    def test_pick_treats_free_slots_as_idle_capacity(self) -> None:
        box = config.Box(config.BoxName('box-a'), slots=2)
        metadata = {'warm': False, 'wait': -1, 'free_slots': 1,
                    'holders': [{'slot': 0, 'kind': 'task', 'job': A, 'repo': 'repo-a', 'age_s': 2}]}
        from rbox import runner
        response = ('1\n0.5\n4\n31457280\n\n' + json.dumps(metadata) + '\n').encode()
        with patch.object(pick.Remote, 'execute', return_value=runner.Result(0, response)), \
                patch.object(pick, 'readiness', return_value='ok'):
            self.assertFalse(pick.probe(box, None).busy)
            self.assertTrue(pick.probe(box, None, 'repo-a').busy)
