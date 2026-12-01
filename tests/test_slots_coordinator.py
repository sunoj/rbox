# Multi-attempt coordinator FIFO, capacity, startup recovery and runtime handoff.
# Gated fixture agents use real journals/custody; attempts execute no submitted command.
from dataclasses import replace
from unittest.mock import patch

from rbox.tasks import worker
from test_task_upgrade_support import A, B, C, UpgradeFixture


class SlotCoordinator(UpgradeFixture):
    def setUp(self) -> None:
        super().setUp()
        (self.root.parent / 'slots').write_text('2')

    def test_invalid_capacity_warns_and_coordinator_continues_with_one_slot(self) -> None:
        self.runtime(A)
        self.accept(A)
        self.spec = replace(self.spec, repo='repo-b')
        self.runtime(B)
        self.accept(B)
        for value in ('broken', '0', '-2'):
            with self.subTest(value=value):
                (self.root.parent / 'slots').write_text(value)
                with patch.object(worker, 'stopped', side_effect=(False, True)), \
                        patch.object(worker, 'service_identity'), \
                        patch.object(worker, 'newest_runtime', return_value=worker.Path(worker.__file__)
                                     .resolve().parents[2]), patch.object(worker, 'pause'), \
                        patch.object(worker, 'launch', return_value=None) as launch, \
                        patch('sys.stderr') as warning:
                    worker.coordinate(self.root)
                self.assertEqual(launch.call_count, 1)
                self.assertEqual(launch.call_args.args[2].spec.id, A)
                self.assertIn('warning', ''.join(call.args[0] for call in warning.write.call_args_list))

    def test_fifo_per_repo_skips_busy_repo_without_exceeding_capacity(self) -> None:
        for key in (A, B, C):
            runtime = self.runtime(key)
            self.spec = replace(self.spec, repo='repo-b' if key == C else 'repo-a')
            self.accept(key)
        self.spawn(runtime)
        claims = self.wait_claims(2)
        self.assertEqual([r['task'] for r in claims], [A, C])
        self.assertEqual(self.database.get(B).state, 'QUEUED')
        self.assertEqual(len(self.database.active()), 3)
        self.assertEqual(sum(r.state != 'QUEUED' for r in self.database.active()), 2)
        self.finish(A)
        self.assertEqual([r['task'] for r in self.wait_claims(3)], [A, C, B])
        self.assertEqual(sum(r.state != 'QUEUED' for r in self.database.active()), 2)
        self.finish(C)
        self.finish(B)
        self.assertEqual([self.database.get(key).attempts for key in (A, B, C)], [1, 1, 1])

    def test_installed_repo_capacity_allows_three_attempts_of_one_repo(self) -> None:
        (self.root.parent / 'slots').write_text('4')
        (self.root.parent / 'repo_slots').write_text('3')
        for key in (A, B, C):
            runtime = self.runtime(key)
            self.accept(key)
        self.spawn(runtime)
        self.assertEqual([claim['task'] for claim in self.wait_claims(3)], [A, B, C])
        for key in (A, B, C):
            self.finish(key)

    def test_handoff_waits_for_both_inflight_attempts(self) -> None:
        first = self.runtime(A)
        self.accept(A)
        self.spawn(first)
        coordinator = self.wait_claims(1)[0]['pid']
        self.spec = replace(self.spec, repo='repo-b')
        self.runtime(B)
        self.accept(B)
        self.wait_claims(2)
        newest = self.runtime(C)
        self.accept(C)
        self.finish(A)
        contender = self.spawn(newest, 'coordinate')
        self.assertEqual(contender.wait(timeout=30), 0)
        self.assertEqual(self.json_file('coordinator.json')['pid'], coordinator)
        self.assertEqual(self.database.get(C).state, 'QUEUED')
        self.finish(B)
        claims = self.wait_claims(3)
        self.assertEqual(claims[2]['runtime'], str(newest))
        self.assertNotEqual(claims[2]['pid'], coordinator)
        self.finish(C)

    def test_startup_failure_dequeues_only_its_attempt(self) -> None:
        self.runtime(A)
        self.accept(A)
        self.spec = replace(self.spec, repo='repo-b')
        runtime = self.runtime(B)
        self.accept(B)
        broken = self.root / 'objects' / A / 'runtime/rbox/tasks/agent.py'
        # Fail before registration/custody, rather than after a successful attempt.
        broken.write_text("# Synthetic agent startup failure.\n# No command was started.\n"
                          "raise RuntimeError('fixture')\n")
        self.spawn(runtime)
        self.state(A, 'NOT_STARTED')
        self.wait_claims(2)
        self.finish(B)
        self.assertEqual(self.database.get(A).attempts, 3)
        self.assertEqual(self.database.get(B).attempts, 1)
