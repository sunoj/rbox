# Regression coverage for legacy sync startup, empty input and runtime budgets.
# Uses hermetic checkout shells and stdlib mocks; no remote connections.
import signal
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from rbox import cli, fleet, fleet_columns, sync_receive, transfer
from sync_idle_support import SyncFixture


class RuntimeTests(unittest.TestCase):
    def test_checkout_uses_current_budgets(self) -> None:
        with patch.object(transfer, 'SYNC_TIMEOUT', 12), patch.object(sync_receive, 'SYNC_IDLE', 3):
            source = transfer.checkout('~/tree', 'a' * 40)
        self.assertIn('sync_idle_seconds=3', source)
        self.assertIn('sys.argv[2], 3, 12)', source)

    def test_script_resolves_current_defaults(self) -> None:
        with patch.object(sync_receive, 'SYNC_OVERALL', 12), patch.object(sync_receive, 'SYNC_IDLE', 3):
            source = sync_receive.script('sync-' + 'a' * 32)
        self.assertIn('sys.argv[2], 3, 12)', source)

    def test_startup_failures_remove_progress(self) -> None:
        for error in (OSError('tar unavailable'), InterruptedError('startup signal')):
            with self.subTest(error=type(error).__name__), tempfile.TemporaryDirectory() as directory:
                home = Path(directory)
                (home / '.rbox').mkdir()
                with patch.object(sync_receive.Path, 'home', return_value=home), \
                        patch.object(sync_receive.signal, 'signal'), \
                        patch.object(sync_receive.subprocess, 'Popen', side_effect=error):
                    self.assertEqual(sync_receive.receive(directory, 'sync-' + 'a' * 32), 1)
                self.assertEqual(list((home / '.rbox/sync-progress').glob('*')), [])

    def test_signal_during_progress_startup_is_handled(self) -> None:
        with patch.object(sync_receive.signal, 'signal'), patch.object(
                sync_receive, 'Progress',
                side_effect=lambda *args: sync_receive.cancelled(signal.SIGTERM, None)):
            self.assertEqual(sync_receive.receive('/unused', 'sync-' + 'a' * 32), 1)

    def test_free_slot_has_no_idle_value(self) -> None:
        sample = fleet.BoxStatus('box-a', free_gib=20, holders=(), slots=1, free_slots=1)
        self.assertIn('0s - ', cli.free_column(sample))
        self.assertNotIn('unknown', cli.free_column(sample))
        self.assertEqual(fleet_columns.holder_column(sample), '')


class EmptyArchiveTests(SyncFixture):
    def test_empty_stream_preserves_warm_checkout_even_when_tar_succeeds(self) -> None:
        destination = self.home / 'tree'
        destination.mkdir()
        for args in (['init', '-q'], ['config', 'user.name', 'Fixture'],
                     ['config', 'user.email', 'fixture@example.invalid']):
            subprocess.run(['git', '-C', str(destination), *args], check=True)
        tracked = destination / 'file'
        tracked.write_text('committed\n')
        subprocess.run(['git', '-C', str(destination), 'add', 'file'], check=True)
        subprocess.run(['git', '-C', str(destination), 'commit', '-qm', 'fixture'], check=True)
        head = subprocess.check_output(['git', '-C', str(destination), 'rev-parse', 'HEAD']).decode().strip()
        tracked.write_text('local edits\n')
        untracked = destination / 'untracked'
        untracked.write_text('keep\n')
        self.tool('tar', 'cat >/dev/null\nexit 0')
        self.tool('git', f'exec {subprocess.check_output(["which", "git"]).decode().strip()} "$@"')
        child = self.start_script(transfer.checkout('~/tree', head, repo='demo'))
        _, stderr = child.communicate(b'', timeout=10)
        self.assertNotEqual(child.returncode, 0, stderr)
        self.assertEqual(tracked.read_text(), 'local edits\n')
        self.assertEqual(untracked.read_text(), 'keep\n')
        self.assertFalse((self.root / 'holder').exists())
        self.assertEqual(list(self.root.glob('sync.*')), [])
