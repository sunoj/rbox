# Target admission and reclamation regressions in isolated managed trees.
# Uses the runner seam and filesystem fixtures; no SSH or E2E execution.
from shell_support import run_script
import fcntl
import json
import os
import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from clean_support import CleanFixture
from rbox import clean, runner, scheduling
from rbox.scheduling import target_cap, targets
from unittest.mock import patch


class TargetCapTests(CleanFixture):
    def target(self, repo: str = "demo") -> Path:
        path = self.root / "target" / repo
        path.mkdir(parents=True)
        return path

    def data(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * 32768)

    def execute_cap(self, cap: int = 16) -> runner.Result:
        script = 'set -eu\n' + target_cap.prepare("demo", cap)
        script += target_cap.check("demo", cap) + '\nprintf admitted'
        return run_script(script, env=self.env)

    def test_missing_and_small_targets_are_preserved(self) -> None:
        self.assertEqual(self.execute_cap().stdout, b"admitted")
        target = self.target()
        (target / "keep").write_text("cache")
        before = self.snapshot()
        result = self.execute_cap(128)
        self.assertEqual(result.code, 0, result.stderr)
        self.assertEqual(self.snapshot(), before)

    def test_incremental_is_reclaimed_before_other_artifacts(self) -> None:
        target = self.target()
        self.data(target / "triple/debug/incremental/session/object")
        (target / "triple/debug/keep").write_text("reusable")
        result = self.execute_cap(24)
        self.assertEqual(result.code, 0, result.stderr)
        self.assertFalse((target / "triple/debug/incremental").exists())
        self.assertTrue((target / "triple/debug/keep").exists())
        self.assertIn(b"incremental", result.stderr)

    def test_remaining_oversized_cache_is_reset_and_other_repo_is_untouched(self) -> None:
        target = self.target()
        self.data(target / "release/deps/object")
        other = self.target("other")
        self.data(other / "keep")
        (self.root / "warm").mkdir()
        (self.root / "warm/demo").write_text('{}')
        result = self.execute_cap()
        self.assertEqual(result.code, 0, result.stderr)
        self.assertFalse(target.exists())
        self.assertFalse((self.root / "warm/demo").exists())
        self.assertTrue((other / "keep").exists())

    def test_running_or_waiting_job_prevents_deletion_and_warns_about_oversize(self) -> None:
        target = self.target()
        self.data(target / "debug/incremental/object")
        # Shared directory lock is held from before queue registration through job exit.
        descriptor = os.open(self.root, os.O_RDONLY)
        self.addCleanup(os.close, descriptor)
        fcntl.flock(descriptor, fcntl.LOCK_SH)
        before = self.snapshot()
        result = self.execute_cap()
        self.assertEqual(result.code, 0, result.stderr)
        self.assertEqual(result.stdout, b"admitted")
        self.assertIn(b"target_cap_gib", result.stderr)
        self.assertEqual(self.snapshot(), before)

    def test_box_lock_holder_also_prevents_deletion(self) -> None:
        target = self.target()
        self.data(target / "debug/incremental/object")
        with (self.root / "lock").open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            result = self.execute_cap()
        self.assertEqual(result.code, 0, result.stderr)
        self.assertIn(b"warning", result.stderr)
        self.assertTrue((target / "debug/incremental/object").exists())

    def test_oversized_waiter_runs_after_holder_releases_without_deleting_target(self) -> None:
        target = self.target()
        self.data(target / "debug/incremental/object")
        script = 'set -eu\n' + target_cap.prepare("demo", 16)
        script += 'exec 9>"$HOME/.rbox/lock"\n'
        stub = 'rbox_record() { [[ "$1 $2" != "register waiter" ]] || : > "$HOME/queued"; }\n'
        with patch.object(scheduling, "record_tool", return_value=stub):
            script += scheduling.acquire(5, "a" * 32, "demo")
        script += target_cap.check("demo", 16) + '\nprintf admitted'
        with ThreadPoolExecutor(max_workers=1) as pool, (self.root / "lock").open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            reservation = os.open(self.root, os.O_RDONLY)
            fcntl.flock(reservation, fcntl.LOCK_SH)
            future = pool.submit(run_script, script, env=self.env)
            try:
                deadline = time.monotonic() + 3
                while not (self.home / "queued").exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue((self.home / "queued").exists())
                self.assertFalse(future.done())
                self.assertTrue((target / "debug/incremental/object").exists())
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)
                os.close(reservation)
            result = future.result(timeout=5)
        self.assertEqual(result.code, 0, result.stderr)
        self.assertEqual(result.stdout, b"admitted")
        self.assertIn(b"warning", result.stderr)
        self.assertTrue((target / "debug/incremental/object").exists())

    def test_exact_cap_preserves_target(self) -> None:
        target = self.target()
        self.data(target / "debug/incremental/object")
        before = self.snapshot()
        result = self.execute_cap(targets.size_kib(target))
        self.assertEqual(result.code, 0, result.stderr)
        self.assertEqual(self.snapshot(), before)

    def test_growth_while_queued_warns_and_runs_without_cleanup_after_acquisition(self) -> None:
        target = self.target()
        script = 'set -eu\n' + target_cap.prepare("demo", 16)
        script += 'exec 9>"$HOME/.rbox/lock"\n'
        with patch.object(scheduling, "record_tool", return_value='rbox_record() { :; }\n'):
            script += scheduling.acquire(0, "a" * 32, "demo")
        script += '''python3 - <<'PYTHON'
from pathlib import Path
Path.home().joinpath(".rbox/target/demo/data").write_bytes(b"x" * 32768)
PYTHON
'''
        script += target_cap.check("demo", 16) + '\nprintf admitted'
        result = run_script(script, env=self.env)
        self.assertEqual(result.code, 0, result.stderr)
        self.assertEqual((target / "data").stat().st_size, 32768)
        self.assertEqual(result.stdout, b"admitted")
        self.assertIn(b"warning", result.stderr)

    def test_manual_cache_clean_respects_waiting_job_reservation(self) -> None:
        target = self.target()
        self.data(target / "keep")
        descriptor = os.open(self.root, os.O_RDONLY)
        self.addCleanup(os.close, descriptor)
        fcntl.flock(descriptor, fcntl.LOCK_SH)
        script = clean.script("box-a", repo="demo", level="cache", older_than="0d", lock_timeout=0)
        result = run_script(script, env=self.env)
        self.assertEqual(result.code, 75, result.stderr)
        self.assertTrue((target / "keep").exists())

    def test_symlinked_target_is_skipped_without_touching_destination(self) -> None:
        target = self.target()
        shutil.rmtree(target)
        external = self.base / "external"
        self.data(external / "keep")
        target.symlink_to(external, target_is_directory=True)
        result = self.execute_cap()
        self.assertEqual(result.code, 0, result.stderr)
        self.assertEqual(result.stdout, b"admitted")
        self.assertIn(b"skipped", result.stderr)
        self.assertTrue((external / "keep").exists())

    def test_report_measures_repositories_and_does_not_follow_symlinks(self) -> None:
        target = self.target()
        self.data(target / "artifact")
        (self.root / "target/link").symlink_to(self.base)
        result = run_script(target_cap.report(), env=self.env)
        self.assertEqual(result.code, 0, result.stderr)
        sizes = json.loads(result.stdout)
        self.assertEqual(set(sizes), {"demo", "link"})
        self.assertIsNone(sizes["link"])
        self.assertGreater(sizes["demo"], 0)
