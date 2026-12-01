# Regression probes for unknown identities, admission aliases and ancestor replacement.
# Uses temporary managed trees and deletion spies; no real boxes or outside-tree deletion.
import contextlib
import io
import json
import os
import shlex
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

from clean_support import CleanFixture
from rbox import clean, config, scheduling
from rbox.clean import reclamation
from rbox.scheduling import deletion, reclamation as gc, targets


class GcRegressionTests(CleanFixture):
    def test_unknown_repo_with_managed_cwd_keeps_every_target_and_checkout(self) -> None:
        cwd = self.directory("work/demo/old", checkout=True)
        checkout = self.directory("work/bar/old", checkout=True)
        target = self.directory("target/bar")
        job = self.job(1, pid=str(os.getpid()))
        (job / "directory").write_text(str(cwd))
        for pid in (str(os.getpid()), "uncertain"):
            (job / "pid").write_text(pid)
            for action in ("expire", "pressure", "stale"):
                with self.subTest(pid=pid, action=action):
                    for path in (cwd, checkout, target):
                        if not path.exists():
                            self.directory(str(path.relative_to(self.root)), checkout=path != target)
                    if action == "pressure":
                        warm = self.root / "warm/bar"
                        warm.parent.mkdir(exist_ok=True)
                        warm.write_text(json.dumps({"expires": 9999999999}))
                    else:
                        (self.root / "warm/bar").unlink(missing_ok=True)
                    source = (clean.script("box-a", level="cache", all_targets=True)
                              if action == "stale" else reclamation.script(
                                  "box-a", 10 ** 15, expired=action == "expire"))
                    result = self.execute_source(source)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    for path in (cwd, checkout, target):
                        self.assertTrue(path.exists(), result.stdout)

    def execute_source(self, source: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["/bin/bash"], input=source, env=self.env, text=True,
                              capture_output=True, timeout=10)

    def test_admission_physically_resolves_checkout_and_target_aliases(self) -> None:
        box = config.parse_box({"name": "box-a", "min_free_gib": 0})
        for kind in ("checkout", "target"):
            for spelling in ("dot-dot", "symlink"):
                with self.subTest(kind=kind, spelling=spelling):
                    name = kind + "-" + spelling
                    checkout = self.directory(f"work/{name}/old", checkout=True)
                    target = self.directory(f"target/{name}")
                    path = checkout if kind == "checkout" else target
                    if spelling == "symlink":
                        alias = self.home / name
                        alias.symlink_to(path.parent)
                        protected = str(alias / path.name)
                    else:
                        protected = str(self.home) + "/../home//./" + str(path.relative_to(self.home))
                    result = self.execute_source('exec 9>"$HOME/.rbox/lock"\n' +
                                                 scheduling.admission(box, "demo", protected))
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertTrue(path.exists(), result.stderr)
                    self.assertTrue(target.exists(), result.stderr)

    def test_unresolvable_protection_skips_all_removals_with_reason(self) -> None:
        alias = self.home / "loop"
        alias.symlink_to(alias)
        job = self.job(1, exited=True)
        checkout = self.directory("work/bar/old", checkout=True)
        target = self.directory("target/bar")
        result = self.execute_source(reclamation.script("box-a", 10 ** 15, protect=str(alias)))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("protected path could not be resolved safely", result.stdout)
        for path in (job, checkout, target):
            self.assertTrue(path.exists(), result.stdout)

    def test_expiry_rechecks_ancestor_after_selection_before_deletion(self) -> None:
        target = self.directory("target/bar")
        outside = self.base / "outside"
        (outside / "bar").mkdir(parents=True)
        sentinel = outside / "bar/keep"
        sentinel.write_text("untouched")
        original_size = targets.size_kib

        def replace_ancestor(path: Path) -> int:
            size = original_size(path)
            target.parent.rename(self.root / "saved-target")
            target.parent.symlink_to(outside)
            return size

        with patch.object(targets, "size_kib", side_effect=replace_ancestor), \
             patch.object(shutil, "rmtree") as delete, \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            try:
                gc.expire(self.root, now=self.old + gc.LEGACY_TTL + 1)
            except (OSError, ValueError):
                pass
        delete.assert_not_called()
        self.assertEqual(sentinel.read_text(), "untouched")
        self.assertTrue((self.root / "saved-target/bar/data").exists())

    def test_shell_rechecks_ancestor_after_accounting_before_deletion(self) -> None:
        checkout = self.directory("work/bar/old", checkout=True)
        outside = self.base / "outside"
        (outside / "bar/old").mkdir(parents=True)
        sentinel = outside / "bar/old/keep"
        sentinel.write_text("untouched")
        mutation = ('import os; from pathlib import Path; root=Path.home()/".rbox"; '
                    'os.rename(root/"work", root/"saved-work"); '
                    f'(root/"work").symlink_to({str(outside)!r})')
        self.tool("du", "python3 -c " + shlex.quote(mutation) + '\nprintf "1\\t%s\\n" "$2"\n')
        result = self.execute()
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertIn("unsafe removal", result.stderr)
        self.assertEqual(sentinel.read_text(), "untouched")
        self.assertTrue((self.root / "saved-work/bar/old/data").exists())
        self.assertTrue(checkout.parent.parent.is_symlink())

    def test_opened_ancestor_descriptor_cannot_redirect_deletion(self) -> None:
        target = self.directory("target/bar")
        outside = self.base / "outside"
        (outside / "bar").mkdir(parents=True)
        sentinel = outside / "bar/keep"
        sentinel.write_text("untouched")
        original_open = os.open

        def replace_after_open(path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
                               flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
            descriptor = original_open(path, flags, mode, dir_fd=dir_fd)
            if path == "target":
                target.parent.rename(self.root / "saved-target")
                target.parent.symlink_to(outside)
            return descriptor

        with patch.object(deletion.os, "open", side_effect=replace_after_open), \
             contextlib.redirect_stdout(io.StringIO()):
            gc.expire(self.root, now=self.old + gc.LEGACY_TTL + 1)
        self.assertFalse((self.root / "saved-target/bar").exists())
        self.assertEqual(sentinel.read_text(), "untouched")
