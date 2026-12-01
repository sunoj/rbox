# Fault injection after real sync resources exist, including actual signal delivery.
# Uses real tar children and temporary files; restores handlers and reaps leaked children.
import os
import signal
import subprocess
import tempfile
import unittest
from typing import TextIO
from pathlib import Path
from unittest.mock import patch

from rbox import sync_progress, sync_receive

SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)


class StartupTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.root = self.home / '.rbox'
        self.root.mkdir()
        for sig in SIGNALS:
            self.addCleanup(signal.signal, sig, signal.getsignal(sig))
        home = patch.object(sync_receive.Path, 'home', return_value=self.home)
        home.start()
        self.addCleanup(home.stop)
        self.children: list[subprocess.Popen[bytes]] = []
        self.addCleanup(self.reap)

    def reap(self) -> None:
        for child in self.children:
            if child.poll() is None:
                os.killpg(child.pid, signal.SIGKILL)
            child.wait(timeout=5)
            if child.stdin is not None:
                child.stdin.close()

    def test_real_signal_after_spawn_reaps_owned_child(self) -> None:
        original = subprocess.Popen._execute_child
        for sig in SIGNALS:
            with self.subTest(signal=sig):
                def spawn(child: subprocess.Popen[bytes], *args: object, **kwargs: object) -> None:
                    original(child, *args, **kwargs)
                    self.children.append(child)
                    os.kill(os.getpid(), sig)
                with patch.object(subprocess.Popen, '_execute_child', spawn):
                    self.assertEqual(sync_receive.receive(str(self.home), 'sync-' + 'a' * 32), 1)
                child = self.children[-1]
                self.assertIsNotNone(child.returncode, 'receiver must reap its extraction child')
                with self.assertRaises(ProcessLookupError):
                    os.kill(child.pid, 0)
                self.assertEqual(list((self.root / 'sync-progress').iterdir()), [])

    def test_initial_write_failure_removes_created_temporary(self) -> None:
        for error in (OSError('write failed'), InterruptedError('interrupted write')):
            with self.subTest(error=type(error).__name__):
                def fail_write(value: object, stream: TextIO) -> None:
                    stream.write('{')
                    self.assertTrue(list((self.root / 'sync-progress').glob('*.tmp')))
                    raise error
                with patch.object(sync_progress.json, 'dump', side_effect=fail_write):
                    self.assertEqual(sync_receive.receive(str(self.home), 'sync-' + 'a' * 32), 1)
                self.assertEqual(list((self.root / 'sync-progress').iterdir()), [])

    def test_real_signal_after_initial_rename_removes_final_overlay(self) -> None:
        original = Path.replace
        for sig in SIGNALS:
            with self.subTest(signal=sig):
                def rename(path: Path, target: Path) -> Path:
                    result = original(path, target)
                    self.assertTrue(target.exists())
                    os.kill(os.getpid(), sig)
                    return result
                with patch.object(Path, 'replace', rename):
                    self.assertEqual(sync_receive.receive(str(self.home), 'sync-' + 'a' * 32), 1)
                self.assertEqual(list((self.root / 'sync-progress').iterdir()), [])

    def test_later_write_failure_keeps_previous_overlay_and_removes_temporary(self) -> None:
        progress = sync_progress.Progress(self.root, 'sync-' + 'a' * 32)
        progress.update(0)
        before = progress.path.read_bytes()
        for error in (OSError('write failed'), InterruptedError('interrupted write')):
            with self.subTest(error=type(error).__name__):
                def fail_write(value: object, stream: TextIO) -> None:
                    stream.write('{')
                    raise error
                with patch.object(sync_progress.json, 'dump', side_effect=fail_write):
                    with self.assertRaises(type(error)):
                        progress.update(0)
                self.assertEqual(progress.path.read_bytes(), before)
                self.assertEqual(list(progress.path.parent.iterdir()), [progress.path])

    def test_unsafe_progress_directory_does_not_delete_external_file(self) -> None:
        external = self.home / 'external'
        external.mkdir()
        key = 'sync-' + 'a' * 32
        overlay = external / key
        overlay.write_text('keep')
        (self.root / 'sync-progress').symlink_to(external, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, 'Unsafe sync progress directory'):
            sync_receive.receive(str(self.home), key)
        self.assertEqual(overlay.read_text(), 'keep')
