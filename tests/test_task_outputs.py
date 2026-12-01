# Declared-output contracts exercised through the task CLI and real local transport.
# Uses the existing synthetic box harness plus immutable-spec and hostile-wire fixtures.
import hashlib
import io
import json
import os
import shlex
import sys
import tarfile
import tempfile
import unittest
from dataclasses import asdict, replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent / 'e2e'))
import remote_workflow
from process_support import FixtureCase
from rbox.tasks.model import Spec


class OutputSpecTests(unittest.TestCase):
    def test_no_output_spec_preserves_bytes_and_digest(self) -> None:
        spec = Spec('a' * 32, 'box-a', 'builder', 'demo', 'b' * 40,
                    ('true',), (), 1, 'c' * 64, 0, 1)
        legacy = asdict(spec)
        legacy.pop('outputs', None)
        encoded = json.dumps(legacy, sort_keys=True, separators=(',', ':'))
        self.assertEqual(spec.encode(), encoded)
        self.assertEqual(hashlib.sha256(spec.encode().encode()).digest(),
                         hashlib.sha256(encoded.encode()).digest())
        self.assertEqual(Spec.decode(encoded).outputs, ())
        escaped = tuple(str(index) + '\x01' * 4000 for index in range(8))
        with self.assertRaises(ValueError):
            Spec.decode(replace(spec, outputs=escaped).encode())


@unittest.skipUnless(os.environ.get('RBOX_REMOTE_E2E') == '1' and sys.platform == 'linux',
                     'Requires the authorized Linux fake-box harness')
class OutputWorkflowTests(FixtureCase):
    setUp = remote_workflow.RemoteWorkflow.setUp
    install_transport = remote_workflow.RemoteWorkflow.install_transport
    command = remote_workflow.RemoteWorkflow.command
    prepare_tree = remote_workflow.RemoteWorkflow.prepare_tree
    def run_task(self, declarations: list[str], script: str = 'true') -> str:
        tree = self.prepare_tree()
        options = [item for path in declarations for item in ('--output', path)]
        result = self.command('submit', 'box-a', str(tree), *options, '--', 'sh', '-c', script)
        key = result.check().stdout.decode().strip()
        self.command('resume', key).check()
        self.command('task', key, '--wait', '--timeout', '30').check()
        return key

    def test_file_directory_snapshot_round_trip(self) -> None:
        outside = tempfile.TemporaryDirectory(prefix='rbox-output-', dir='/tmp')
        self.addCleanup(outside.cleanup)
        absolute = str(Path(outside.name) / 'absolute.tgz')
        key = self.run_task(['out.txt', 'dir', absolute],
                            'echo original > out.txt; mkdir dir; echo nested > dir/data; '
                            f'echo archive > {shlex.quote(absolute)}')
        (self.box_home / '.rbox/task-work' / key / 'out.txt').write_text('changed')
        destination = self.root / 'download'
        self.command('task-fetch', key, str(destination)).check()
        self.assertEqual((destination / 'out.txt').read_text(), 'original\n')
        self.assertEqual((destination / 'dir/data').read_text(), 'nested\n')
        self.assertEqual((destination / 'absolute.tgz').read_text(), 'archive\n')

    def test_missing_output_is_reported_without_changing_command_exit(self) -> None:
        key = self.run_task(['missing'])
        result = json.loads(self.command('task', key).check().stdout)
        self.assertEqual(result['command_exit'], 0)
        self.assertNotIn('missing_outputs', result)  # Terminal receipts are cached.
        fetched = self.command('task-fetch', key, str(self.root / 'download'))
        self.assertNotEqual(fetched.code, 0)
        self.assertIn(b'missing', fetched.stderr)
        failed = self.command('submit', 'box-a', str(self.root / 'tree'), '--output', 'absent',
                              '--', 'sh', '-c', 'exit 7').check().stdout.decode().strip()
        self.command('resume', failed).check()
        result = self.command('task', failed, '--wait', '--timeout', '30')
        self.assertEqual(result.code, 7)
        self.assertEqual(json.loads(result.stdout)['command_exit'], 7)

    def test_repeated_fetch_and_force_replace_only_regular_file(self) -> None:
        key = self.run_task(['out'], 'echo value > out')
        dest = self.root / 'download'
        self.command('task-fetch', key, str(dest)).check()
        self.assertNotEqual(self.command('task-fetch', key, str(dest)).code, 0)
        (dest / 'out').write_text('changed')
        self.command('task-fetch', key, str(dest), '--force').check()
        self.assertEqual((dest / 'out').read_text(), 'value\n')
        (dest / 'out').unlink()
        (dest / 'out').symlink_to(self.root / 'victim')
        self.assertNotEqual(self.command('task-fetch', key, str(dest), '--force').code, 0)
        self.assertFalse((self.root / 'victim').exists())
        (dest / 'out').unlink()
        (dest / 'out').mkdir()
        self.assertNotEqual(self.command('task-fetch', key, str(dest), '--force').code, 0)

    def test_declaration_escaping_checkout_is_rejected(self) -> None:
        tree = self.prepare_tree()
        for declaration in ('../out', '/', '~/.rbox/key', '/tmp/../out', 'a/*'):
            result = self.command('submit', 'box-a', str(tree), '--output', declaration, '--', 'true')
            self.assertNotEqual(result.code, 0, declaration)
            self.assertIn(b"Invalid or duplicate output declaration", result.stderr)

    def test_hostile_manifests_and_archives_never_publish(self) -> None:
        key = self.run_task(['out'], 'echo value > out')
        area = self.box_home / '.rbox/inbox/objects' / key / 'outputs'
        original = json.loads((area / 'manifest.json').read_text())
        for kind in ('traversal', 'symlink', 'duplicate', 'oversize', 'manifest'):
            with self.subTest(kind=kind):
                manifest = json.loads(json.dumps(original))
                archive = area / '0.tar.gz'
                with tarfile.open(archive, 'w:gz') as stream:
                    member = tarfile.TarInfo('../out' if kind == 'traversal' else 'out')
                    member.size = 1
                    if kind == 'symlink':
                        member.type, member.linkname, member.size = tarfile.SYMTYPE, '/tmp/victim', 0
                    stream.addfile(member, io.BytesIO(b'x'))
                    if kind == 'duplicate':
                        stream.addfile(member, io.BytesIO(b'x'))
                entry = manifest['outputs'][0]
                entry.update(archive_size=archive.stat().st_size,
                             sha256=hashlib.sha256(archive.read_bytes()).hexdigest(), size=1)
                if kind == 'oversize':
                    entry['size'] = 2 ** 60
                if kind == 'manifest':
                    entry['name'] = '../out'
                (area / 'manifest.json').write_text(json.dumps(manifest))
                dest = self.root / kind
                self.assertNotEqual(self.command('task-fetch', key, str(dest)).code, 0)
                self.assertFalse((dest / 'out').exists())
