# Stdlib-only inbox supervisor, executable as a file before package imports.
# Owns the singleton lock, coordinator handles, restart backoff and idle hang replacement.
import fcntl
import json
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path

if __package__:
    from .environment import proxy_environment
    from .stop import pause, request_stop, stopped
else:
    # Isolated file execution imports only the sibling stdlib helper before locking.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from environment import proxy_environment
    from stop import pause, request_stop, stopped

STALE_AFTER = 600


def newest_runtime(connection: sqlite3.Connection, root: Path) -> Path | None:
    for (key,) in connection.execute("SELECT id FROM tasks ORDER BY seq DESC"):
        runtime = root / "objects" / key / "runtime"
        if runtime.is_dir():
            return runtime.resolve()
    return None


def write_record(path: Path, data: dict[str, object]) -> None:
    temporary: str | None = None
    try:
        descriptor, temporary = tempfile.mkstemp(dir=path.parent)
        with os.fdopen(descriptor, "w") as stream:
            json.dump(data, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        descriptor = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    except OSError:
        pass
    finally:
        if temporary is not None:
            try:
                Path(temporary).unlink(missing_ok=True)
            except OSError:
                pass


def diagnostic(root: Path, code: int | None, delay: int) -> None:
    # This optional diagnostic never governs selection or restart.
    write_record(root / "coordinator-exit.json", {
        "code": code if code is None or code >= 0 else None,
        "signal": -code if code is not None and code < 0 else None,
        "time": time.time(), "delay": delay})


def service_identity(root: Path) -> None:
    pid = os.getpid()
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    start = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
    write_record(root / "supervisor.json", {"pid": pid, "boot": boot, "start": start,
                                         "runtime": str(Path(__file__).resolve().parents[2])})


def stale(root: Path, started: float) -> bool:
    try:
        return time.time() - (root / "coordinator-heartbeat").stat().st_mtime > STALE_AFTER
    except FileNotFoundError:
        return time.monotonic() - started > STALE_AFTER


def terminate(child: subprocess.Popen[bytes]) -> None:
    if child.poll() is not None:
        return
    child.terminate()
    try:
        child.wait(timeout=10)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait()


def replace_idle(root: Path, runtime: Path, started: float,
                 child: subprocess.Popen[bytes]) -> None:
    if not stale(root, started):
        return
    with closing(sqlite3.connect(root / "tasks.sqlite", timeout=30)) as connection:
        # Fence a resumed coordinator's next claim until its process has exited.
        connection.execute("BEGIN IMMEDIATE")
        try:
            active = connection.execute("SELECT 1 FROM tasks WHERE state IN "
                                        "('PREPARING','STARTING','RUNNING') LIMIT 1").fetchone()
            selected = newest_runtime(connection, root)
            newer = None if selected is None else connection.execute(
                "SELECT 1 FROM tasks WHERE id=? AND seq > (SELECT seq FROM tasks WHERE id=?)",
                (selected.parent.name, runtime.parent.name)).fetchone()
            if active is None and newer is not None and stale(root, started):
                terminate(child)
        finally:
            connection.rollback()


def run_coordinator(root: Path, runtime: Path) -> int | None:
    (root / "coordinator-heartbeat").unlink(missing_ok=True)
    environment = {"HOME": str(Path.home()), "PATH": "/usr/local/bin:/usr/bin:/bin",
                   "PYTHONPATH": str(runtime), **proxy_environment()}
    try:
        with (root / "worker.log").open("ab") as stream:
            child = subprocess.Popen([sys.executable, "-P", "-m", "rbox.tasks.worker", "coordinate"],
                                     stdin=subprocess.DEVNULL, stdout=stream, stderr=stream,
                                     env=environment, start_new_session=True, close_fds=True)
    except OSError:
        return None
    started = time.monotonic()
    try:
        while child.poll() is None and not pause(0.5):
            try:
                replace_idle(root, runtime, started, child)
            except (sqlite3.Error, OSError):
                # An unavailable observation cannot authorize replacement.
                continue
    finally:
        if stopped():
            terminate(child)
    return child.returncode


def supervise(root: Path) -> None:
    delay = 1
    while not stopped():
        with closing(sqlite3.connect(root / "tasks.sqlite", timeout=30)) as connection:
            runtime = newest_runtime(connection, root)
        if runtime is None:
            return
        started = time.monotonic()
        code = run_coordinator(root, runtime)
        if stopped():
            return
        if code == 0 or time.monotonic() - started >= 600:
            delay = 1
        if code == 0:
            pause(1)
            continue
        diagnostic(root, code, delay)
        pause(delay)
        delay = min(delay * 2, 300)


def main() -> None:
    os.umask(0o077)
    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    root = Path.home() / ".rbox/inbox"
    with (root / "supervise.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        service_identity(root)
        supervise(root)


if __name__ == "__main__":
    main()
