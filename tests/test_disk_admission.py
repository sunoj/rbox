# Disk admission and legacy checkout reclamation against isolated filesystem fixtures.
# Uses the runner seam and clean_support Linux adapters; no host connections.
from shell_support import run_script
import fcntl
import os
from dataclasses import replace

from clean_support import ABOVE_FLOOR_KIB, CleanFixture
from rbox import clean, config, jobs, runner, scheduling


class DiskAdmissionTests(CleanFixture):
    def admission(self, *, threshold: int = 10, protect: str = "~/current") -> runner.Result:
        box = replace(config.parse_box({"name": "box-a"}),
                      scheduling=config.Scheduling(min_free_gib=threshold))
        script = 'set -e\nexec 9>"$HOME/.rbox/lock"\n' + jobs.lock_script(0) + "\n"
        script += scheduling.admission(box, "demo", protect)
        script += "printf admitted"
        return run_script(script, env=self.env)

    def disk(self, free: int) -> None:
        self.tool("df", f"printf 'Filesystem 1024-blocks Used Available Capacity Mounted on\\n"
                  f"fixture 99999999 1 {free} 1%% /\\n'")

    def test_healthy_disk_skips_cleanup_at_exact_configured_threshold(self) -> None:
        checkout = self.directory("work/demo/stale", checkout=True)
        self.disk(12 * 1024 ** 2)
        result = self.admission(threshold=12)
        self.assertEqual(result.code, 0, result.stderr)
        self.assertEqual(result.stdout, b"admitted")
        self.assertTrue(checkout.exists())

    def test_admission_preserves_locked_task_partial_and_reclaims_unlocked_one(self) -> None:
        partial = self.directory("sync.task-" + "a" * 32 + "-" + "b" * 64)
        unlocked = self.directory("sync.task-" + "c" * 32 + "-" + "d" * 64)
        (unlocked / "lock").touch()
        self.disk(1024)
        with (partial / "lock").open("w") as lock:
            self.age(partial)
            self.age(unlocked)
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = self.admission()
        self.assertEqual(result.code, 69, result.stderr)
        self.assertTrue(partial.exists())
        self.assertFalse(unlocked.exists())

    def test_unscoped_clean_reclaims_other_repo_and_rereads_disk(self) -> None:
        checkout = self.directory("work/old", checkout=True)
        (checkout / "target").mkdir()
        (checkout / "target/cache").write_bytes(b"fixture" * 1024)
        self.age(checkout)
        other = self.directory("work/demo/old", checkout=True)
        target = self.directory("target/demo")
        self.tool("df", f'free={ABOVE_FLOOR_KIB}\n[[ ! -d "$HOME/.rbox/work/old" ]] || free=1024\n'
                  'printf "Filesystem 1024-blocks Used Available Capacity Mounted on\\n'
                  'fixture 99999999 1 %s 1%% /\\n" "$free"')
        result = self.admission()
        self.assertEqual(result.code, 0, result.stderr)
        self.assertEqual(result.stdout, b"admitted")
        self.assertFalse(checkout.exists())
        self.assertTrue(other.exists())
        self.assertTrue(target.exists())

    def test_still_short_refuses_with_one_line_and_protects_destination(self) -> None:
        checkout = self.directory("work/demo/current", checkout=True)
        self.disk(1024 ** 2)
        result = self.admission(protect=str(checkout))
        self.assertEqual(result.code, 69)
        self.assertEqual(result.stdout, b"")
        self.assertEqual(result.stderr, b"rbox: box-a 1.0 GiB free; requires 10 GiB\n")
        self.assertTrue(checkout.exists())

    def test_legacy_checkout_dry_run_counts_embedded_target_and_respects_scope(self) -> None:
        checkout = self.directory("work/demo", checkout=True)
        (checkout / "target").mkdir()
        (checkout / "target/cache").write_bytes(b"fixture" * 1024)
        self.age(checkout)
        other = self.directory("work/other/old", checkout=True)
        target = self.directory("target/other")
        self.tool("du", "printf '6291456\\tfixture\\n'")
        before = self.snapshot()
        script = clean.script("box-a", repo="demo", older_than="1d", dry_run=True, level="cache")
        result = run_script(script, env=self.env)
        self.assertEqual(result.code, 0, result.stderr)
        self.assertIn(b"would remove checkout demo", result.stdout)
        self.assertIn(b"would free 6.0 GiB", result.stdout)
        self.assertNotIn(b"checkout other", result.stdout)
        self.assertNotIn(b"target other", result.stdout)
        self.assertEqual(self.snapshot(), before)
        self.assertTrue(other.exists() and target.exists())

    def test_legacy_live_job_or_held_lock_prevents_removal(self) -> None:
        checkout = self.directory("work/demo", checkout=True)
        job = self.job(1, pid=str(os.getpid()))
        (job / "directory").write_text(str(checkout))
        script = clean.script("box-a", repo="demo", older_than="1d", lock_timeout=0)
        result = run_script(script, env=self.env)
        self.assertEqual(result.code, 0, result.stderr)
        self.assertTrue(checkout.exists())
        with (self.root / "lock").open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = run_script(script, env=self.env)
        self.assertEqual(result.code, 75)
        self.assertTrue(checkout.exists())

    def test_cache_removal_invalidates_only_its_repository_warm_stamp(self) -> None:
        target = self.directory("target/demo")
        self.directory("work/other/main", checkout=True)
        other = self.directory("target/other")
        (self.root / "warm").mkdir()
        stamp = self.root / "warm/demo"
        stamp.write_text('{"duration":100}')
        other_stamp = self.root / "warm/other"
        other_stamp.write_text('{"duration":100}')
        script = clean.script("box-a", repo="demo", level="cache")
        result = run_script(script, env=self.env)
        self.assertEqual(result.code, 0, result.stderr)
        self.assertFalse(target.exists() or stamp.exists())
        self.assertTrue(other.exists() and other_stamp.exists())
