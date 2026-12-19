# Local retention regressions over real task journals, archives and flock contention.
# Exercises automatic submit cleanup, candidate preservation and terminal CLI commands.
import contextlib
import fcntl
import io
import hashlib
from rbox.results.protocol import encode
import os
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import test_core
import test_stamp_tasks
from rbox import cli
from rbox.delivery import selection
from rbox.tasks import client, snapshot
from rbox.tasks.files import digest, durable_write
from rbox.tasks.model import Spec, TaskState


class LocalRetentionTests(unittest.TestCase):
    setUp = test_core.CoreTests.setUp
    freeze = test_stamp_tasks.StampTaskTests.freeze

    def task(self, number: int, state: TaskState = 'SUCCEEDED', *, age: float = 90000,
             binding: str = 'binding-a', repo: str = 'demo', box: str = 'box-a',
             user: str = 'builder', content: bytes | None = None,
             compressed: bool = False) -> Path:
        key = f'{number:032x}'
        directory = snapshot.task_directory(key)
        package = directory / ('payload.tar.gz' if compressed else 'payload.tar')
        durable_write(package, content if content is not None else str(number).encode())
        os.utime(package, (time.time() - age, time.time() - age))
        spec = Spec(key, box, user, repo, 'b' * 40, ('true',), (), 1, 'c' * 64, 0, 1)
        database = snapshot.journal()
        database.accept(spec, digest(package), 'LOCAL_PENDING' if state == 'QUEUED' else state)
        database.update(key, state=state, binding=binding, command_exit=0 if state == 'SUCCEEDED' else 7)
        (directory / 'delta-fixture').write_bytes(b'upload')
        for name in ('spec.json', 'callback.json', 'collected.log', 'result-receipt.json',
                     'stamp-components.json', 'delivery.lock'):
            (directory / name).write_bytes(b'evidence')
        return package

    def test_submit_prunes_expired_terminal_files_only_and_keeps_four_bases(self) -> None:
        packages = [self.task(number) for number in range(1, 7)]
        recent = self.task(7, age=60, compressed=True)
        discarded = self.task(8, 'DISCARDED', age=0)
        nonterminal = [self.task(20 + index, state, repo='active') for index, state in enumerate(
            ('LOCAL_PENDING', 'QUEUED', 'UNKNOWN', 'PREPARING', 'STARTING', 'RUNNING'))]
        outside = snapshot.journal().path.parent / 'delta-outside'
        outside.write_bytes(b'keep')
        self.freeze()
        self.assertEqual([path.exists() for path in packages], [False, False, True, True, True, True])
        self.assertTrue(recent.exists())
        self.assertFalse(discarded.exists())
        for path in [*packages, recent, discarded]:
            self.assertFalse((path.parent / 'delta-fixture').exists())
            for name in ('spec.json', 'callback.json', 'collected.log', 'result-receipt.json',
                         'stamp-components.json', 'delivery.lock'):
                self.assertEqual((path.parent / name).read_bytes(), b'evidence')
        for path in nonterminal:
            self.assertTrue(path.exists())
            self.assertTrue((path.parent / 'delta-fixture').exists())
        self.assertEqual(outside.read_bytes(), b'keep')

    def test_latest_binding_and_groups_preserve_candidate_digest_semantics(self) -> None:
        old = self.task(1, binding='old')
        groups = [self.task(2, repo='other'), self.task(3, box='box-b'), self.task(4, user='worker')]
        packages = [self.task(number) for number in range(5, 10)]
        duplicate = self.task(10, content=b'9')
        corrupt = self.task(11)
        corrupt.write_bytes(b'corrupt')
        os.utime(corrupt, (1, 1))
        key, _ = self.freeze()
        snapshot.journal().update(key, binding='binding-a')
        selected = selection.candidates(snapshot.journal().get(key))
        self.assertEqual(set(selected.values()), {duplicate, *packages[2:4]})
        self.assertFalse(old.exists())
        self.assertFalse(packages[0].exists())
        self.assertFalse(packages[-1].exists())
        self.assertTrue(corrupt.exists())  # Retention does no hashing; selection rejects corruption.
        self.assertTrue(all(path.exists() for path in groups))

    def test_a_group_idle_for_seven_days_keeps_no_delta_bases(self) -> None:
        from rbox.local_task_retention import BASE_IDLE, prune
        idle = [self.task(number, repo='idle') for number in range(1, 3)]
        recent = [self.task(number, repo='recent') for number in range(3, 5)]
        now = time.time()
        with snapshot.journal().transaction() as connection:
            for paths, seen in ((idle, now - BASE_IDLE - 60), (recent, now - BASE_IDLE + 3600)):
                for path in paths:
                    connection.execute('UPDATE tasks SET submitted_at=?, observed_at=NULL, finished_at=? '
                                       'WHERE id=?', (seen, seen, path.parent.name))
        prune()
        self.assertEqual([path.exists() for path in idle], [False, False])
        self.assertEqual([path.exists() for path in recent], [True, True])
        for path in [*idle, *recent]:
            self.assertEqual((path.parent / 'collected.log').read_bytes(), b'evidence')

    def test_busy_delivery_and_base_reader_are_skipped_without_waiting(self) -> None:
        from rbox.local_task_retention import prune
        busy = self.task(1, 'DISCARDED')
        with (busy.parent / 'delivery.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            prune()
            self.assertTrue(busy.exists())
            self.assertTrue((busy.parent / 'delta-fixture').exists())
        base = self.task(2)
        key, _ = self.freeze()
        snapshot.journal().update(key, binding='binding-a')
        with contextlib.ExitStack() as locks:
            selected = selection.candidates(snapshot.journal().get(key), locks)
            self.assertIn(base, selected.values())
            for number in range(3, 8):
                self.task(number)
            prune()
            self.assertTrue(base.exists())
        prune()
        self.assertFalse(base.exists())
        self.assertFalse(busy.exists())

    def test_pruning_never_follows_object_directory_symlinks(self) -> None:
        from rbox.local_task_retention import prune
        package = self.task(1, 'DISCARDED')
        original = package.parent
        outside = self.root / 'external'
        original.rename(outside)
        original.symlink_to(outside, target_is_directory=True)
        prune()
        self.assertTrue((outside / package.name).exists())
        self.assertTrue((outside / 'delta-fixture').exists())

    def test_not_started_payload_expires_like_other_completed_tasks(self) -> None:
        packages = [self.task(number, 'NOT_STARTED') for number in range(1, 7)]
        recent = self.task(7, 'NOT_STARTED', age=60)
        self.freeze()
        # The four newest stay as delta bases, the recent one among them; older ones expire.
        self.assertEqual([path.exists() for path in packages], [False, False, False, True, True, True])
        self.assertTrue(recent.exists())

    def test_compressed_payload_expires_strictly_after_24_hours(self) -> None:
        from rbox.local_task_retention import prune
        package = self.task(1, compressed=True)
        os.utime(package, (100000, 100000))
        with patch('rbox.local_task_retention.time.time', return_value=186400):
            prune()
        self.assertTrue(package.exists())
        with patch('rbox.local_task_retention.time.time', return_value=186401):
            prune()
        self.assertFalse(package.exists())

    def test_unknown_future_state_preserves_artifacts_and_does_not_break_submit(self) -> None:
        package = self.task(1)
        with snapshot.journal().transaction() as connection:
            connection.execute("UPDATE tasks SET state='FUTURE_STATE'")
        key, _ = self.freeze()
        self.assertEqual(snapshot.journal().get(key).state, 'LOCAL_PENDING')
        self.assertTrue(package.exists())
        self.assertTrue((package.parent / 'delta-fixture').exists())

    def test_terminal_commands_use_receipts_and_logs_after_payload_removal(self) -> None:
        for number, state in enumerate(('SUCCEEDED', 'FAILED', 'NOT_STARTED'), 1):
            package = self.task(number, state)
            package.unlink()
            key = package.parent.name
            manifest = {"receipt": snapshot.journal().get(key).receipt(), "log_size": 8,
                        "log_hash": hashlib.sha256(b'evidence').hexdigest()}
            (package.parent / 'result-receipt.json').write_bytes(encode(manifest, 0, b'evidence'))
            with self.subTest(state=state), patch.object(client, 'remote_for',
                    side_effect=AssertionError('Terminal task needs no transport')):
                for command in ('resume', 'task', 'task-log'):
                    output = io.StringIO()
                    output.buffer = io.BytesIO()
                    with contextlib.redirect_stdout(output):
                        self.assertEqual(cli.main([command, key]), 0)
                    if command != 'task-log':
                        self.assertIn(state, output.getvalue())
                    elif state != 'DISCARDED':
                        self.assertIn(b'evidence', output.buffer.getvalue())


if __name__ == '__main__':
    unittest.main()
