# Best-effort target size reporting during build churn and filesystem failures.
# Uses the runner seam on isolated trees and injected remote metadata errors; no SSH.
import json
import os
import shlex
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from clean_support import CleanFixture
from test_target_overlayfs import devices
from rbox import runner
from rbox.scheduling import target_cap, targets
from unittest.mock import patch


class TargetReportTests(CleanFixture):
    def report(self, preamble: str = "") -> runner.Result:
        argv = shlex.split(target_cap.report())
        argv[2] = preamble + argv[2]
        return runner.run(argv, env=self.env)

    def test_thirty_reports_survive_concurrent_create_delete_churn(self) -> None:
        target = self.directory("target/demo/debug/incremental")
        stop, ready = threading.Event(), threading.Event()

        def churn() -> None:
            while not stop.is_set():
                session = target / "session"
                session.mkdir()
                for index in range(20):
                    (session / str(index)).write_bytes(b"x" * 1024)
                ready.set()
                shutil.rmtree(session)

        with ThreadPoolExecutor(max_workers=1) as pool:
            writer = pool.submit(churn)
            try:
                self.assertTrue(ready.wait(5))
                for _ in range(30):
                    result = self.report()
                    self.assertEqual(result.code, 0, result.stderr)
                    sizes = json.loads(result.stdout)
                    self.assertIn("demo", sizes)
                    self.assertTrue(sizes["demo"] is None or sizes["demo"] >= 0)
            finally:
                stop.set()
                writer.result(timeout=5)

    def test_unmeasurable_repository_is_null_without_losing_healthy_repo(self) -> None:
        self.directory("target/demo")
        self.directory("target/other")
        preamble = '''from pathlib import Path
original_lstat = Path.lstat
def unreadable(path, *args, **kwargs):
    if path.name == "data" and path.parent.name == "demo":
        raise PermissionError("fixture metadata failure")
    return original_lstat(path, *args, **kwargs)
Path.lstat = unreadable
'''
        result = self.report(preamble)
        self.assertEqual(result.code, 0, result.stderr)
        sizes = json.loads(result.stdout)
        self.assertIsNone(sizes["demo"])
        self.assertGreater(sizes["other"], 0)

    def test_symlinked_target_parent_returns_empty_report(self) -> None:
        external = self.base / "external"
        external.mkdir()
        (self.root / "target").symlink_to(external, target_is_directory=True)
        result = self.report()
        self.assertEqual(result.code, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {})

    def test_missing_entries_and_walk_errors_are_skipped_only_for_reporting(self) -> None:
        target = self.directory("target/demo")

        original_scandir = os.scandir

        def vanished_scandir(path: Path) -> Iterator[os.DirEntry[str]]:
            if path == target:
                raise FileNotFoundError("vanished directory")
            return original_scandir(path)

        with patch.object(targets.os, "scandir", side_effect=vanished_scandir):
            self.assertGreaterEqual(targets.report(self.root)["demo"], 0)
            with self.assertRaises(FileNotFoundError):
                targets.size_kib(target)

    def test_report_budget_exhaustion_returns_null(self) -> None:
        self.directory("target/demo")
        with patch.object(targets.time, "monotonic", side_effect=[0, 100, 100]):
            self.assertEqual(targets.report(self.root), {"demo": None})

    def test_large_overlay_target_stops_at_entry_budget_and_reports_unknown(self) -> None:
        target = self.directory("target/demo/debug/deps")
        for index in range(5000):
            (target / f"object-{index}").write_bytes(b"artifact")
        self.directory("target/other")
        with devices():
            started = time.monotonic()
            sizes = targets.report(self.root)
            elapsed = time.monotonic() - started
        self.assertLess(elapsed, targets.REPORT_BUDGET_SECONDS)
        self.assertIsNone(sizes["demo"])
        self.assertGreater(sizes["other"], 0)

    def test_deadline_is_checked_while_reading_a_large_directory(self) -> None:
        target = self.directory("target/demo")
        for index in range(50):
            (target / str(index)).touch()
        original_scandir = os.scandir
        clock = [0.0]

        @contextmanager
        def slow_scandir(path: Path) -> Iterator[Iterator[os.DirEntry[str]]]:
            def entries(children: Iterator[os.DirEntry[str]]) -> Iterator[os.DirEntry[str]]:
                for child in children:
                    if Path(path) == target:
                        clock[0] += 0.1
                    yield child

            with original_scandir(path) as children:
                yield entries(children)

        with patch.object(targets.os, "scandir", side_effect=slow_scandir), patch.object(
                targets.time, "monotonic", side_effect=lambda: clock[0]):
            self.assertEqual(targets.report(self.root), {"demo": None})
        self.assertLessEqual(clock[0], targets.REPORT_BUDGET_SECONDS + 0.1)
