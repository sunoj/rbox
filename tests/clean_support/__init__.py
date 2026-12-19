# Temporary managed trees and Linux command adapters for clean script tests.
# Exports CleanFixture; depends only on the standard library and rbox.clean.
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from rbox import clean, config

# Free KiB that stubs report for "enough space": twice the default floor, above pressure's 1.5x.
ABOVE_FLOOR_KIB = 2 * config.Scheduling().min_free_gib * 1024 ** 2


class CleanFixture(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        # Match run's pwd -P records even when the host's temp directory is an alias.
        self.base = Path(temporary.name).resolve()
        self.home = self.base / "home"
        self.root = self.home / ".rbox"
        self.root.mkdir(parents=True)
        (self.root / "lock").touch()
        self.bin = self.base / "bin"
        self.bin.mkdir()
        (self.bin / "python3").symlink_to(sys.executable)
        adapter = Path(__file__).with_name("linux_tools.py").read_text()
        for name in ("cat", "rm", "du", "df", "awk", "find", "date", "stat", "flock"):
            executable = shutil.which(name)
            if ((name == "flock" and not executable)
                    or (name in ("date", "stat") and sys.platform == "darwin")):
                path = self.bin / name
                path.write_text(f"#!{sys.executable}\n" + adapter)
                path.chmod(0o755)
            else:
                assert executable is not None
                (self.bin / name).symlink_to(executable)
        self.env = {**os.environ, "HOME": str(self.home), "PATH": str(self.bin)}
        self.old = int(time.time()) - 10 * 86400

    def directory(self, name: str, *, checkout: bool = False) -> Path:
        path = self.root / name
        path.mkdir(parents=True)
        if checkout:
            (path / ".git").mkdir()
            (path / ".git/HEAD").write_text("ref: refs/heads/task\n")
            (path / ".git/index").touch()
        (path / "data").write_bytes(b"fixture\n" * 1024)
        self.age(path)
        return path

    def age(self, path: Path, timestamp: int | None = None) -> None:
        timestamp = self.old if timestamp is None else timestamp
        for child in [*path.rglob("*"), path]:
            os.utime(child, (timestamp, timestamp), follow_symlinks=False)

    def job(self, number: int, *, exited: bool = False, pid: str | None = None) -> Path:
        path = self.directory(f"jobs/{number:032x}")
        (path / "log").write_text("job log\n")
        (path / "tmp").mkdir()
        if exited:
            (path / "exit").write_text("0\n")
        if pid is not None:
            (path / "pid").write_text(pid + "\n")
        self.age(path)
        return path

    def execute(self, *, level: str = "safe", older_than: str = "7d", dry_run: bool = False,
                all_targets: bool = False, orphans: bool = False, lock_timeout: float = 60,
                repo: str | None = None, targets: tuple[str, ...] = (), already_locked: bool = False,
                protect: str = "") -> subprocess.CompletedProcess[str]:
        script = clean.script("box-a", level=level, older_than=older_than, dry_run=dry_run,
                              all_targets=all_targets, orphans=orphans, lock_timeout=lock_timeout,
                              repo=repo, targets=targets, already_locked=already_locked, protect=protect)
        return subprocess.run(["/bin/bash", "-u"], input=script,
                              env=self.env, text=True, capture_output=True, timeout=10)

    def snapshot(self) -> dict[str, tuple[int, bytes | str]]:
        return {str(path.relative_to(self.home)): (
            path.lstat().st_mtime_ns,
            os.readlink(path) if path.is_symlink() else path.read_bytes() if path.is_file() else b"")
            for path in self.home.rglob("*")}

    def tool(self, name: str, body: str) -> None:
        path = self.bin / name
        path.unlink(missing_ok=True)
        path.write_text("#!/bin/bash\n" + body)
        path.chmod(0o755)
