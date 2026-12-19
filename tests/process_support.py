# Test-only cleanup for detached services in private fixture homes.
# Pins Linux identities with pidfds; holds child handles and interruption-safe fixture lifetimes.
from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import time
import unittest
from collections.abc import Callable, Sequence
from pathlib import Path
from threading import Event

PROC = Path("/proc")


def identity(directory: Path, home: Path) -> str:
    fields = (directory / "stat").read_text().rsplit(")", 1)[1].split()
    start = fields[19]
    wanted = b"HOME=" + os.fsencode(home)
    if wanted not in (directory / "environ").read_bytes().split(b"\0"):
        return ""
    current = (directory / "stat").read_text().rsplit(")", 1)[1].split()[19]
    return start if start == current else ""


def home_processes(home: Path) -> dict[int, str]:
    if sys.platform != "linux":
        return {}
    # pidfd_open uses the caller's PID view; refuse when /proc shows another namespace.
    if os.readlink(PROC / "self") != str(os.getpid()):
        raise AssertionError("Fixture cleanup needs /proc from the test runner's PID namespace")
    found: dict[int, str] = {}
    for directory in PROC.glob("[0-9]*"):
        try:
            if os.geteuid() != 0 and directory.stat().st_uid != os.geteuid():
                continue
            start = identity(directory, home)
            if start:
                found[int(directory.name)] = start
        except (FileNotFoundError, ProcessLookupError):
            continue
        except PermissionError:
            # A non-dumpable process hides its environment; unprovable HOME is never signalled.
            continue
    if os.getpid() in found:
        raise AssertionError("Fixture cleanup would signal the test runner")
    return found


def signal_home(home: Path, number: signal.Signals,
                sent: set[tuple[int, str, signal.Signals]]) -> dict[int, str]:
    found = home_processes(home)
    for pid, start in found.items():
        key = (pid, start, number)
        if key in sent:
            continue
        if not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal"):
            raise RuntimeError("Fixture cleanup requires Linux pidfd support")
        try:
            # Pin the process before validation so PID reuse cannot redirect the signal.
            # HOME is read at validation; fixture services never exec with a different HOME.
            descriptor = os.pidfd_open(pid)
            try:
                if identity(PROC / str(pid), home) == start:
                    signal.pidfd_send_signal(descriptor, number)
                    sent.add(key)
            finally:
                os.close(descriptor)
        except (FileNotFoundError, ProcessLookupError):
            pass
    return found


def waitfor(predicate: Callable[[], bool], timeout: float, interval: float = 0.05) -> bool:
    """Poll until predicate holds; the timeout is a ceiling, so a generous one costs nothing."""
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            return False
        Event().wait(interval)
    return True


def stop_home(home: Path, processes: Sequence[subprocess.Popen[bytes]] = ()) -> None:
    sent: set[tuple[int, str, signal.Signals]] = set()
    handled: set[tuple[int, signal.Signals]] = set()

    def stopped(number: signal.Signals) -> bool:
        for process in processes:
            if (process.poll() is None and sys.platform != "linux"
                    and (process.pid, number) not in handled):
                process.send_signal(number)
                handled.add((process.pid, number))
        # Repeated discovery catches contenders, older runtimes and respawned children.
        remaining = signal_home(home, number, sent)
        return not remaining and all(process.poll() is not None for process in processes)

    if not waitfor(lambda: stopped(signal.SIGTERM), 15):
        waitfor(lambda: stopped(signal.SIGKILL), 30)
    for process in processes:
        if process.poll() is not None:
            process.wait()
    remaining = home_processes(home)
    recorded = [process.pid for process in processes if process.poll() is None]
    if remaining or recorded:
        raise AssertionError(f"Processes remain with HOME={home}: {sorted(set(remaining) | set(recorded))}")


def stop_homes(homes: Sequence[Path], processes: Sequence[subprocess.Popen[bytes]] = ()) -> None:
    errors: list[BaseException] = []
    for home in homes:
        try:
            stop_home(home, processes)
        except BaseException as error:
            errors.append(error)
    # On failure leave the fixture available for investigation, with its HOME intact.
    if errors:
        raise BaseExceptionGroup("Fixture process cleanup failed", errors)


def cleanup_homes(root: Path, homes: Sequence[Path],
                  processes: Sequence[subprocess.Popen[bytes]] = ()) -> None:
    stop_homes(homes, processes)
    shutil.rmtree(root)


class FixtureCase(unittest.TestCase):
    """Drain pending cleanups even when unittest propagates KeyboardInterrupt."""

    def run(self, result: unittest.TestResult | None = None) -> unittest.TestResult:
        try:
            return super().run(result)
        finally:
            errors: list[BaseException] = []
            while self._cleanups:
                function, args, kwargs = self._cleanups.pop()
                try:
                    self._callCleanup(function, *args, **kwargs)
                except BaseException as error:
                    errors.append(error)
            if errors:
                raise BaseExceptionGroup("Interrupted fixture cleanup failed", errors)
