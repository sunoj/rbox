# Regression coverage for output recovery, bounded inspection and optional version-one specs.
# Uses real staging and shell downloads with isolated journals; no Git history or box required.
import gzip
import io
import json
import os
import shutil
import unittest
from contextlib import redirect_stderr
from dataclasses import replace
from unittest.mock import patch

import test_task_output_validation as validation
from rbox.tasks import agent, client, receive, snapshot
from rbox.tasks.model import Spec
from rbox.task_outputs import manifest, staging
from rbox.tasks.files import digest


class OutputRegressionTests(unittest.TestCase):
    setUp = validation.OutputValidationTests.setUp
    stage = validation.OutputValidationTests.stage
    fetch = validation.OutputValidationTests.fetch

    def outputs(self, *paths: str) -> None:
        spec = replace(self.record.spec, outputs=paths)
        self.record = replace(self.record, spec=spec)
        with snapshot.journal().transaction() as connection:
            connection.execute('UPDATE tasks SET spec=? WHERE id=?', (spec.encode(), spec.id))

    def test_optional_outputs_use_version_one(self) -> None:
        spec = replace(self.record.spec, version=1)
        self.assertEqual(Spec.decode(spec.encode()), spec)

    def test_cached_receipts_never_contact_output_transport(self) -> None:
        client.observed_receipt(self.record)
        self.remote.command_argv.assert_not_called()

    def test_inspection_carries_missing_outputs_and_cache_does_not(self) -> None:
        self.outputs('absent')
        self.stage()
        (self.objects / 'runtime').mkdir()
        database = self.objects.parent.parent / 'tasks.sqlite'
        database.write_bytes(snapshot.journal().path.read_bytes())
        from rbox.delivery.markers import store_markers
        markers = store_markers(database, read_only=True)
        self.record = replace(self.record, instance=markers['instance'], launch=markers['launch'])
        area = self.objects / 'outputs/manifest.json'
        data = json.loads(area.read_bytes())
        data.update(instance=self.record.instance, launch=self.record.launch)
        area.write_text(json.dumps(data))
        raw = receive.inspect(database.parent, self.record.spec.id, self.record.digest, 0,
                              no_kick=True)
        self.assertEqual(raw['missing_outputs'], ['absent'])
        self.assertEqual(client.remember(self.record, raw)['missing_outputs'], ['absent'])
        self.assertNotIn('missing_outputs', client.observed_receipt(self.record))
        (self.objects / 'outputs/manifest.json').write_bytes(b' ' * (128 * 1024 + 1))
        raw = receive.inspect(database.parent, self.record.spec.id, self.record.digest, 0,
                              no_kick=True)
        self.assertNotIn('missing_outputs', raw)

    def test_attempt_change_warns_but_matching_manifest_fetches(self) -> None:
        self.stage()
        with snapshot.journal().transaction() as connection:
            connection.execute('UPDATE tasks SET attempt_change=? WHERE id=?',
                               ('attempt changed', self.record.spec.id))
        output = io.StringIO()
        with redirect_stderr(output):
            self.assertEqual(self.fetch(), 0)
        self.assertIn('attempt changed', output.getvalue())

    def test_fetched_file_retains_source_mtime(self) -> None:
        os.utime(self.checkout / 'out', (1700000000, 1700000000))
        self.stage()
        self.fetch()
        self.assertEqual((self.dest / 'out').stat().st_mtime, 1700000000)

    def test_failed_declarations_release_all_budgets(self) -> None:
        self.outputs('bad', 'out')
        (self.checkout / 'bad').mkdir()
        (self.checkout / 'bad/data').write_bytes(os.urandom(4096))
        for field, limit in (('MAX_BYTES', 100), ('MAX_MEMBERS', 1), ('MAX_ARCHIVE', 1024)):
            with self.subTest(field=field), patch.object(staging, field, limit):
                self.stage()
                entries = manifest((self.objects / 'outputs/manifest.json').read_bytes(), self.record)
                self.assertEqual([entry['type'] for entry in entries], ['missing', 'file'])
            (self.objects / 'outputs').unlink()
            shutil.rmtree(self.checkout / '.rbox-outputs')

    def test_corrupt_compression_names_declaration_without_traceback(self) -> None:
        self.stage()
        area = self.objects / 'outputs'
        data = json.loads((area / 'manifest.json').read_bytes())
        compressed = gzip.compress(b'hello')
        for payload in (compressed[:-4], compressed[:10] + b'\xff' * 4 + compressed[-8:]):
            (area / '0.tar.gz').write_bytes(payload)
            data['outputs'][0].update(archive_size=len(payload), sha256=digest(area / '0.tar.gz'))
            (area / 'manifest.json').write_text(json.dumps(data))
            with self.subTest(payload=payload), self.assertRaisesRegex(ValueError, 'invalid output out'):
                self.fetch()

    def test_directory_collision_prevents_all_publication(self) -> None:
        self.outputs('out', 'dir')
        (self.checkout / 'dir').mkdir()
        self.stage()
        self.dest.mkdir()
        (self.dest / 'out').write_text('old')
        (self.dest / 'dir').write_text('old directory placeholder')
        with self.assertRaisesRegex(ValueError, 'invalid output dir'):
            self.fetch(force=True)
        self.assertEqual((self.dest / 'out').read_text(), 'old')

    def test_no_output_job_keeps_original_completion_line(self) -> None:
        record = replace(self.record, spec=replace(self.record.spec, outputs=(), version=1))
        self.assertIn('    rbox_stop_command\n', agent.script(record))
