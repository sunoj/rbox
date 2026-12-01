# Supervise a user command in its own process group without inherited lock descriptors.
# Embedded by shell.command_scope; stdlib signals and subprocesses bound descendant cleanup.
import os
import signal
import subprocess
import sys
import time
from threading import Event
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import resource

GRACE = 0.2


def signal_group(pid: int, number: signal.Signals) -> None:
    try:
        os.killpg(pid, number)
    except (ProcessLookupError, PermissionError):
        pass


def drain(child: subprocess.Popen[bytes]) -> None:
    signal_group(child.pid, signal.SIGCONT)
    signal_group(child.pid, signal.SIGTERM)
    deadline = time.monotonic() + GRACE
    while time.monotonic() < deadline:
        child.poll()
        try:
            os.killpg(child.pid, 0)
        except (ProcessLookupError, PermissionError):
            break
        time.sleep(0.05)
    signal_group(child.pid, signal.SIGKILL)
    child.wait()


def measurement_start() -> tuple[float, "resource.struct_rusage"] | None:
    try:
        import resource
        if not globals().get("MEASUREMENT"):
            return None
        return time.time(), resource.getrusage(resource.RUSAGE_CHILDREN)
    except Exception:
        return None


def measurement_time() -> float | None:
    try:
        return time.time()
    except Exception:
        return None


def measurement_finish(before: tuple[float, "resource.struct_rusage"] | None,
                       finished: float | None) -> None:
    try:
        import json
        import resource
        from pathlib import Path
        path = globals().get("MEASUREMENT")
        if before is None or finished is None or not isinstance(path, str):
            return
        started, previous = before
        usage = resource.getrusage(resource.RUSAGE_CHILDREN)
        data = {"started_at": started, "finished_at": finished,
                "cpu_user_s": usage.ru_utime - previous.ru_utime,
                "cpu_sys_s": usage.ru_stime - previous.ru_stime,
                "max_rss_kib": int(usage.ru_maxrss / (1024 if sys.platform == "darwin" else 1))}
        Path(path).expanduser().write_text(json.dumps(data))
    except Exception:
        pass


def execute(arguments: list[str]) -> int:
    stopped = Event()
    code = 0

    def stop(number: int, frame: object) -> None:
        nonlocal code
        code = 128 + number
        stopped.set()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    finished = None
    completed = False
    before = measurement_start()
    child = subprocess.Popen(["/bin/bash", "--noprofile", "--norc", "-c", '"$@"',
                              "rbox-command", *arguments], start_new_session=True, close_fds=True)
    try:
        while not stopped.is_set():
            try:
                result = child.wait(timeout=0.05)
                completed = True
                finished = measurement_time()
                return result if result >= 0 else 128 - result
            except subprocess.TimeoutExpired:
                continue
        return code
    finally:
        drain(child)
        if not completed:
            finished = measurement_time()
        measurement_finish(before, finished)


if __name__ == "__main__":
    raise SystemExit(execute(sys.argv[1:]))
