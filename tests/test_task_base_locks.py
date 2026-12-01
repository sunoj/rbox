# Cross-process lock probes for retained bases and reconstruction/eviction exclusion.
# Uses temporary directories and stdlib subprocesses only, with no box or worker execution.
import os
import fcntl
import shutil
import select
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import test_stamp_tasks
from rbox.delivery import bases, delta, reconstruct
from rbox.tasks.files import digest
from rbox.tasks import receive


class BaseLockTests(unittest.TestCase):
    setUp = test_stamp_tasks.StampTaskTests.setUp

    def probe(self, directory: Path) -> int:
        source = ('import fcntl,os,sys\n'
                  'fd=os.open(sys.argv[1],os.O_RDONLY)\n'
                  'try: fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)\n'
                  'except BlockingIOError: sys.exit(75)\n')
        return subprocess.run([sys.executable, '-I', '-c', source, str(directory)],
                              capture_output=True, timeout=10, check=False).returncode

    def test_reconstruction_holds_base_lock_until_verified_output_is_complete(self) -> None:
        root = self.root / 'inbox'
        base = self.root / 'base'
        payload = self.root / 'payload'
        patch_file = self.root / 'delta'
        base.write_bytes(os.urandom(32768))
        payload.write_bytes(b'changed' + base.read_bytes())
        expected = digest(base)
        bases.retain_base(root, base, 'demo', expected)
        delta.make_delta(base, payload, patch_file)
        original = delta.apply_delta
        probes = []

        def rebuild(*arguments: object) -> None:
            probes.append(self.probe(root / 'bases'))
            original(*arguments)
            probes.append(self.probe(root / 'bases'))

        with patch.object(reconstruct, 'apply_delta', side_effect=rebuild):
            self.assertTrue(reconstruct.reconstruct_payload(root, 'a' * 32, digest(payload),
                                                           patch_file, expected, payload.stat().st_size))
        self.assertEqual(probes, [75, 75])
        self.assertEqual(self.probe(root / 'bases'), 0)

    def test_retention_and_cleanup_hold_the_same_directory_lock(self) -> None:
        root = self.root / 'inbox'
        package = self.root / 'payload'
        package.write_bytes(b'fixture')
        original = bases.base_files
        probes = []

        def files(directory: Path) -> list[Path]:
            probes.append(self.probe(directory))
            return original(directory)

        with patch.object(bases, 'base_files', side_effect=files):
            bases.retain_base(root, package, 'demo', digest(package))
            bases.clean_bases(root, float('inf'), '', False, 0)
        self.assertEqual(probes, [75, 75])
        self.assertEqual(self.probe(root / 'bases'), 0)

    def test_base_store_refuses_symlink_repository_and_digest(self) -> None:
        root = self.root / 'inbox'
        package = self.root / 'payload'
        package.write_bytes(b'fixture')
        outside = self.root / 'outside'
        outside.mkdir()
        with bases.base_lock(root) as directory:
            (directory / 'demo').symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, 'symlink'):
            bases.retain_base(root, package, 'demo', digest(package))
        self.assertEqual(list(outside.iterdir()), [])
        with self.assertRaisesRegex(ValueError, 'digest'):
            bases.find_base(root / 'bases', '../outside')

    def test_delta_waiter_rechecks_acceptance_after_previous_accept_removes_staging(self) -> None:
        root = self.root / '.rbox/inbox'
        original = fcntl.flock
        receipt = {'state': 'QUEUED'}

        def removed(descriptor: int, operation: int) -> None:
            if operation == fcntl.LOCK_EX:
                for staging in root.parent.glob('sync.task-*'):
                    shutil.rmtree(staging)
            original(descriptor, operation)

        with patch.object(receive, 'inspect', side_effect=[{'state': 'MISSING'}, receipt]), \
                patch.object(reconstruct.fcntl, 'flock', side_effect=removed):
            result = reconstruct.delta_request('delta-offset', root, 'a' * 32, 'b' * 64,
                                               ['32', 'c' * 64])
        self.assertEqual(result, receipt)
        self.assertEqual(list(root.parent.glob('sync.task-*')), [])

    def test_waiting_for_full_staging_never_holds_base_lock(self) -> None:
        root = self.root / '.rbox/inbox'
        base = self.root / 'base'
        payload = self.root / 'payload'
        patch_file = self.root / 'delta'
        base.write_bytes(b'base fixture')
        payload.write_bytes(b'new fixture')
        bases.retain_base(root, base, 'demo', digest(base))
        delta.make_delta(base, payload, patch_file)
        source = '''import sys
from contextlib import contextmanager
from pathlib import Path
from rbox.tasks import receive
from rbox.delivery.reconstruct import reconstruct_payload
original = receive.partial
@contextmanager
def waiting(*args, **kwargs):
    print('partial', flush=True)
    with original(*args, **kwargs) as package:
        yield package
receive.partial = waiting
root, key, expected, patch, base, size = sys.argv[1:]
assert reconstruct_payload(Path(root), key, expected, Path(patch), base, int(size))
'''
        with receive.partial(root, 'a' * 32, digest(payload), payload.stat().st_size):
            process = subprocess.Popen([sys.executable, '-c', source, str(root), 'a' * 32,
                                        digest(payload), str(patch_file), digest(base),
                                        str(payload.stat().st_size)], stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE)
            try:
                ready = bool(select.select([process.stdout], [], [], 10)[0])
                marker = process.stdout.readline() if ready else b''
                locked = self.probe(root / 'bases')
            except BaseException:
                process.kill()
                process.communicate(timeout=10)
                raise
        output, errors = process.communicate(timeout=10)
        self.assertEqual(marker, b'partial\n', output + errors)
        self.assertEqual(process.returncode, 0, errors)
        self.assertEqual(locked, 0, 'reconstruction must acquire full staging before the base lock')

    def test_delta_staging_never_shares_a_full_payload_staging_lock(self) -> None:
        # Swapped expected/wire digests across two requests for one task must not alias locks.
        key, expected, wire = 'a' * 32, 'b' * 64, 'c' * 64
        inbox = self.root / '.rbox/inbox'
        full = inbox.parent / f'sync.task-{key}-{wire}'
        full.mkdir(parents=True)
        module = ('from pathlib import Path; from rbox.delivery.reconstruct import delta_request; '
                  'import sys, json; print(json.dumps(delta_request(sys.argv[1], Path(sys.argv[2]), '
                  'sys.argv[3], sys.argv[4], sys.argv[5:])))')
        environment = {**os.environ, 'PYTHONPATH': str(Path(__file__).resolve().parents[1])}
        with (full / 'lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                result = subprocess.run([sys.executable, '-c', module, 'delta-offset', str(inbox), key,
                                         expected, '1', wire], capture_output=True, timeout=10,
                                        env=environment)
            except subprocess.TimeoutExpired:
                self.fail('delta staging blocked on the full-payload staging lock')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(b'"offset": 0', result.stdout)
        self.assertEqual([path.name for path in inbox.parent.glob(f'sync.task-delta-{key}-*')],
                         [f'sync.task-delta-{key}-{wire}'])
