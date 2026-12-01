# Regressions for exact-HOME teardown, PID reuse, respawn and forced termination.
# Fake proc trees and private stdlib subprocesses exercise cleanup without transport or boxes.
import os
import signal
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

import process_support as support


class HomeCleanupTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.home = self.root / "box"
        self.home.mkdir()
        self.proc = self.root / "proc"
        self.proc.mkdir()
        (self.proc / "self").symlink_to(str(os.getpid()))
        self.real_close = os.close
        for setting in (patch.object(support, "PROC", self.proc),
                        patch.object(support.sys, "platform", "linux"),
                        patch.object(support.os, "kill", side_effect=AssertionError("Numeric PID signal")),
                        patch.object(support.os, "pidfd_open", create=True,
                                     side_effect=lambda pid: 1000000 + pid),
                        patch.object(support.os, "close", side_effect=self.close_descriptor)):
            setting.start()
            self.addCleanup(setting.stop)

    def test_proc_from_another_pid_namespace_refuses_to_signal(self) -> None:
        self.process(101, self.home)
        (self.proc / "self").unlink()
        (self.proc / "self").symlink_to("1")
        with patch.object(support.signal, "pidfd_send_signal", create=True) as send, \
                self.assertRaisesRegex(AssertionError, "PID namespace"):
            support.home_processes(self.home)
        send.assert_not_called()

    def close_descriptor(self, descriptor: int) -> None:
        if descriptor < 1000000:
            self.real_close(descriptor)

    def process(self, pid: int, home: Path, start: str = "100") -> None:
        directory = self.proc / str(pid)
        directory.mkdir(exist_ok=True)
        (directory / "stat").write_text(f"{pid} (name with ) parentheses) S " + "0 " * 18 + start)
        (directory / "environ").write_bytes(b"HOME=" + os.fsencode(home) + b"\0PATH=/usr/bin\0")
        (directory / "cmdline").write_bytes(b"python3\0-P\0-m\0rbox.tasks.worker\0coordinate\0")

    def remove(self, pid: int) -> None:
        directory = self.proc / str(pid)
        for path in directory.iterdir():
            path.unlink()
        directory.rmdir()

    def test_exact_home_selects_all_services_but_preserves_identical_real_command(self) -> None:
        for pid in range(101, 106):
            self.process(pid, self.home)
        self.process(201, self.root / "real-home")
        self.process(202, Path(str(self.home) + "-other"))
        self.assertEqual(support.home_processes(self.home), {pid: "100" for pid in range(101, 106)})

    def test_disappearing_proc_entry_is_harmless(self) -> None:
        (self.proc / "101").mkdir()
        self.assertEqual(support.home_processes(self.home), {})

    def test_unreadable_environment_is_skipped_not_signalled(self) -> None:
        # Non-dumpable build-user processes (e.g. ssh children) hide environ; they are not fixtures.
        self.process(101, self.home)
        self.process(102, self.home)
        original = Path.read_bytes

        def read(path: Path) -> bytes:
            if path.parent.name == "102" and path.name == "environ":
                raise PermissionError("fixture unreadable environment")
            return original(path)

        with patch.object(Path, "read_bytes", read):
            self.assertEqual(support.home_processes(self.home), {101: "100"})

    def test_recycled_pid_is_not_signalled(self) -> None:
        self.process(101, self.home, "200")
        with patch.object(support, "home_processes", return_value={101: "100"}), \
                patch.object(support.signal, "pidfd_send_signal", create=True) as send, \
                patch.object(support.os, "kill") as kill:
            support.signal_home(self.home, signal.SIGTERM, set())
        send.assert_not_called()
        kill.assert_not_called()

    def test_home_changed_before_signal_is_not_signalled(self) -> None:
        self.process(101, self.root / "real-home")
        with patch.object(support, "home_processes", return_value={101: "100"}), \
                patch.object(support.signal, "pidfd_send_signal", create=True) as send, \
                patch.object(support.os, "kill") as kill:
            support.signal_home(self.home, signal.SIGTERM, set())
        send.assert_not_called()
        kill.assert_not_called()

    def test_reuse_after_validation_signals_only_the_pinned_process(self) -> None:
        self.process(101, self.home)
        validate = support.identity
        calls: list[str] = []
        pinned: dict[int, str] = {}

        def open_pid(pid: int) -> int:
            pinned[1000000 + pid] = validate(self.proc / str(pid), self.home)
            return 1000000 + pid

        def identity(directory: Path, home: Path) -> str:
            start = validate(directory, home)
            self.process(101, self.root / "real-home", "200")
            return start

        with patch.object(support, "home_processes", return_value={101: "100"}), \
                patch.object(support.os, "pidfd_open", side_effect=open_pid), \
                patch.object(support, "identity", side_effect=identity), \
                patch.object(support.signal, "pidfd_send_signal", create=True,
                             side_effect=lambda fd, number: calls.append(pinned[fd])), \
                patch.object(support.os, "kill", side_effect=lambda pid, number: calls.append("200")) as kill:
            support.signal_home(self.home, signal.SIGTERM, set())
        self.assertEqual(calls, ["100"])
        kill.assert_not_called()
        self.assertEqual(support.home_processes(self.root / "real-home"), {101: "200"})

    def test_reuse_while_opening_pidfd_is_rejected_and_descriptor_closed(self) -> None:
        self.process(101, self.home)

        def open_pid(pid: int) -> int:
            self.process(pid, self.root / "real-home", "200")
            return 1000000 + pid

        with patch.object(support, "home_processes", return_value={101: "100"}), \
                patch.object(support.os, "pidfd_open", side_effect=open_pid), \
                patch.object(support.signal, "pidfd_send_signal", create=True) as send, \
                patch.object(support.os, "close") as close:
            support.signal_home(self.home, signal.SIGTERM, set())
        send.assert_not_called()
        close.assert_called_once_with(1000101)

    def test_unavailable_pidfds_fail_closed_without_numeric_signalling(self) -> None:
        self.process(101, self.home)
        with patch.object(support.os, "pidfd_open", side_effect=OSError("pidfds unavailable")), \
                patch.object(support.signal, "pidfd_send_signal", create=True) as send, \
                patch.object(support.os, "kill") as kill:
            with self.assertRaisesRegex(OSError, "pidfds unavailable"):
                support.signal_home(self.home, signal.SIGTERM, set())
        send.assert_not_called()
        kill.assert_not_called()

    def test_failed_pidfd_signal_closes_the_descriptor_without_marking_sent(self) -> None:
        self.process(101, self.home)
        sent: set[tuple[int, str, signal.Signals]] = set()
        with patch.object(support.signal, "pidfd_send_signal", create=True,
                          side_effect=PermissionError("signal denied")), \
                patch.object(support.os, "close") as close:
            with self.assertRaisesRegex(PermissionError, "signal denied"):
                support.signal_home(self.home, signal.SIGTERM, sent)
        close.assert_called_once_with(1000101)
        self.assertEqual(sent, set())

    def test_pid_recycled_during_home_discovery_is_not_selected(self) -> None:
        self.process(101, self.home, "100")
        original = Path.read_bytes

        def read(path: Path) -> bytes:
            environment = original(path)
            self.process(101, self.home, "200")
            return environment

        with patch.object(Path, "read_bytes", read):
            self.assertEqual(support.home_processes(self.home), {})

    def test_self_home_is_refused(self) -> None:
        self.process(os.getpid(), self.home)
        with self.assertRaisesRegex(AssertionError, "test runner"):
            support.home_processes(self.home)

    def test_cleanup_catches_respawn_and_escalates_ignored_term_before_removing_home(self) -> None:
        self.process(101, self.home)
        self.process(102, self.home)
        self.process(201, self.root / "real-home")
        calls: list[tuple[int, signal.Signals]] = []

        def kill(pid: int, number: signal.Signals) -> None:
            self.assertTrue(self.home.exists())
            calls.append((pid, number))
            if pid == 102 and number == signal.SIGTERM:
                return
            self.remove(pid)
            if pid == 101:
                self.process(103, self.home)

        def waitfor(predicate: Callable[[], bool], timeout: float) -> bool:
            for _ in range(5):
                if predicate():
                    return True
            return False

        with patch.object(support.signal, "pidfd_send_signal", create=True,
                          side_effect=lambda fd, number: kill(fd - 1000000, number)), \
                patch.object(support, "waitfor", side_effect=waitfor):
            support.cleanup_homes(self.home, (self.home,))
        self.assertFalse(self.home.exists())
        self.assertEqual(support.home_processes(self.root / "real-home"), {201: "100"})
        self.assertIn((103, signal.SIGTERM), calls)
        self.assertIn((102, signal.SIGKILL), calls)
        self.assertEqual(calls.count((102, signal.SIGTERM)), 1)

    def test_survivor_fails_cleanup_and_preserves_home(self) -> None:
        self.process(101, self.home)
        with patch.object(support.signal, "pidfd_send_signal", create=True), \
                patch.object(support, "waitfor", return_value=False):
            with self.assertRaises(ExceptionGroup) as caught:
                support.cleanup_homes(self.home, (self.home,))
        self.assertIn("101", str(caught.exception.exceptions[0]))
        self.assertTrue(self.home.exists())

    def test_cleanup_attempts_every_home_after_a_survivor_failure(self) -> None:
        other = self.root / "other"
        other.mkdir()
        with patch.object(support, "stop_home", side_effect=[AssertionError("survivor 101"), None]) as stop:
            with self.assertRaises(ExceptionGroup):
                support.cleanup_homes(self.root, (self.home, other))
        self.assertEqual([call.args[0] for call in stop.call_args_list], [self.home, other])
        self.assertTrue(self.root.exists())

    def test_final_scan_rejects_a_late_process(self) -> None:
        with patch.object(support, "home_processes", side_effect=[{}, {101: "100"}]):
            with self.assertRaisesRegex(AssertionError, "101"):
                support.stop_home(self.home)


class RecordedCleanupTests(unittest.TestCase):
    def test_recorded_handle_is_terminated_and_reaped_before_home_removal(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary) / "box"
            home.mkdir()
            script = home / "wait.py"
            script.write_text("# Private stdlib process for portable cleanup verification.\n"
                              "# The file marker establishes startup without timing assertions.\n"
                              "from pathlib import Path\nfrom threading import Event\n"
                              "Path.home().joinpath('ready').touch()\nEvent().wait()\n")
            process = subprocess.Popen([sys.executable, str(script)], env={**os.environ, "HOME": str(home)},
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                self.assertTrue(support.waitfor(lambda: (home / "ready").exists(), 30))
                support.cleanup_homes(home, (home,), (process,))
                self.assertIsNotNone(process.returncode)
                self.assertFalse(home.exists())
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=30)


@unittest.skipUnless(sys.platform == "linux", "HOME discovery requires Linux procfs")
class DetachedCleanupTests(unittest.TestCase):
    def test_discovered_detached_term_survivor_is_killed_and_other_home_is_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home, other = root / "box", root / "other"
            home.mkdir()
            other.mkdir()
            script = root / "wait.py"
            script.write_text("# Detached cleanup fixture that deliberately ignores TERM.\n"
                              "# Readiness markers and private HOME isolate the procfs selection.\n"
                              "import signal\nfrom pathlib import Path\nfrom threading import Event\n"
                              "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                              "Path.home().joinpath('ready').touch()\nEvent().wait()\n")
            processes = [subprocess.Popen([sys.executable, str(script)], start_new_session=True,
                                          env={**os.environ, "HOME": str(directory)})
                         for directory in (home, other)]
            try:
                self.assertTrue(support.waitfor(lambda: all((directory / "ready").exists()
                                                           for directory in (home, other)), 30))
                self.assertIn(processes[0].pid, support.home_processes(home))
                support.cleanup_homes(home, (home,))
                self.assertEqual(processes[0].wait(timeout=30), -signal.SIGKILL)
                self.assertIsNone(processes[1].poll())
                self.assertTrue(other.exists())
            finally:
                for process in processes:
                    if process.poll() is None:
                        process.kill()
                    process.wait(timeout=30)
