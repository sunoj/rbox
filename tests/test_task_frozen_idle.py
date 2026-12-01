# Old frozen LOCAL_PENDING archives use today's inlined receiver without identity changes.
# Real archived runtime, isolated receiver and journal; worker launch is disabled by the harness.
import io
import shlex
import tarfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import test_stamp_tasks
import test_task_delta
from rbox import ensure
from rbox.tasks import client, snapshot
from rbox.tasks.files import digest

ROOT = Path(__file__).resolve().parents[1]


def old_runtime(target: tarfile.TarFile) -> None:
    """A runtime frozen before the idle reader existed; built from the tree, not Git history."""
    for top in ('rbox', 'bootstrap'):
        for path in sorted((ROOT / top).rglob('*')):
            relative = path.relative_to(ROOT).as_posix()
            if path.is_file() and '__pycache__' not in path.parts and relative != 'rbox/idle_read.py':
                target.add(path, arcname='runtime/' + relative, recursive=False)


class FrozenIdleTests(unittest.TestCase):
    setUp = test_stamp_tasks.StampTaskTests.setUp
    freeze = test_stamp_tasks.StampTaskTests.freeze
    execute = test_task_delta.DeltaProtocolTests.execute

    def test_old_pending_archive_gets_new_receiver_without_refreeze(self) -> None:
        with patch.object(snapshot, 'runtime', side_effect=old_runtime):
            key, payload = self.freeze()
        before = snapshot.journal().get(key)
        self.assertEqual(before.state, 'LOCAL_PENDING')
        with tarfile.open(fileobj=io.BytesIO(payload)) as archive:
            self.assertNotIn('runtime/rbox/idle_read.py', archive.getnames())
        source = shlex.split(client.endpoint('offset', before, str(len(payload))))[2]
        self.assertIn('CHUNK_IDLE_TIMEOUT = 60.0', source)
        self.operations, self.offsets = [], []
        self.drop = self.evict = False
        self.inbox = self.root / '.rbox/inbox'
        self.inbox.parent.mkdir()
        (self.inbox.parent / 'stamp').write_text(ensure.stamp(self.box))
        remote = Mock()
        remote.peer = self.peers[0]
        remote.execute.side_effect = self.execute
        with patch.object(client, 'remote_for', return_value=remote):
            receipt = client.resume(key)
        self.assertEqual(receipt['state'], 'QUEUED')
        after = snapshot.journal().get(key)
        self.assertEqual(after.spec, before.spec)
        self.assertEqual(after.digest, before.digest)
        package = snapshot.task_directory(key) / 'payload.tar'
        self.assertEqual(package.read_bytes(), payload)
        self.assertEqual(digest(package), before.digest)
