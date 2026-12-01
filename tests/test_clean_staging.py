# Staging cleanup regressions for full and delta receivers and their creation locks.
# Uses clean_support fake trees and real receiver contexts; no remote boxes.
import os
import time
from pathlib import Path
from unittest.mock import patch

from clean_support import CleanFixture
from rbox.delivery.reconstruct import delta_partial
from rbox.tasks.receive import partial


class CleanStagingTests(CleanFixture):
    def test_stale_lockless_staging_is_reclaimed_in_both_namespaces(self) -> None:
        for prefix in ("sync.task-", "sync.task-delta-"):
            for already_locked in (False, True):
                with self.subTest(prefix=prefix, already_locked=already_locked):
                    key = ("c" if already_locked else "a") * 32
                    staging = self.directory(prefix + key + "-" + "b" * 64)
                    result = self.execute(already_locked=already_locked)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertFalse(staging.exists(), result.stdout)

    def test_fresh_lockless_staging_is_retained(self) -> None:
        for prefix in ("sync.task-", "sync.task-delta-"):
            staging = self.directory(prefix + "a" * 32 + "-" + "b" * 64)
            self.age(staging, int(time.time()) - 1800)
            for already_locked in (False, True):
                with self.subTest(prefix=prefix, already_locked=already_locked):
                    result = self.execute(already_locked=already_locked)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertTrue(staging.exists(), result.stdout)

    def test_receiver_creation_lock_protects_lockless_staging(self) -> None:
        original_mkdir = Path.mkdir
        observed: list[Path] = []

        def mkdir(path: Path, mode: int = 0o777, parents: bool = False,
                  exist_ok: bool = False) -> None:
            original_mkdir(path, mode=mode, parents=parents, exist_ok=exist_ok)
            if not path.name.startswith("sync.task-"):
                return
            observed.append(path)
            self.assertFalse((path / "lock").exists())
            os.utime(path, (self.old, self.old))
            for already_locked in (False, True):
                result = self.execute(already_locked=already_locked, lock_timeout=0)
                self.assertEqual(result.returncode, 0 if already_locked else 75, result.stderr)
                self.assertTrue(path.exists(), result.stdout)
                self.assertFalse((path / "lock").exists())

        contexts = (partial(self.root / "inbox", "a" * 32, "b" * 64, 32),
                    delta_partial(self.root / "inbox", "a" * 32, "b" * 64, "c" * 64, 32))
        for context in contexts:
            with patch.object(Path, "mkdir", mkdir), context as package:
                self.assertIsInstance(package, Path)
                assert isinstance(package, Path)
                self.age(package.parent)
                result = self.execute(already_locked=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(package.exists(), result.stdout)
        self.assertEqual(len(observed), 2)

    def test_unsafe_staging_lock_is_retained(self) -> None:
        for prefix in ("sync.task-", "sync.task-delta-"):
            staging = self.directory(prefix + "a" * 32 + "-" + "b" * 64)
            (staging / "lock").symlink_to(self.root / "missing")
            self.age(staging)
            for already_locked in (False, True):
                result = self.execute(already_locked=already_locked)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(staging.exists(), result.stdout)
