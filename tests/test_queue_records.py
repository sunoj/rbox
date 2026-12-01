# Queue estimates, stale-process filtering and completion cleanup on temporary trees.
# Uses stdlib fixtures and mocked Linux process identities; no remote execution.
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from rbox.scheduling import records


class QueueRecordTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / ".rbox"
        self.root.mkdir()
        self.identity = patch.object(records, "identity", side_effect=lambda pid: "live" if pid == 42 else "")
        self.identity.start()
        self.addCleanup(self.identity.stop)
        self.proc = self.root / "proc"
        self.proc.mkdir()
        probe = records.processes_use

        def processes(directory: Path, proc: Path | None = None, lock: Path | None = None) -> bool:
            return probe(directory, self.proc if proc is None else proc, lock)

        process_probe = patch.object(records, "processes_use", side_effect=processes)
        process_probe.start()
        self.addCleanup(process_probe.stop)

    def warm(self, repo: str, duration: int) -> None:
        records.write(self.root, self.root / "warm" / repo, {"duration": duration})

    def test_busy_wait_includes_holder_remaining_and_queued_clients(self) -> None:
        self.warm("demo", 100)
        self.warm("other", 50)
        with patch.object(records.time, "time", return_value=1000):
            records.register(self.root, "holder", "a" * 32, "demo", 42)
            records.register(self.root, "waiter", "b" * 32, "other", 42)
        with patch.object(records.time, "time", return_value=1020):
            report = records.snapshot(self.root, "demo", True)
        self.assertEqual(report, {"warm": True, "wait": 130, "holder": "a" * 32,
                                  "repo": "demo", "age": 20, "waiting": 1,
                                  "warm_repos": ["demo", "other"], "jobs_running": 0})

    def test_dead_reused_pid_and_malformed_waiters_are_not_counted(self) -> None:
        records.register(self.root, "waiter", "dead", "demo", 99)
        records.write(self.root, self.root / "queue/reused", {"pid": 42, "identity": "old"})
        (self.root / "queue/broken").write_text("invalid")
        self.assertEqual(records.snapshot(self.root, "demo", False)["waiting"], 0)
        self.assertEqual(records.snapshot(self.root, "demo", True)["wait"], -1)

    def test_missing_duration_and_overrun_have_unknown_wait(self) -> None:
        with patch.object(records.time, "time", return_value=1000):
            records.register(self.root, "holder", "a" * 32, "demo", 42)
        self.warm("demo", 100)
        with patch.object(records.time, "time", return_value=1101):
            self.assertEqual(records.snapshot(self.root, "demo", True)["wait"], -1)
        records.register(self.root, "waiter", "b" * 32, "cold", 42)
        self.assertEqual(records.snapshot(self.root, "demo", False)["wait"], -1)

    def checkout(self, repo: str = "demo", name: str = "a" * 40) -> tuple[Path, Path]:
        directory = self.root / "work" / repo / name
        directory.mkdir(parents=True)
        (directory / "source").write_text("fixture")
        job = self.root / "jobs" / ("a" * 32)
        job.mkdir(parents=True, exist_ok=True)
        (job / "directory").write_text(str(directory))
        records.register(self.root, "holder", job.name, "demo", 42)
        return directory, job

    def test_success_stamps_repo_and_removes_only_its_sha_sources(self) -> None:
        directory, job = self.checkout()
        other = self.root / "work/other" / ("b" * 40)
        target = self.root / "target/demo"
        other.mkdir(parents=True)
        target.mkdir(parents=True)
        records.finish(self.root, job.name, "demo", 0)
        self.assertFalse(directory.exists())
        self.assertTrue(other.exists())
        self.assertTrue(target.exists())
        self.assertGreater(records.duration(self.root, "demo"), 0)

    def test_success_removes_per_worktree_checkout_but_not_lookalikes(self) -> None:
        for name, removed in (("a" * 40 + "-" + "c" * 12, True), ("a" * 64 + "-" + "c" * 12, True),
                              ("a" * 40 + "-short", False), ("a" * 40 + "-" + "C" * 12, False)):
            with self.subTest(name=name):
                directory, job = self.checkout(name=name)
                records.finish(self.root, job.name, "demo", 0)
                self.assertNotEqual(directory.exists(), removed)

    def test_failure_keeps_sources_and_records_duration(self) -> None:
        directory, job = self.checkout()
        records.finish(self.root, job.name, "demo", 17)
        self.assertTrue(directory.exists())
        self.assertGreater(records.duration(self.root, "demo"), 0)

    def test_custom_paths_other_repos_and_live_jobs_are_retained(self) -> None:
        for repo, name in (("other", "b" * 40), ("demo", "main")):
            directory, job = self.checkout(repo, name)
            records.finish(self.root, job.name, "demo", 0)
            self.assertTrue(directory.exists())
        directory, job = self.checkout()
        other = self.root / "jobs" / ("b" * 32)
        other.mkdir()
        (other / "pid").write_text(str(os.getpid()))
        (other / "directory").write_text(str(directory))
        records.finish(self.root, job.name, "demo", 0)
        self.assertTrue(directory.exists())

    def test_symlinked_repo_is_never_removed(self) -> None:
        directory, job = self.checkout("other")
        (self.root / "work/demo").symlink_to(self.root / "work/other", target_is_directory=True)
        (job / "directory").write_text(str(self.root / "work/demo" / directory.name))
        records.finish(self.root, job.name, "demo", 0)
        self.assertTrue(directory.exists())

    def test_background_process_working_in_checkout_prevents_removal(self) -> None:
        directory, job = self.checkout()
        proc = self.root / "proc/99999999"
        proc.mkdir(parents=True)
        (proc / "cwd").symlink_to(directory, target_is_directory=True)
        self.assertTrue(records.processes_use(directory, proc.parent))
        (proc / "cwd").unlink()
        (proc / "cwd").symlink_to(self.root, target_is_directory=True)
        (proc / "fd").mkdir()
        (proc / "fd/9").symlink_to(self.root / "lock")
        self.assertTrue(records.processes_use(directory, proc.parent, self.root / "lock"))
        with patch.object(records, "processes_use", return_value=True):
            records.finish(self.root, job.name, "demo", 0)
        self.assertTrue(directory.exists())

    def test_success_reclaims_sources_before_writing_stamp(self) -> None:
        directory, job = self.checkout()

        def write(root: Path, path: Path, record: dict[str, object]) -> None:
            self.assertFalse(directory.exists())

        with patch.object(records, "write", side_effect=write):
            records.finish(self.root, job.name, "demo", 0)

    def test_unreadable_process_conservatively_prevents_removal(self) -> None:
        directory, job = self.checkout()
        process = self.proc / "99999999"
        process.mkdir()
        cwd = process / "cwd"
        cwd.symlink_to(directory, target_is_directory=True)
        original = Path.resolve

        def resolve(path: Path, strict: bool = False) -> Path:
            if path == cwd:
                raise PermissionError("Unreadable fixture process")
            return original(path, strict=strict)

        with patch.object(Path, "resolve", resolve):
            self.assertTrue(records.processes_use(directory))
            records.finish(self.root, job.name, "demo", 0)
        self.assertTrue(directory.exists())
