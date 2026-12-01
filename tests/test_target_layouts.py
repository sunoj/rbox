# Unsupported target layouts are non-blocking and Cargo incremental selection is shallow.
# Uses fake homes and the runner seam, with a synthetic device boundary; no real mounts or SSH.
from shell_support import run_script
import shlex

from clean_support import CleanFixture
from rbox import runner
from rbox.scheduling import target_cap


class TargetLayoutTests(CleanFixture):
    def test_symlinked_target_parent_skips_maintenance_and_cap_check(self) -> None:
        external = self.base / "external/demo/debug/incremental"
        external.mkdir(parents=True)
        (external / "keep").write_bytes(b"x" * 32768)
        (self.root / "target").symlink_to(self.base / "external", target_is_directory=True)
        script = 'set -eu\n' + target_cap.prepare("demo", 16) + target_cap.check("demo", 16)
        result = run_script(script, env=self.env)
        self.assertEqual(result.code, 0, result.stderr)
        self.assertIn(b"skipped", result.stderr)
        self.assertTrue((external / "keep").exists())

    def test_nested_filesystem_skips_both_operations_without_removal(self) -> None:
        self.directory("target/demo/debug/incremental")
        self.directory("target/demo/mount")
        before = self.snapshot()
        preamble = '''from pathlib import Path
from types import SimpleNamespace
original_lstat = Path.lstat
def mounted(path, *args, **kwargs):
    info = original_lstat(path, *args, **kwargs)
    return SimpleNamespace(st_dev=info.st_dev + 1, st_mode=info.st_mode) if path.name == "mount" else info
Path.lstat = mounted
'''
        for action in ("prepare", "check"):
            argv = shlex.split(target_cap.command(action, "demo", 1))
            argv[2] = preamble + argv[2]
            result = runner.run(argv, env=self.env)
            self.assertEqual(result.code, 0, result.stderr)
            self.assertIn(b"skipped", result.stderr)
            self.assertEqual(self.snapshot(), before)

    def test_pressure_cleanup_selects_only_profile_incremental_directories(self) -> None:
        cargo = ["debug/incremental", "release/incremental", "custom/incremental",
                 "triple/debug/incremental", "triple/custom/incremental"]
        unrelated = ["incremental", "debug/build/crate/out/incremental",
                     "triple/debug/deps/incremental", "custom/data/nested/incremental"]
        for name in cargo + unrelated:
            self.directory("target/demo/" + name)
        self.tool("df", "printf 'Filesystem 1024-blocks Used Available Capacity Mounted on\\n"
                  "fixture 100 99 1 99%% /\\n'")
        result = run_script(target_cap.prepare("demo", 1048576, 1048576), env=self.env)
        self.assertEqual(result.code, 0, result.stderr)
        for name in cargo:
            self.assertFalse((self.root / "target/demo" / name).exists(), name)
        for name in unrelated:
            self.assertTrue((self.root / "target/demo" / name / "data").exists(), name)
