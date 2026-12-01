# Linux-only durable cancellation E2E through the real CLI and generated agent script.
# Uses isolated transport homes; validates queue removal, process drain and lease release.
import json
import os
import platform
import sqlite3
import unittest
from pathlib import Path

import remote_workflow
from process_support import FixtureCase, waitfor
from rbox.tasks.files import process_start


@unittest.skipUnless(os.environ.get('RBOX_REMOTE_E2E') == '1' and platform.system() == 'Linux',
                     'Durable cancellation E2E requires the remote Linux box')
class RemoteTaskCancel(FixtureCase):
    setUp = remote_workflow.RemoteWorkflow.setUp
    install_transport = remote_workflow.RemoteWorkflow.install_transport
    command = remote_workflow.RemoteWorkflow.command
    prepare_tree = remote_workflow.RemoteWorkflow.prepare_tree
    commit = remote_workflow.RemoteWorkflow.commit

    def submit(self, tree: Path, script: str) -> str:
        task = self.command('submit', 'box-a', str(tree), '--', 'sh', '-c', script)
        key = task.check().stdout.decode().strip()
        self.command('resume', key).check()
        return key

    def state(self, key: str) -> str:
        with sqlite3.connect(self.box_home / '.rbox/inbox/tasks.sqlite') as connection:
            return connection.execute('SELECT state FROM tasks WHERE id=?', (key,)).fetchone()[0]

    def test_queued_cancel_never_starts_and_repeat_returns_79(self) -> None:
        tree = self.prepare_tree()
        first = self.submit(tree, 'touch "$HOME/started"; sleep 120')
        self.assertTrue(waitfor(lambda: (self.box_home / 'started').exists(), 30, .05))
        second = self.submit(tree, 'touch "$HOME/unexpected"')
        self.assertEqual(self.state(second), 'QUEUED')
        result = self.command('task-cancel', second, '--timeout', '20')
        self.assertEqual(result.code, 79, result.stderr)
        self.assertEqual(json.loads(result.stdout)['state'], 'CANCELLED')
        self.assertEqual(self.command('task-cancel', second).code, 79)
        self.assertEqual(self.command('task', second, '--wait').code, 79)
        self.assertFalse((self.box_home / 'unexpected').exists())
        self.assertEqual(self.command('task-cancel', first, '--timeout', '20').code, 79)
        self.assertFalse((self.box_home / 'unexpected').exists())

    def test_running_cancel_drains_children_and_frees_leases(self) -> None:
        tree = self.prepare_tree()
        task = self.submit(tree, 'sleep 120 & echo $! > "$HOME/child"; wait')
        child_path = self.box_home / 'child'
        self.assertTrue(waitfor(child_path.exists, 30, .05))
        child = int(child_path.read_text())
        start = process_start(child)
        self.assertTrue(start)
        result = self.command('task-cancel', task, '--timeout', '20')
        self.assertEqual(result.code, 79, result.stderr)
        self.assertEqual(self.state(task), 'CANCELLED')
        self.assertTrue(waitfor(lambda: process_start(child) != start, 5, .05))
        # Same repository and only slot can run again after cancellation closes every lease.
        next_task = self.submit(tree, 'echo recovered')
        result = self.command('task', next_task, '--wait', '--timeout', '30')
        self.assertEqual(result.code, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['state'], 'SUCCEEDED')
