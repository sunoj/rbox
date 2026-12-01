# Hermetic delta protocol regressions over real archives, journals and isolated receiver processes.
# Covers interrupted uploads, base loss, digest refusal and unchanged acceptance identities.
import hashlib
import io
import json
import os
import shlex
import sys
import subprocess
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

import test_stamp_tasks
from rbox import ensure, runner
from rbox.delivery import bases, delta, selection, upload
from rbox.tasks import client, receive, snapshot
from rbox.tasks.files import digest


class DeltaProtocolTests(unittest.TestCase):
    setUp = test_stamp_tasks.StampTaskTests.setUp
    freeze = test_stamp_tasks.StampTaskTests.freeze

    def execute(self, command: str, *, data: bytes | None = None,
                timeout: float = runner.REMOTE_TIMEOUT) -> runner.Result:
        if command == 'cat /proc/sys/kernel/random/boot_id':
            return runner.Result(0, b'boot-a')
        if command == 'cat "$HOME/.rbox/stamp" 2>/dev/null || true':
            return runner.Result(0, ensure.stamp(self.box).encode())
        argv = shlex.split(command)
        operation = argv[3]
        self.operations.append(operation)
        if operation == 'delta-chunk':
            self.offsets.append(int(argv[8]))
            if self.drop:
                self.drop = False
                raise ConnectionResetError('fixture interrupted upload')
        if operation == 'delta-accept' and self.evict:
            with bases.base_lock(self.inbox) as directory:
                for path in bases.base_files(directory):
                    path.unlink()
        argv[0] = sys.executable
        argv.insert(1, '-I')
        argv[3] = argv[3].replace('from rbox.tasks.files import boot_id', 'boot_id = lambda: "boot-a"')
        argv[3] = argv[3].replace('\nif __name__ == "__main__":',
                                '\nkick = lambda *args: None\nif __name__ == "__main__":')
        return runner.run(argv, data=data, timeout=timeout)

    def prepare(self) -> tuple[str, bytes, str]:
        self.operations: list[str] = []
        self.offsets: list[int] = []
        self.drop = False
        self.evict = False
        root = self.root / '.rbox'
        root.mkdir()
        (root / 'stamp').write_text(ensure.stamp(self.box))
        self.inbox = root / 'inbox'
        self.remote = Mock()
        self.remote.peer = self.peers[0]
        self.remote.execute.side_effect = self.execute
        base, _ = self.freeze()
        with patch.object(client, 'remote_for', return_value=self.remote):
            client.resume(base)
        key, payload = self.freeze()
        self.operations.clear()
        return key, payload, snapshot.journal().get(base).digest

    def test_equal_wire_payload_digest_refuses_both_receivers_and_client_uses_full(self) -> None:
        key, _, base = self.prepare()
        record = snapshot.journal().get(key)
        source = shlex.split(client.endpoint('delta-offset', record))[2]
        module = ('from pathlib import Path; from rbox.delivery.reconstruct import delta_request; '
                  'import sys; delta_request(sys.argv[1], Path(sys.argv[2]), '
                  'sys.argv[3], sys.argv[4], sys.argv[5:])')
        expected = hashlib.sha256(b'x').hexdigest()
        staging = self.inbox.parent / f'sync.task-{key}-{expected}'
        staging.mkdir()
        (staging / 'delta').write_bytes(b'x')
        for operation in ('delta-offset', 'delta-chunk', 'delta-accept'):
            args = ['1', expected]
            if operation == 'delta-chunk':
                args += ['0', '1']
            elif operation == 'delta-accept':
                args += [base, '1', 'boot-a']
            for mode in ('module', 'standalone'):
                with self.subTest(operation=operation, mode=mode):
                    command = ([sys.executable, '-c', module, operation, str(self.inbox), key,
                                expected, *args] if mode == 'module' else
                               [sys.executable, '-I', '-c', source, operation, key, expected, *args])
                    result = subprocess.run(command, input=b'x', capture_output=True, timeout=5)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(b'delta digest equals payload digest', result.stderr)
        with patch.object(selection, 'digest', return_value=record.digest), \
                patch.object(client, 'remote_for', return_value=self.remote):
            self.assertEqual(client.resume(key)['state'], 'QUEUED')
        self.assertEqual(self.operations[-3:], ['offset', 'chunk', 'accept'])

    def test_delta_roundtrip_through_isolated_acceptance(self) -> None:
        key, payload, base = self.prepare()
        def checked(command: str, **kwargs: object) -> runner.Result:
            if command.startswith('python3 -c') and shlex.split(command)[3] == 'delta-accept':
                self.assertTrue(snapshot.journal().get(key).accept_sent)
            return self.execute(command, **kwargs)
        self.remote.execute.side_effect = checked
        with patch.object(client, 'remote_for', return_value=self.remote):
            receipt = client.resume(key)
        self.assertEqual(self.operations, ['inspect', 'delta-bases', 'delta-offset',
                                           'delta-chunk', 'delta-accept'])
        self.assertEqual(receipt['state'], 'QUEUED')
        self.assertEqual(receipt['payload_hash'], hashlib.sha256(payload).hexdigest())
        with bases.base_lock(self.inbox) as directory:
            retained = bases.find_base(directory, receipt['payload_hash'])
            self.assertIsNotNone(retained)
            self.assertEqual(retained.read_bytes(), payload)
        self.assertTrue((snapshot.task_directory(key) / f'delta-{base}').is_file())

    def test_evicted_base_falls_back_in_same_resume(self) -> None:
        key, _, _ = self.prepare()
        self.evict = True
        with patch.object(client, 'remote_for', return_value=self.remote):
            receipt = client.resume(key)
        self.assertEqual(receipt['state'], 'QUEUED')
        self.assertEqual(self.operations[-4:], ['delta-accept', 'offset', 'chunk', 'accept'])
        self.assertEqual(snapshot.journal().get(key).attempts, 0)

    def test_resumed_delta_starts_at_acknowledged_offset_after_lost_ack(self) -> None:
        key, _, _ = self.prepare()
        original = self.execute
        lost = False

        def execute(command: str, **kwargs: object) -> runner.Result:
            nonlocal lost
            result = original(command, **kwargs)
            if command.startswith('python3 -c') and shlex.split(command)[3] == 'delta-chunk' and not lost:
                lost = True
                raise ConnectionResetError('fixture lost acknowledgement')
            return result

        self.remote.execute.side_effect = execute
        with patch.object(client, 'remote_for', return_value=self.remote), \
                patch.object(upload, 'CHUNK_SIZE', 1024):
            with self.assertRaises(ConnectionResetError):
                client.resume(key)
            receipt = client.resume(key)
        self.assertEqual(receipt['state'], 'QUEUED')
        self.assertEqual(self.offsets[:2], [0, 1024])

    def test_missing_or_corrupt_base_has_distinct_refusal(self) -> None:
        key, payload, base = self.prepare()
        record = snapshot.journal().get(key)
        package = snapshot.task_directory(key) / 'payload.tar'
        patch_file = package.with_name('fixture.delta')
        with bases.base_lock(self.inbox) as directory:
            source = bases.find_base(directory, base)
            delta.make_delta(source, package, patch_file)
            source.write_bytes(b'corrupted fixture base')
        wire = digest(patch_file)
        with patch.object(client, 'remote_for', return_value=self.remote):
            upload.upload(self.remote, record, patch_file, wire=wire)
        command = client.endpoint('delta-accept', record, str(patch_file.stat().st_size),
                                  wire, base, str(len(payload)), 'boot-a')
        for expected_base in (base, 'f' * 64):
            with self.subTest(base=expected_base):
                result = self.execute(command.replace(base, expected_base))
                self.assertEqual(json.loads(result.stdout), {'error': 'DELTA_BASE_UNAVAILABLE'})
        self.assertFalse((self.inbox / 'objects' / key).exists())

    def test_reconstructed_wrong_digest_never_accepts(self) -> None:
        key, payload, base = self.prepare()
        record = replace(snapshot.journal().get(key), digest='f' * 64)
        package = snapshot.task_directory(key) / 'payload.tar'
        patch_file = package.with_name('fixture.delta')
        with bases.base_lock(self.inbox) as directory:
            delta.make_delta(bases.find_base(directory, base), package, patch_file)
        wire = digest(patch_file)
        upload.upload(self.remote, record, patch_file, wire=wire)
        result = self.execute(client.endpoint('delta-accept', record, str(patch_file.stat().st_size),
                                             wire, base, str(len(payload)), 'boot-a'))
        self.assertEqual(result.code, 1)
        self.assertIn(b'payload digest or size mismatch', result.stderr)
        self.assertFalse((self.inbox / 'objects' / key).exists())

    def test_concurrent_accepts_same_repo_preserve_both_receipts_and_bound(self) -> None:
        first, _, _ = self.prepare()
        second, _ = self.freeze()
        with patch.object(client, 'remote_for', return_value=self.remote), \
                ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(client.resume, key) for key in (first, second)]
            receipts = [future.result(timeout=30) for future in futures]
        self.assertEqual([receipt['state'] for receipt in receipts], ['QUEUED', 'QUEUED'])
        self.assertNotEqual(receipts[0]['seq'], receipts[1]['seq'])
        with bases.base_lock(self.inbox) as directory:
            files = bases.base_files(directory)
            self.assertEqual(len(files), 2)
            self.assertTrue(all(bases.verify_base(path, path.name) for path in files))

    def test_missing_negotiated_base_uses_full_upload(self) -> None:
        key, _, _ = self.prepare()
        with bases.base_lock(self.inbox) as directory:
            for path in bases.base_files(directory):
                path.unlink()
        with patch.object(client, 'remote_for', return_value=self.remote):
            self.assertEqual(client.resume(key)['state'], 'QUEUED')
        self.assertEqual(self.operations, ['inspect', 'delta-bases', 'offset', 'chunk', 'accept'])


class DeltaAlgorithmTests(unittest.TestCase):
    setUp = test_stamp_tasks.StampTaskTests.setUp

    def test_deterministic_shifted_binary_roundtrip(self) -> None:
        base = self.root / 'base'
        payload = self.root / 'payload'
        patch_file = self.root / 'delta'
        rebuilt = self.root / 'rebuilt'
        data = os.urandom(1024 * 1024)
        base.write_bytes(data)
        payload.write_bytes(b'inserted bytes' + data[:300000] + b'changed' + data[300000:])
        delta.make_delta(base, payload, patch_file)
        first = patch_file.read_bytes()
        delta.make_delta(base, payload, patch_file)
        self.assertEqual(patch_file.read_bytes(), first)
        self.assertLess(len(first), len(data) // 10)
        delta.apply_delta(base, patch_file, rebuilt, payload.stat().st_size, digest(payload))
        self.assertEqual(rebuilt.read_bytes(), payload.read_bytes())

    def test_reconstruction_rejects_size_digest_and_malformed_ops(self) -> None:
        base = self.root / 'base'
        payload = self.root / 'payload'
        patch_file = self.root / 'delta'
        base.write_bytes(b'base')
        payload.write_bytes(b'payload')
        delta.make_delta(base, payload, patch_file)
        for size, expected in ((6, digest(payload)), (7, 'f' * 64)):
            with self.assertRaisesRegex(ValueError, 'size|digest'):
                delta.apply_delta(base, patch_file, self.root / 'out', size, expected)
        patch_file.write_bytes(delta.DELTA_MAGIC + b'X' + delta.DELTA_WORD.pack(0, 1))
        with self.assertRaisesRegex(ValueError, 'operation'):
            delta.apply_delta(base, patch_file, self.root / 'out', 7, digest(payload))

    def test_retention_repo_and_total_byte_bounds_and_clean_accounting(self) -> None:
        root = self.root / 'inbox'
        package = self.root / 'payload'
        expected = []
        for value in range(4):
            package = self.root / f'payload-{value}'
            package.write_bytes(bytes([value]) * 4096)
            expected.append(digest(package))
            bases.retain_base(root, package, 'demo', expected[-1])
            # Creation order alone is ambiguous when filesystem timestamps tie.
            os.utime(package, (value + 1, value + 1))
        with bases.base_lock(root) as directory:
            self.assertEqual({path.name for path in bases.base_files(directory)}, set(expected[-2:]))
            bases.evict_bases(directory, cap=4096)
            self.assertEqual(sum(path.stat().st_size for path in bases.base_files(directory)), 4096)
        self.assertEqual(bases.clean_bases(root, float('inf'), 'demo', True, 0), 4)
        self.assertEqual(bases.clean_bases(root, float('inf'), 'other', False, 0), 0)
        self.assertEqual(bases.clean_bases(root, float('inf'), 'demo', False, 0), 4)
        self.assertEqual(bases.base_files(root / 'bases'), [])

    def test_candidate_selection_excludes_unaccepted_other_repo_box_and_missing_payload(self) -> None:
        freeze = test_stamp_tasks.StampTaskTests.freeze
        accepted, _ = freeze(self)
        current, _ = freeze(self)
        database = snapshot.journal()
        record = database.get(current)
        self.assertEqual(selection.candidates(record), {})
        database.observed(accepted, 'QUEUED', None, '')
        expected = database.get(accepted).digest
        self.assertEqual(list(selection.candidates(record)), [expected])
        self.assertEqual(selection.candidates(replace(record, spec=replace(record.spec, repo='other'))), {})
        self.assertEqual(selection.candidates(replace(record, spec=replace(record.spec, box='box-b'))), {})
        (snapshot.task_directory(accepted) / 'payload.tar').unlink()
        self.assertEqual(selection.candidates(record), {})

    def test_larger_delta_uses_full_upload(self) -> None:
        key, _ = test_stamp_tasks.StampTaskTests.freeze(self)
        record = snapshot.journal().get(key)
        package = snapshot.task_directory(key) / 'payload.tar'
        package.write_bytes(b'new fixture')
        base = self.root / 'base'
        base.write_bytes(b'old fixture')
        expected = digest(base)
        remote = Mock()
        remote.execute.return_value = runner.Result(0, json.dumps({'bases': [expected]}).encode())
        with patch.object(selection, 'candidates', return_value={expected: base}), \
                patch.object(upload, 'upload', return_value=None) as send:
            self.assertIsNone(selection.deliver_payload(remote, record, package, []))
        send.assert_called_once_with(remote, record, package)
