# Independent result-delivery supervisor and restartable singleton sender on a build box.
# Uses durable task records and outbox cursors; holds no build or maintenance lock.
import fcntl
import os
import signal
import sys
import time
from pathlib import Path

from rbox import runner
from rbox.launcher.stop import pause, request_stop, stopped
from rbox.results.outbox import deliver
from rbox.tasks.files import private_directory
from rbox.tasks.store import Store
from rbox.tasks.worker import environment, service_identity


def send(root: Path) -> None:
    service_identity(root, "result-sender")
    database = Store(root / "tasks.sqlite")
    while not stopped():
        for record in database.completed():
            if stopped():
                break
            try:
                deliver(root / "objects" / record.spec.id, record, time.time())
            except Exception as error:
                print(f"Result delivery deferred: {type(error).__name__}", file=sys.stderr, flush=True)
        pause(0.5)


def supervise(root: Path) -> None:
    service_identity(root, "result-supervisor")
    runtime = Path(__file__).resolve().parents[2]
    while not stopped():
        child = runner.spawn([sys.executable, "-P", "-m", "rbox.results.sender", "send"],
                             output=root / "result-worker.log", env=environment(runtime))
        while child.poll() is None and not pause(0.5):
            pass
        if stopped():
            child.terminate()
            child.wait(timeout=10)
        else:
            pause(1)


def main(operation: str) -> None:
    os.umask(0o077)
    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    root = private_directory(Path.home() / ".rbox/inbox")
    with (root / ("result-" + operation + ".lock")).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        if operation == "supervise":
            supervise(root)
        elif operation == "send":
            send(root)
        else:
            raise ValueError("Unknown result worker operation")


if __name__ == "__main__":
    main(sys.argv[1])
