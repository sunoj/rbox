# Cancellation reclamation regressions through the real generated cleanup routine.
# Reuses confined task/result fixtures and preserves logs, journals and frozen runtimes.
from clean_support import CleanFixture
import test_task_work_clean


class CancelReclaimTests(CleanFixture):
    task = test_task_work_clean.TaskWorkCleanTests.task

    def test_cancelled_work_is_removed_after_ack(self) -> None:
        removed = self.task(1, 'CANCELLED')
        retained = self.task(2, 'CANCELLED', acked=False)
        result = self.execute()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(removed.exists())
        self.assertTrue(retained.exists())
        self.assertTrue((self.root / 'inbox/objects' / removed.name / 'log').exists())
        self.assertIn('CANCELLED', result.stdout)
