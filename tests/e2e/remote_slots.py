# Remote CLI concurrency and queued-task visibility on one isolated two-slot box.
# Reuses the synthetic transport/home harness; runs only on an authorized Linux host.
import json
import os
import platform
import unittest
from unittest.mock import patch

from rbox import admin, config, ensure
from pathlib import Path

import remote_tasks
import remote_workflow
import workflow_transport
from process_support import FixtureCase


@unittest.skipUnless(os.environ.get('RBOX_REMOTE_E2E') == '1' and platform.system() == 'Linux',
                     'E2E execution requires opt-in on the remote Linux box')
class RemoteSlots(FixtureCase):
    setUp = remote_workflow.RemoteWorkflow.setUp
    install_transport = remote_workflow.RemoteWorkflow.install_transport
    command = remote_workflow.RemoteWorkflow.command
    prepare_tree = remote_workflow.RemoteWorkflow.prepare_tree
    submit = remote_tasks.RemoteTasks.submit
    status = remote_tasks.RemoteTasks.status

    def test_two_repos_overlap_same_repo_queues_and_reports_the_blocker(self) -> None:
        self.config.write_text('[[box]]\nname="box-a"\nslots=2\n')
        with patch.dict(os.environ, {admin.OVERRIDE: str(self.tools)}):
            expected = ensure.stamp(config.Box(config.BoxName('box-a'), slots=2))
        (self.box_home / '.rbox/stamp').write_text(expected)
        (self.box_home / '.rbox/slots').write_text('2\n')
        self.command('ensure', 'box-a', '--lock-timeout', '30').check()
        self.assertEqual((self.box_home / '.rbox/slots').read_text().strip(), '2')
        first_tree = self.prepare_tree()
        first_tree.rename(self.root / 'repo-a')
        first_tree = self.root / 'repo-a'
        second_tree = self.prepare_tree()
        second_tree.rename(self.root / 'repo-b')
        second_tree = self.root / 'repo-b'
        first, release_a = workflow_transport.held_command(self.box_home, 'first', 'echo first', 'echo done')
        second, release_b = workflow_transport.held_command(
            self.box_home, 'second', 'echo second', 'echo done')
        a = self.submit(first_tree, *first)
        b = self.submit(second_tree, *second)
        queued = self.submit(first_tree, 'echo', 'third')
        try:
            self.command('resume', a).check()
            workflow_transport.waitfor(lambda: (self.box_home / 'first-started').exists(), timeout=30)
            self.command('resume', queued).check()
            self.command('resume', b).check()
            workflow_transport.waitfor(lambda: (self.box_home / 'second-started').exists(), timeout=30)
            for key in (a, b):
                self.assertEqual(self.status(key)['state'], 'RUNNING')
            waiting = self.command('task', queued, '--wait', '--timeout', '1')
            self.assertEqual(waiting.code, 124, waiting.stderr)
            self.assertEqual(json.loads(waiting.stdout)['state'], 'QUEUED')
            # A 1 s wait may end on the cached receipt; the queue detail needs a fresh observation.
            receipt = self.status(queued)
            self.assertEqual(receipt['state'], 'QUEUED')
            self.assertIn((a, 'repo-a'), [(r['id'], r['repo']) for r in receipt['ahead']])
            fleet = json.loads(self.command('status', '--json').check().stdout)['boxes'][0]
            self.assertEqual((fleet['slots'], fleet['free_slots'], fleet['waiting']), (2, 0, 1))
            self.assertEqual({h['job'] for h in fleet['holders']}, {a, b})
            self.assertIn(b'1', self.command('list').check().stdout)
        finally:
            release_a.touch()
            release_b.touch()
        for key in (a, b, queued):
            self.assertEqual(self.status(key, '--wait', '--timeout', '30')['state'], 'SUCCEEDED')

    def test_exec_prints_live_holder_before_its_lock_wait_finishes(self) -> None:
        tree = self.prepare_tree()
        command, release = workflow_transport.held_command(self.box_home, 'hold', 'echo hold', 'echo done')
        job = self.command('run', 'box-a', '--repo', 'tree', '--', *command).check().stdout.decode().strip()
        workflow_transport.waitfor(lambda: (self.box_home / 'hold-started').exists(), timeout=30)
        from rbox import runner
        import sys
        output = self.root / 'exec-output'
        executable = Path(remote_workflow.__file__).resolve().parents[2] / 'bin/rbox'
        process = runner.spawn([sys.executable, str(executable), 'exec', 'box-a', str(tree),
                                '--lock-timeout', '30', '--', 'echo', 'finished'],
                               env=self.environment, output=output)
        try:
            workflow_transport.waitfor(lambda: job in output.read_text(), timeout=15)
            self.assertIsNone(process.poll())
            self.assertIn('waiting for lock', output.read_text())
            self.assertIn('repo tree', output.read_text())
        finally:
            release.touch()
            self.assertEqual(process.wait(timeout=45), 0, output.read_text())
        self.assertEqual(output.read_text().count('waiting for lock'), 1)
