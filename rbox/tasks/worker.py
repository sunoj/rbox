# Singleton coordinator and legacy supervisor entry for the persistent box inbox.
# Hands supervision to the stdlib launcher before coordinator imports; attempts use the runner.
from collections import Counter
import fcntl
import json
import os
import signal
import sys
import uuid
from pathlib import Path
from subprocess import Popen


def supervise() -> None:
    launcher = Path(__file__).resolve().parents[1] / "launcher/supervisor.py"
    os.execv(sys.executable, [sys.executable, "-I", str(launcher)])


if __name__ == "__main__" and sys.argv[1] == "supervise":
    supervise()

from rbox import runner
from rbox.slots import capacity, repo_capacity
from rbox.launcher.environment import proxy_environment
from rbox.launcher.stop import pause, request_stop, stopped
from rbox.tasks.custody import log_writer
from rbox.tasks.files import alive, boot_id, durable_write, private_directory, process_start, startup_detail
from rbox.tasks.files import pending_startup
from rbox.tasks.model import Record
from rbox.tasks.receive import newest_runtime
from rbox.tasks.store import Store


def service_identity(root: Path, name: str) -> None:
    record = {"pid": os.getpid(), "boot": boot_id(), "start": process_start(os.getpid()),
              "runtime": str(Path(__file__).resolve().parents[2])}
    durable_write(root / (name + ".json"), json.dumps(record).encode())


def environment(runtime: Path) -> dict[str, str]:
    return {"HOME": str(Path.home()), "PATH": "/usr/local/bin:/usr/bin:/bin",
            "PYTHONPATH": str(runtime), **proxy_environment()}


def reconcile(database: Store, record: Record) -> None:
    if database.settle(record.spec.id, record.token):
        return
    if alive(record.pid, record.boot, record.start):
        return
    directory = database.path.parent / "objects" / record.spec.id
    with log_writer(directory) as lease:
        if lease is None:
            return
        recover(database, record)
    database.settle(record.spec.id, record.token)


def recover(database: Store, record: Record) -> None:
    if record.cancel_requested_at is not None:
        return
    if record.state == "PREPARING":
        directory = database.path.parent / "objects" / record.spec.id
        if record.detail or pending_startup(directory, record.token)[0]:
            return
        if record.attempts >= 3:
            database.transition(record.spec.id, record.token, ("PREPARING",), "PREPARING",
                                detail="startup retries exhausted")
            return
        database.transition(record.spec.id, record.token, ("PREPARING",), "QUEUED",
                            token="", pid=0, boot="", start="")
    else:
        database.transition(record.spec.id, record.token, ("STARTING", "RUNNING"), "UNKNOWN",
                            detail="Original attempt outcome is unknown; command was not rerun")


def launch(root: Path, database: Store, record: Record) -> Popen[bytes] | None:
    token = uuid.uuid4().hex
    if not database.transition(record.spec.id, record.token, ("QUEUED",), "PREPARING", token=token):
        if database.get(record.spec.id).cancel_requested_at is not None:
            database.settle(record.spec.id, record.token)
            return None
        raise RuntimeError("Queue claim changed")
    try:
        return spawn_attempt(root, record, token)
    except Exception as error:
        database.not_started(record.spec.id, token, startup_detail(error))
        return None


def spawn_attempt(root: Path, record: Record, token: str) -> Popen[bytes]:
    job = private_directory(Path.home() / ".rbox/jobs" / record.spec.id)
    runtime = root / "objects" / record.spec.id / "runtime"
    log = runtime.parent / "log"
    link = job / "log"
    if link.is_symlink():
        if link.readlink() != log:
            raise ValueError("Task log link changed")
    elif link.exists():
        raise ValueError("Task log link is missing")
    else:
        link.symlink_to(log)
    return runner.spawn([sys.executable, "-P", "-m", "rbox.tasks.agent", "execute", record.spec.id, token],
                        output=runtime.parent / "agent.log", env=environment(runtime))


def installed_capacity(root: Path) -> int:
    try:
        return capacity(root)
    except (OSError, ValueError):
        print('rbox: warning: invalid installed slot capacity; using 1', file=sys.stderr)
        return 1


def installed_repo_capacity(root: Path) -> int:
    try:
        return repo_capacity(root)
    except (OSError, ValueError):
        print('rbox: warning: invalid installed repository slot capacity; using 1', file=sys.stderr)
        return 1


def coordinate(root: Path) -> None:
    database = Store(root / "tasks.sqlite")
    service_identity(root, "coordinator")
    children: dict[str, Popen[bytes]] = {}
    runtime = Path(__file__).resolve().parents[2]
    while not stopped():
        (root / "coordinator-heartbeat").touch(mode=0o600)
        records = database.active()
        children = {key: child for key, child in children.items() if child.poll() is None}
        for record in records:
            if record.cancel_requested_at is not None:
                database.settle(record.spec.id, record.token)
            elif record.state != "QUEUED" and record.spec.id not in children:
                reconcile(database, record)
        records = database.active()
        if all(record.state == "QUEUED" for record in records) and newest_runtime(root) != runtime:
            return
        inflight = {record.spec.id for record in records if record.state != "QUEUED"} | children.keys()
        busy = Counter(database.get(key).spec.repo for key in inflight)
        repo_slots = installed_repo_capacity(root.parent)
        available = installed_capacity(root.parent) - len(inflight)
        for record in records:
            if available <= 0:
                break
            if (record.state == "QUEUED" and record.cancel_requested_at is None
                    and busy[record.spec.repo] < repo_slots):
                child = launch(root, database, record)
                if child is not None:
                    children[record.spec.id] = child
                busy[record.spec.repo] += 1
                available -= 1
        pause(0.2)


def main(operation: str) -> None:
    if operation == "supervise":
        supervise()
        return
    os.umask(0o077)
    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    root = private_directory(Path.home() / ".rbox/inbox")
    with (root / (operation + ".lock")).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        if operation == "coordinate":
            coordinate(root)
        else:
            raise ValueError("Unknown worker operation")


if __name__ == "__main__":
    main(sys.argv[1])
