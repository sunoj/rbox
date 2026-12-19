# A filesystem out of inodes counts as out of space for probes, admission, cleanup and delivery.
# Fakes df and os.statvfs with the figures of a box whose blocks were free but inodes were not.
import errno
import os
import shutil
import subprocess
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from clean_support import CleanFixture
from rbox import config, jobs, scheduling
from rbox.delivery.capacity import result_capacity, staging_capacity
from rbox.scheduling import deletion, space, targets
from shell_support import run_script

# 128 GiB ext4 with 1,949,696 inodes: 47 GiB used, 81 GiB of blocks free.
BLOCKS = "Filesystem 1024-blocks Used Available Capacity Mounted on\nfixture 134217728 49283072 84934656 37% /\n"
INODES = "Filesystem Inodes IUsed IFree IUse% Mounted on\nfixture {total} {used} {free} 1% /\n"


def stats(free_inodes: int, total: int = 1949696) -> SimpleNamespace:
    return SimpleNamespace(f_frsize=4096, f_blocks=33554432, f_bfree=21233664, f_bavail=21233664,
                           f_files=total, f_ffree=free_inodes, f_favail=free_inodes)


class CappedTests(unittest.TestCase):
    def test_free_inodes_cap_free_blocks_at_the_average_file_size(self) -> None:
        with patch("os.statvfs", return_value=stats(0)):
            self.assertEqual(space.capped(81 * 1024 ** 3, Path("/")), 0)
        with patch("os.statvfs", return_value=stats(1000)):
            used = 1949696 - 1000
            self.assertEqual(space.capped(81 * 1024 ** 3, Path("/")),
                             1000 * ((33554432 - 21233664) * 4096 // used))
        with patch("os.statvfs", return_value=stats(1800000)):
            self.assertEqual(space.capped(81 * 1024 ** 3, Path("/")), 81 * 1024 ** 3)

    def test_filesystem_without_an_inode_count_is_not_capped(self) -> None:
        with patch("os.statvfs", return_value=stats(0, total=0)):
            self.assertEqual(space.capped(5, Path("/")), 5)

    def test_enospc_names_exhausted_inodes_only_when_blocks_remain(self) -> None:
        error = OSError(errno.ENOSPC, "No space left on device", "/missing/sync.task-delta-x")
        with patch("os.statvfs", return_value=stats(0)):
            self.assertIn("no free inodes left of 1949696; 81.0 GiB of blocks are still free",
                          space.explain(error))
        with patch("os.statvfs", return_value=stats(5)):
            self.assertEqual(space.explain(error), str(error))
        self.assertEqual(space.explain(ValueError("other")), "other")

    def test_bundled_copy_runs_without_annotations_or_package(self) -> None:
        source = (deletion.bundle() + space.bundle() + "from rbox.scheduling.space import capped\n"
                  "print(capped(7, '/'))\n")
        self.assertNotIn("Path", space.bundle())
        result = subprocess.run([sys.executable, "-I", "-c", source], capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout, "7\n")

    def test_cleanup_threshold_and_delivery_checks_see_exhausted_inodes(self) -> None:
        home = Path.home()
        with patch("os.statvfs", return_value=stats(0)):
            self.assertEqual(targets.disk_free_kib(home), 0)
            with patch("shutil.disk_usage", return_value=SimpleNamespace(free=81 * 1024 ** 3)):
                with self.assertRaisesRegex(ValueError, r"staging capacity \(0 of 1949696 inodes free"):
                    staging_capacity(home, 1)
                with self.assertRaisesRegex(ValueError, r"0 bytes free; requires 100 bytes "
                                            r"\(0 of 1949696 inodes free; 81.0 GiB of blocks free\)"):
                    result_capacity(home, 100, "pass")


class ShellProbeTests(CleanFixture):
    def fake_df(self, total: int, used: int, free: int) -> None:
        inodes = INODES.format(total=total, used=used, free=free).replace("%", "%%")
        self.tool("df", f'if [[ "$1" == -Pi ]]; then printf {inodes!r}; '
                  f'else printf {BLOCKS.replace("%", "%%")!r}; fi')

    def probe(self) -> str:
        result = run_script(space.SHELL + 'rbox_disk "$HOME"\n', env=self.env)
        self.assertEqual(result.code, 0, result.stderr)
        return result.stdout.decode()

    def test_usable_kib_follows_inodes_and_names_them_only_when_they_cap(self) -> None:
        self.fake_df(1949696, 1949696, 0)
        self.assertEqual(self.probe(), "0 0\n")
        self.fake_df(1949696, 1824063, 125633)
        self.assertEqual(self.probe(), f"{round(125633 * 49283072 / 1824063)} 125633\n")
        self.fake_df(1949696, 100000, 1849696)
        self.assertEqual(self.probe(), "84934656\n")
        self.fake_df(0, 0, 0)
        self.assertEqual(self.probe(), "84934656\n")

    def test_failed_block_probe_is_a_failure_not_zero_free(self) -> None:
        self.tool("df", "exit 1")
        result = run_script("set -eu\n" + space.SHELL + 'rbox_disk "$HOME"\necho reached\n', env=self.env)
        self.assertNotEqual(result.code, 0)
        self.assertEqual(result.stdout, b"")

    def test_admission_refuses_a_box_without_inodes_and_names_them(self) -> None:
        self.fake_df(1949696, 1949696, 0)
        box = replace(config.parse_box({"name": "box-a"}), scheduling=config.Scheduling(min_free_gib=10))
        script = 'set -e\nexec 9>"$HOME/.rbox/lock"\n' + jobs.lock_script(0) + "\n"
        script += scheduling.admission(box, "demo", "~/current") + "printf admitted"
        result = run_script(script, env=self.env)
        self.assertEqual(result.code, 69, result.stderr)
        self.assertIn(b"rbox: box-a 0.0 GiB free; requires 10 GiB (0 inodes free)\n", result.stderr)


if __name__ == "__main__":
    unittest.main()
