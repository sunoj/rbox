# Hermetic output recovery with a real shell transport and hostile archive mutations.
# Exercises staging, journal binding, bounded downloads and publication without real boxes.
import io
import json
import os
import shutil
import tarfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

import test_core
from rbox.tasks import agent, snapshot
from rbox.tasks.model import Spec
from rbox.task_outputs import MAX_BYTES, MAX_MANIFEST, manifest
from rbox.task_outputs import download, staging
from rbox.tasks.files import digest


class OutputValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        test_core.CoreTests.setUp(self)
        spec = Spec('a' * 32, 'box-a', 'builder', 'demo', 'b' * 40, ('true',), (),
                    1, 'c' * 64, 0, 1, outputs=('out',))
        self.record = snapshot.journal().accept(spec, 'd' * 64, 'LOCAL_PENDING')
        snapshot.journal().update(spec.id, state='SUCCEEDED', command_exit=0, token='attempt',
                                  binding='["node-a", "boot-a"]')
        with snapshot.journal().transaction() as connection:
            connection.execute("UPDATE tasks SET receipt_launch='launch-a', "
                               "receipt_instance='instance-a' WHERE id=?",
                               (spec.id,))
        self.record = snapshot.journal().get(spec.id)
        self.checkout = self.root / '.rbox/task-work' / spec.id
        self.objects = self.root / '.rbox/inbox/objects' / spec.id
        self.checkout.mkdir(parents=True)
        self.objects.mkdir(parents=True)
        (self.checkout / 'out').write_text('original')
        self.remote = Mock()
        self.remote.command_argv.side_effect = lambda command, deadline: ['bash', '-c', command]
        transport = patch.object(download, 'remote_for', return_value=self.remote)
        transport.start()
        self.addCleanup(transport.stop)
        self.dest = self.root / 'destination'

    def stage(self) -> None:
        staging.snapshot(self.record)

    def fetch(self, *, force: bool = False) -> int:
        return download.fetch(self.record.spec.id, str(self.dest), force=force)

    def test_snapshot_survives_source_mutation_and_force_uses_original_bytes(self) -> None:
        self.stage()
        (self.checkout / 'out').write_text('changed')
        self.assertEqual(self.fetch(), 0)
        self.assertEqual((self.dest / 'out').read_text(), 'original')
        with self.assertRaises(ValueError):
            self.fetch()
        (self.dest / 'out').write_text('local edit')
        self.assertEqual(self.fetch(force=True), 0)
        self.assertEqual((self.dest / 'out').read_text(), 'original')

    def test_control_basename_does_not_collide_with_private_download_files(self) -> None:
        spec = replace(self.record.spec, outputs=('manifest.json',))
        self.record = replace(self.record, spec=spec)
        with snapshot.journal().transaction() as connection:
            connection.execute('UPDATE tasks SET spec=? WHERE id=?', (spec.encode(), spec.id))
        (self.checkout / 'manifest.json').write_text('user content')
        self.stage()
        self.fetch()
        self.assertEqual((self.dest / 'manifest.json').read_text(), 'user content')

    def test_fetch_refreshes_unobserved_completion_without_resuming_task(self) -> None:
        self.stage()
        snapshot.journal().update(self.record.spec.id, state='RUNNING', command_exit=None)
        def observed(*args: object) -> tuple[dict[str, object], int]:
            snapshot.journal().update(self.record.spec.id, state='SUCCEEDED', command_exit=0)
            return {}, 0
        with patch('rbox.tasks.client.observe', side_effect=observed) as observe:
            self.assertEqual(self.fetch(), 0)
        observe.assert_called_once()

    def test_task_work_removal_loses_outputs_without_fallback(self) -> None:
        self.stage()
        shutil.rmtree(self.checkout)
        with self.assertRaisesRegex(ValueError, 'Unavailable declared outputs: out'):
            self.fetch()
        self.assertFalse((self.dest / 'out').exists())

    def test_manifest_attempt_and_launch_must_match_original_completion(self) -> None:
        self.stage()
        data = json.loads((self.objects / 'outputs/manifest.json').read_bytes())
        for field in ('token', 'launch', 'instance', 'spec_digest', 'payload_hash'):
            changed = dict(data, **{field: 'other'})
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, 'identity'):
                manifest(json.dumps(changed).encode(), self.record)
        self.assertEqual(manifest(json.dumps(data).encode(), self.record),
                         manifest(json.dumps(data).encode(),
                                  replace(self.record, attempt_change='attempt changed')))

    def test_symlink_parent_source_is_missing_and_no_outputs_is_noop(self) -> None:
        (self.checkout / 'out').unlink()
        (self.checkout / 'out').symlink_to(self.root / 'secret')
        (self.root / 'secret').write_text('do not copy')
        self.stage()
        entries = manifest((self.objects / 'outputs/manifest.json').read_bytes(), self.record)
        self.assertEqual(entries[0]['type'], 'missing')
        with self.assertRaisesRegex(ValueError, 'Missing declared outputs: out'):
            self.fetch()
        empty = replace(self.record, spec=replace(self.record.spec, outputs=(), version=1))
        self.assertEqual(agent.output_callback(empty), '')
        with patch.object(staging, 'source_parent', side_effect=AssertionError('no extra work')):
            staging.snapshot(empty)

    def test_source_parent_links_and_control_subtrees_are_rejected(self) -> None:
        outside = self.root / 'outside'
        outside.mkdir()
        (outside / 'file').write_text('outside checkout')
        (self.checkout / 'alias').symlink_to(outside, target_is_directory=True)
        with self.assertRaises(OSError):
            staging.source_parent(self.checkout, 'alias/file')
        (self.checkout / 'out').unlink()
        os.link(outside / 'file', self.checkout / 'out')
        self.stage()
        data = (self.objects / 'outputs/manifest.json').read_bytes()
        self.assertEqual(manifest(data, self.record)[0]['type'], 'missing')
        (self.checkout / 'dir/.rbox').mkdir(parents=True)
        (self.checkout / 'dir/.rbox/key').write_text('fixture')
        parent, name = staging.source_parent(self.checkout, 'dir')
        try:
            with tarfile.open(self.root / 'control.tar', 'w') as archive:
                with self.assertRaisesRegex(ValueError, 'control path'):
                    staging.add(archive, parent, name, 'dir', [0, 0])
        finally:
            os.close(parent)

    def test_oversized_manifest_and_stream_are_rejected_locally(self) -> None:
        self.stage()
        (self.objects / 'outputs/manifest.json').write_bytes(b' ' * (MAX_MANIFEST + 1))
        with self.assertRaisesRegex(ValueError, 'Unavailable declared outputs'):
            self.fetch()
        with self.assertRaisesRegex(ValueError, 'manifest exceeds'):
            manifest(b' ' * (MAX_MANIFEST + 1), self.record)

    def test_corrupt_hash_and_oversized_content_are_not_published(self) -> None:
        self.stage()
        area = self.objects / 'outputs'
        raw = json.loads((area / 'manifest.json').read_bytes())
        for field, value in (('sha256', '0' * 64), ('size', MAX_BYTES + 1)):
            with self.subTest(field=field):
                modified = json.loads(json.dumps(raw))
                modified['outputs'][0][field] = value
                (area / 'manifest.json').write_text(json.dumps(modified))
                with self.assertRaises(ValueError):
                    self.fetch()
                self.assertFalse((self.dest / 'out').exists())

    def test_archive_links_duplicates_and_traversal_are_rejected(self) -> None:
        self.stage()
        archive = self.objects / 'outputs/0.tar.gz'
        for kind in ('symlink', 'hardlink', 'device', 'duplicate', 'traversal'):
            with self.subTest(kind=kind):
                with tarfile.open(archive, 'w:gz') as stream:
                    member = tarfile.TarInfo('../out' if kind == 'traversal' else 'out')
                    member.size = 1
                    if kind in ('symlink', 'hardlink', 'device'):
                        member.type = {'symlink': tarfile.SYMTYPE, 'hardlink': tarfile.LNKTYPE,
                                       'device': tarfile.CHRTYPE}[kind]
                        member.linkname, member.size = '/tmp/victim', 0
                    stream.addfile(member, io.BytesIO(b'x'))
                    if kind == 'duplicate':
                        stream.addfile(member, io.BytesIO(b'x'))
                entry = dict(declaration='out', name='out', type='file', size=1,
                             archive_size=archive.stat().st_size, sha256=digest(archive))
                with self.assertRaises(ValueError):
                    download.validate_archive(archive, entry, [0, 0, 0])

    def test_expanded_archive_and_member_counts_are_bounded(self) -> None:
        self.stage()
        archive = self.objects / 'outputs/0.tar.gz'
        entry = manifest((self.objects / 'outputs/manifest.json').read_bytes(), self.record)[0]
        with patch.object(download, 'MAX_ARCHIVE', 10), self.assertRaisesRegex(ValueError, 'Expanded'):
            download.validate_archive(archive, entry, [0, 0, 0])
        with patch.object(download, 'MAX_MEMBERS', 0), self.assertRaisesRegex(ValueError, 'exceeds'):
            download.validate_archive(archive, entry, [0, 0, 0])

    def test_output_callback_runs_after_command_drain_and_before_lock_release(self) -> None:
        script = agent.script(self.record)
        start = script.index('complete()')
        end = script.index('trap complete EXIT')
        completion = script[start:end]
        self.assertLess(completion.index('rbox_stop_command'), completion.index(' outputs '))
        self.assertLess(completion.index(' outputs '), completion.index('rbox_close_leases'))
