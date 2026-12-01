# Reclaim terminal task checkouts and provide shared eligibility for frozen input expiry.
# Reads the journal without migration; pins records, locks logs and quarantines deletions.
import fcntl
from contextlib import ExitStack, nullcontext
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path

from rbox.scheduling.deletion import parent_descriptor, remove_confined


def regular(root: Path, path: Path) -> None:
    descriptor = parent_descriptor(root, path)
    try:
        info = os.stat(path.name, dir_fd=descriptor, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("non-regular task record")
    finally:
        os.close(descriptor)


def has_callback(objects: int) -> bool:
    try:
        info = os.stat("callback.json", dir_fd=objects, follow_symlinks=False)
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("non-regular task callback")
    return True


def eligible(key: str, row: sqlite3.Row, cutoff: float, repo: str,
             work: os.stat_result, records: list[int]) -> str:
    try:
        spec = json.loads(row["spec"])
    except (ValueError, TypeError):
        return ""
    if not isinstance(spec, dict) or type(spec.get("version")) is not int or spec["version"] != 1:
        return ""
    state = row["state"]
    if state not in ("SUCCEEDED", "FAILED", "NOT_STARTED", "CANCELLED"):
        return ""
    if repo and spec.get("repo") != repo:
        return ""
    if max(info.st_mtime for info in [work, *(os.fstat(fd) for fd in records)]) >= cutoff:
        return ""
    if len(records) == 1:
        return str(state)
    result, delivery = [json.loads(os.read(fd, os.fstat(fd).st_size)) for fd in records[:2]]
    if not isinstance(result, dict) or not isinstance(delivery, dict):
        return ""
    receipt = result.get("receipt")
    if not isinstance(receipt, dict):
        return ""
    if (receipt.get("id") != key or receipt.get("state") != state
            or receipt.get("payload_hash") != row["digest"]
            or receipt.get("command_exit") != row["command_exit"]
            or delivery.get("acked") is not True
            or delivery.get("offset") != result.get("log_size")
            or result.get("log_size") != os.fstat(records[2]).st_size):
        return ""
    return str(state)


def quarantine_remove(root: Path, path: Path, parent: int, quarantine: int | None,
                      identity: os.stat_result) -> bool:
    if quarantine is None:
        raise ValueError("missing private quarantine")
    os.rename(path.name, path.name, src_dir_fd=parent, dst_dir_fd=quarantine)
    moved = os.stat(path.name, dir_fd=quarantine, follow_symlinks=False)
    if not os.path.samestat(identity, moved):
        try:
            os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            os.rename(path.name, path.name, src_dir_fd=quarantine, dst_dir_fd=parent)
        print(f"rbox: retained changed {path.relative_to(root)}", file=sys.stderr)
        return False
    remove_confined(root, path, directory=True, parent_fd=quarantine)
    return True


def reclaim(root: Path, path: Path, connection: sqlite3.Connection, cutoff: float, repo: str,
            dry_run: bool, box: str, quarantine: int | None = None,
            probe: bool = False, held: ExitStack | None = None, reason: str = "",
            key: str = "") -> int:
    key = key or path.name
    with (nullcontext(held) if held is not None else ExitStack()) as stack:
        def pin(fd: int) -> int:
            stack.callback(os.close, fd)
            return fd

        parent = pin(parent_descriptor(root, path))
        work = pin(os.open(path.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent))
        identity = os.fstat(work)
        objects = pin(parent_descriptor(root, root / "inbox/objects" / key / "log"))
        callback = has_callback(objects)
        names = ("result.json", "result-delivery.json", "log") if callback else ("log",)
        records = [pin(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                               dir_fd=objects)) for name in names]
        if not all(stat.S_ISREG(os.fstat(fd).st_mode) for fd in records):
            return 0
        fcntl.flock(records[-1], fcntl.LOCK_EX | fcntl.LOCK_NB)
        row = connection.execute("SELECT * FROM tasks WHERE id=?", (key,)).fetchone()
        if row is None:
            return 0
        state = eligible(key, row, cutoff, repo, identity, records)
        if not state:
            return 0
        size = int(subprocess.check_output(["du", "-sk", "--", str(path)]).split()[0])
        if has_callback(objects) != callback:
            return 0
        if not all(os.path.samestat(os.fstat(fd), os.stat(name, dir_fd=objects,
                   follow_symlinks=False)) for name, fd in zip(names, records)):
            return 0
        if probe:
            return 1
        if not dry_run:
            if not quarantine_remove(root, path, parent, quarantine, identity):
                return 0
        verb = "would remove" if dry_run else "removed"
        label = f"inbox/objects/{key}/input" if path.name == "input" else f"task-work/{key}"
        print(f"rbox: {box} {verb} {label} ({size / 1048576:.1f} GiB, {reason or state})")
        return size


QUARANTINE_PREFIX = ".reclaim-"


def leftovers(root: Path, path: Path, connection: sqlite3.Connection, cutoff: float,
              repo: str, dry_run: bool, box: str) -> int:
    descriptor = parent_descriptor(root, path / "placeholder")
    with ExitStack() as held:
        held.callback(os.close, descriptor)
        return reclaim_leftovers(root, path, descriptor, connection, cutoff, repo, dry_run, box, held)


def reclaim_leftovers(root: Path, path: Path, descriptor: int, connection: sqlite3.Connection,
                      cutoff: float, repo: str, dry_run: bool, box: str, held: ExitStack) -> int:
    entries = os.listdir(descriptor)
    for name in entries:
        if not re.fullmatch("[a-f0-9]{32}", name):
            raise ValueError("unknown quarantine entry")
        if not reclaim(root, path / name, connection, cutoff, repo, True, box, probe=True, held=held):
            raise ValueError("ineligible quarantine entry")
    if not dry_run:
        for name in entries:
            remove_confined(root, path / name, directory=True, parent_fd=descriptor)
        os.rmdir(path)
    return 0



def oldest(root: Path, path: Path) -> tuple[float, str]:
    try:
        objects = parent_descriptor(root, root / "inbox/objects" / path.name / "log")
        try:
            names = (("result.json", "result-delivery.json", "log")
                     if has_callback(objects) else ("log",))
            newest = max(path.lstat().st_mtime, *(os.stat(name, dir_fd=objects,
                         follow_symlinks=False).st_mtime for name in names))
        finally:
            os.close(objects)
        return newest, path.name
    except (OSError, ValueError):
        return float("inf"), path.name


def clean(root: Path, cutoff: float, repo: str, dry_run: bool, box: str, *,
          stop: Callable[[int], bool] | None = None, protected: tuple[Path, ...] = ()) -> int:
    database = root / "inbox/tasks.sqlite"
    with ExitStack() as stack:
        try:
            regular(root, database)
            parent = parent_descriptor(root, root / "task-work/placeholder")
        except (OSError, ValueError):
            return 0
        stack.callback(os.close, parent)
        connection = stack.enter_context(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True))
        connection.row_factory = sqlite3.Row
        rows = {row["id"]: row for row in connection.execute("SELECT * FROM tasks").fetchall()}
        paths = sorted((root / "task-work").iterdir(), key=lambda path: oldest(root, path))
        quarantine = None
        if not dry_run:
            private = Path(tempfile.mkdtemp(prefix=QUARANTINE_PREFIX, dir=root / "task-work"))
            quarantine = os.open(private, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            stack.callback(os.close, quarantine)
        total = 0
        for path in paths:
            try:
                if stop is not None and stop(total):
                    break
                if any(path == other or path in other.parents or other in path.parents
                       for other in protected):
                    continue
                if path.name.startswith(QUARANTINE_PREFIX):
                    if stop is None:
                        leftovers(root, path, connection, cutoff, repo, dry_run, box)
                elif re.fullmatch("[a-f0-9]{32}", path.name):
                    if path.name in rows:
                        total += reclaim(root, path, connection, cutoff, repo, dry_run, box, quarantine,
                                         reason="pressure" if stop is not None else "")
            except (OSError, ValueError, LookupError, TypeError) as error:
                print(f"rbox: retained task-work/{path.name}: {error}", file=sys.stderr)
        if not dry_run:
            try:
                os.rmdir(private)
            except OSError:
                print(f"rbox: retained quarantine {private.name}", file=sys.stderr)
        return total


if __name__ == "__main__":
    print(clean(Path(sys.argv[1]), float(sys.argv[2]), sys.argv[3], bool(int(sys.argv[4])), sys.argv[5]))
