# Box-side Python expiry and LRU reclamation against temporary managed trees.
# Exercises real files and substitutes only free-space probes; no box connections.
import contextlib
import io
import json
import os
from pathlib import Path
from unittest.mock import patch

from clean_support import CleanFixture
from rbox.scheduling import reclamation as gc, targets


class ReclamationTests(CleanFixture):
    def target(self, name: str, *, finished: int | None = None,
               expires: int | None = None, modified: int | None = None) -> Path:
        path = self.directory("target/" + name)
        record: dict[str, object] = {}
        if finished is not None:
            record["finished"] = finished
        if expires is not None:
            record["expires"] = expires
        stamp = self.root / "warm" / name
        stamp.parent.mkdir(exist_ok=True)
        stamp.write_text(json.dumps(record))
        self.age(path, modified)
        return path

    def test_expiry_uses_record_or_newest_mtime_with_strict_boundary(self) -> None:
        now = self.old + gc.LEGACY_TTL
        expired = self.target("expired", expires=now - 1, modified=now)
        legacy = self.target("legacy", modified=self.old - 1)
        boundary = self.target("boundary", expires=now)
        fresh = self.target("fresh", modified=self.old - 1)
        os.utime(fresh / "data", (self.old + 1, self.old + 1))
        with contextlib.redirect_stdout(io.StringIO()) as output:
            gc.expire(self.root, now=now)
        self.assertFalse(expired.exists() or legacy.exists())
        self.assertTrue(boundary.exists() and fresh.exists())
        self.assertFalse((self.root / "warm/expired").exists())
        self.assertEqual(output.getvalue().count(", expired)"), 2)

    def test_no_record_also_expires_and_dry_run_preserves_all_bytes(self) -> None:
        target = self.target("legacy", modified=self.old)
        (self.root / "warm/legacy").unlink()
        before = self.snapshot()
        with contextlib.redirect_stdout(io.StringIO()) as output:
            size = gc.expire(self.root, now=self.old + gc.LEGACY_TTL + 1, dry_run=True)
        self.assertEqual(size, targets.size_kib(target))
        self.assertIn("would remove", output.getvalue())
        self.assertEqual(self.snapshot(), before)
        with contextlib.redirect_stdout(io.StringIO()):
            gc.expire(self.root, now=self.old + gc.LEGACY_TTL + 1)
        self.assertFalse(target.exists())

    def test_lru_prefers_finished_else_mtime_and_stops_at_one_point_five_floor(self) -> None:
        first = self.target("first", finished=1, expires=9999999999, modified=999)
        second = self.target("second", expires=9999999999, modified=2)
        third = self.target("third", finished=3, expires=9999999999, modified=0)
        with patch.object(targets, "disk_free_kib", side_effect=[0, 0, 149, 150]), \
             contextlib.redirect_stdout(io.StringIO()) as output:
            gc.pressure(self.root, 100)
        self.assertFalse(first.exists() or second.exists())
        self.assertTrue(third.exists())
        lines = output.getvalue().splitlines()
        self.assertIn("/first ", lines[0])
        self.assertIn("/second ", lines[1])
        self.assertTrue(all(", pressure)" in line for line in lines))

    def test_pressure_does_nothing_at_floor_and_exhausts_eligible_targets_below_it(self) -> None:
        target = self.target("demo", expires=9999999999)
        with patch.object(targets, "disk_free_kib", return_value=100), \
             contextlib.redirect_stdout(io.StringIO()) as output:
            gc.pressure(self.root, 100)
        self.assertTrue(target.exists())
        self.assertEqual(output.getvalue(), "")
        with patch.object(targets, "disk_free_kib", return_value=0), \
             contextlib.redirect_stdout(io.StringIO()):
            gc.pressure(self.root, 100)
        self.assertFalse(target.exists())

    def test_protected_repo_directory_and_symlinks_are_never_selected(self) -> None:
        repo = self.target("repo", expires=0)
        directory = self.target("directory", expires=0)
        stamp = self.target("stamp", expires=0)
        (self.root / "warm/stamp").unlink()
        (self.root / "warm/stamp").symlink_to(self.base / "keep")
        (self.root / "target/linked").symlink_to(self.base)
        before = self.snapshot()
        with patch.object(targets, "disk_free_kib", return_value=0), \
             contextlib.redirect_stdout(io.StringIO()):
            gc.expire(self.root, now=1, protected_repo="repo", protected=(directory / "data",))
            gc.pressure(self.root, 100, protected_repo="repo", protected=(directory / "data",))
        self.assertTrue(repo.exists() and directory.exists() and stamp.exists())
        self.assertEqual(self.snapshot(), before)

    def test_pruning_all_targets_retains_lifetime_and_can_satisfy_pressure_goal(self) -> None:
        pairs = []
        for name in ("demo", "other"):
            path = self.target(name, expires=9999999999)
            deps = path / "debug/deps"
            deps.mkdir(parents=True)
            old, new = [deps / f"binary-{index:016x}" for index in (1, 2)]
            for index, binary in enumerate((old, new)):
                binary.write_bytes(b"x" * 4096)
                binary.chmod(0o755)
                os.utime(binary, (index + 1, index + 1))
            pairs.append((old, new))
        with patch.object(targets, "disk_free_kib", side_effect=[0, 150]), \
             contextlib.redirect_stdout(io.StringIO()) as output:
            gc.pressure(self.root, 100)
        for old, new in pairs:
            self.assertFalse(old.exists())
            self.assertTrue(new.exists())
        self.assertEqual(output.getvalue().count(", stale)"), 2)
        self.assertEqual(json.loads((self.root / "warm/demo").read_text())["expires"], 9999999999)

    def test_dry_run_simulates_pressure_stop_without_double_counting_expired_targets(self) -> None:
        expired = self.target("expired", expires=0)
        first = self.target("first", finished=1, expires=9999999999)
        second = self.target("second", finished=2, expires=9999999999)
        floor = targets.size_kib(first)
        before = self.snapshot()
        with patch.object(targets, "disk_free_kib", return_value=0), \
             contextlib.redirect_stdout(io.StringIO()) as output:
            freed = gc.expire(self.root, now=1, dry_run=True)
            gc.pressure(self.root, 2 * floor, dry_run=True, estimated=freed, now=1)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(output.getvalue().count(str(expired) + " ("), 1)
        self.assertIn(str(first), output.getvalue())
        self.assertIn(str(second), output.getvalue())
