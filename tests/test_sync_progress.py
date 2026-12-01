# Legacy sync progress visibility and throttling independent of holder registration AGE.
# Exercises overlay storage and fleet/list rendering without changing stamped records.
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from rbox import cli, fleet, fleet_columns


class SyncProgressTests(unittest.TestCase):
    def test_progress_updates_idle_without_resetting_age(self) -> None:
        from rbox import sync_progress
        key = 'sync-' + 'a' * 32
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with patch.object(sync_progress.time, 'time', return_value=100), patch.object(
                    sync_progress.time, 'monotonic', return_value=10):
                progress = sync_progress.Progress(root, key)
                progress.update(0)
                progress.update(10)
            with patch.object(sync_progress.time, 'time', return_value=110), patch.object(
                    sync_progress.time, 'monotonic', return_value=20):
                progress.update(20)
            saved = json.loads(progress.path.read_text())
            self.assertEqual(saved['received_bytes'], 30)
            with patch.object(sync_progress.time, 'time', return_value=117):
                value = sync_progress.overlay(root, {'holder': key, 'age': 90, 'holders': [
                    {'job': key, 'repo': 'demo', 'age_s': 90, 'slot': 0, 'kind': 'sync'}]})
            holders = fleet.decode_holders(value['holders'])
            assert holders is not None
            sample = fleet.BoxStatus('box-a', free_gib=20, holder=holders[0], holders=holders)
            self.assertEqual((holders[0].age_s, holders[0].idle_s), (90, 7))
            self.assertIn('90s 7s', cli.free_column(sample))
            self.assertIn('idle 7s', fleet_columns.holder_column(sample))
            self.assertEqual(value['age'], 90)

    def test_old_records_show_unknown_idle(self) -> None:
        holders = fleet.decode_holders([{'job': 'sync-' + 'a' * 32, 'repo': 'demo',
                                        'age_s': 90, 'slot': 0, 'kind': 'sync'}])
        assert holders is not None
        sample = fleet.BoxStatus('box-a', free_gib=20, holder=holders[0], holders=holders)
        self.assertIn('90s unknown', cli.free_column(sample))
        self.assertIn('idle unknown', fleet_columns.holder_column(sample))

    def test_age_grows_while_progress_resets_idle(self) -> None:
        from rbox import sync_progress
        from rbox.scheduling import records
        key = 'sync-' + 'a' * 32
        holder = {'job': key, 'repo': 'demo', 'started': 10, 'slot': 0}
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with patch.object(records, 'live_holders', return_value=[holder]):
                with patch.object(sync_progress.time, 'time', return_value=100):
                    progress = sync_progress.Progress(root, key)
                    progress.update(0)
                for now, age, idle in ((110, 100, 10), (120, 110, 0), (130, 120, 10)):
                    with patch.object(sync_progress.time, 'time', return_value=now):
                        if now == 120:
                            progress.saved = 0
                            progress.update(64)
                        value = sync_progress.overlay(root, records.snapshot(root, 'demo', True))
                    holders = fleet.decode_holders(value['holders'])
                    assert holders is not None
                    self.assertEqual((holders[0].age_s, holders[0].idle_s), (age, idle))
                    self.assertEqual(value['age'], age)
                    self.assertIn(f'{age}s; idle {idle}s', fleet_columns.holder_column(
                        fleet.BoxStatus('box-a', holders=holders)))

    def test_progress_writes_are_throttled(self) -> None:
        from rbox import sync_progress
        with tempfile.TemporaryDirectory() as temporary:
            with patch.object(sync_progress.time, 'monotonic', return_value=10):
                progress = sync_progress.Progress(Path(temporary), 'sync-' + 'a' * 32)
                progress.update(0)
                before = progress.path.read_bytes()
                for _ in range(100):
                    progress.update(1)
                self.assertEqual(progress.path.read_bytes(), before)
            with patch.object(sync_progress.time, 'monotonic', return_value=11):
                progress.update(1)
            self.assertEqual(json.loads(progress.path.read_text())['received_bytes'], 101)
