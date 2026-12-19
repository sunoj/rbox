# Low-disk target reclamation under idle-only locks and the runner substitution seam.
# Uses isolated clean fixtures and a synthetic df; no SSH or E2E execution.
from shell_support import run_script
import fcntl
import os
from pathlib import Path
from unittest.mock import patch

from clean_support import ABOVE_FLOOR_KIB, CleanFixture
from rbox import config, runner, scheduling
from rbox.scheduling import target_cap


class TargetPressureTests(CleanFixture):
    def target(self, repo: str, size: int = 32768) -> Path:
        target = self.root / "target" / repo
        (target / "debug/incremental").mkdir(parents=True)
        (target / "debug/incremental/object").write_bytes(b"x" * size)
        (target / "debug/keep").write_text("reusable")
        return target

    def disk(self, free: int, *, recover: bool = False) -> None:
        recovery = ('[[ -d "$HOME/.rbox/target/demo/debug/incremental" ]] || free=' + str(ABOVE_FLOOR_KIB) + '\n'
                    if recover else '')
        self.tool("df", f'free={free}\n' + recovery +
                  'printf "Filesystem 1024-blocks Used Available Capacity Mounted on\\n'
                  'fixture 99999999 1 %s 1%% /\\n" "$free"')

    def admission(self) -> runner.Result:
        box = config.parse_box({"name": "box-a"})
        script = 'set -e\n' + scheduling.maintenance(box, "demo")
        script += 'exec 9>"$HOME/.rbox/lock"\n'
        with patch.object(scheduling, "record_tool", return_value='rbox_record() { :; }\n'):
            script += scheduling.acquire(0, "a" * 32, "demo")
        script += scheduling.admission(box, "demo", "~/current") + '\nprintf admitted'
        return run_script(script, env=self.env)

    def test_low_disk_reclaims_incremental_below_cap_and_rereads_free_space(self) -> None:
        target = self.target("demo")
        other = self.target("other", 4096)
        self.disk(1024, recover=True)
        result = self.admission()
        self.assertEqual(result.code, 0, result.stderr)
        self.assertEqual(result.stdout, b"admitted")
        self.assertFalse((target / "debug/incremental").exists())
        self.assertTrue((target / "debug/keep").exists())
        self.assertTrue((other / "debug/incremental/object").exists())

    def test_pressure_reclaims_other_repo_and_protects_current_smaller_repo(self) -> None:
        target = self.target("demo", 4096)
        other = self.target("other", 65536)
        self.disk(1024)
        result = self.admission()
        self.assertEqual(result.code, 69, result.stderr)
        self.assertTrue((target / "debug/incremental/object").exists())
        self.assertFalse(other.exists())
        self.assertIn(b"pressure", result.stderr)

    def test_exact_free_threshold_preserves_large_warm_target_below_cap(self) -> None:
        target = self.target("demo")
        self.disk(10 * 1024 ** 2)
        result = self.admission()
        self.assertEqual(result.code, 0, result.stderr)
        self.assertTrue((target / "debug/incremental/object").exists())

    def test_remaining_low_disk_refuses_without_resetting_cache_below_cap(self) -> None:
        target = self.target("demo")
        self.disk(1024)
        result = self.admission()
        self.assertEqual(result.code, 69, result.stderr)
        self.assertFalse((target / "debug/incremental").exists())
        self.assertTrue((target / "debug/keep").exists())

    def test_low_disk_does_not_bypass_waiter_or_box_lock(self) -> None:
        target = self.target("demo")
        self.disk(1024)
        for path, mode in ((self.root, fcntl.LOCK_SH), (self.root / "lock", fcntl.LOCK_EX)):
            descriptor = os.open(path, os.O_RDONLY)
            try:
                fcntl.flock(descriptor, mode)
                result = run_script(target_cap.prepare("demo", 1024, 10 * 1024 ** 2),
                                    env=self.env)
                self.assertEqual(result.code, 0, result.stderr)
                self.assertTrue((target / "debug/incremental/object").exists())
            finally:
                os.close(descriptor)

    def test_symlinked_larger_target_is_not_a_reclaimable_candidate(self) -> None:
        target = self.target("demo")
        (self.root / "target/external").symlink_to(self.base)
        self.disk(1024, recover=True)
        result = self.admission()
        self.assertEqual(result.code, 0, result.stderr)
        self.assertFalse((target / "debug/incremental").exists())

    def test_failed_disk_probe_refuses_without_deleting_target(self) -> None:
        target = self.target("demo")
        self.tool("df", "exit 1")
        result = self.admission()
        self.assertNotEqual(result.code, 0)
        self.assertTrue((target / "debug/incremental/object").exists())
