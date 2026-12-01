# Remote queue records, duration estimates and confined successful checkout removal.
# Executed as a standalone Python script; depends only on Python 3.11 stdlib.
import json
import fcntl
import math
import os
import re
import shutil
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path


def read(path: Path) -> dict[str, object]:
    try:
        value = json.loads(path.read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def number(value: object, default: float = 0) -> float:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else default


def identity(pid: int) -> str:
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
    except (OSError, IndexError):
        return ""


def alive(record: dict[str, object]) -> bool:
    pid = record.get("pid")
    return type(pid) is int and bool(record.get("identity")) and identity(pid) == record["identity"]


def confined(root: Path, path: Path) -> bool:
    try:
        parts = path.relative_to(root).parts
    except ValueError:
        return False
    current = root
    for part in parts:
        current /= part
        if part in (".", "..") or current.is_symlink():
            return False
    return not root.is_symlink()


def write(root: Path, path: Path, record: dict[str, object]) -> None:
    if not confined(root, path):
        raise ValueError("Unsafe scheduling record path")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + f".{os.getpid()}.tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as stream:
        stream.write(json.dumps(record))
    temporary.replace(path)


def register(root: Path, kind: str, key: str, repo: str, pid: int, client_host: str = "") -> None:
    slot = os.environ.get("RBOX_SLOT", "")
    path = root / "queue" / key if kind == "waiter" else (
        root / "holders" / slot if slot.isdigit() and int(slot) > 0 else root / "holder")
    write(root, path, {"job": key, "repo": repo, "pid": pid, "slot": int(slot) if slot.isdigit() else None,
                       "identity": identity(pid), "started": time.time(), "client_host": client_host})


def live_holders(root: Path) -> list[dict[str, object]]:
    paths = [root / "holder", *sorted((root / "holders").glob("*"))]
    return [record for path in paths if alive(record := read(path))]


def holder_detail(root: Path) -> str:
    holders = live_holders(root)
    return " | ".join(describe(root, holder) for holder in holders) if holders else (
        "Lock holder: unknown (no live record)")


def describe(root: Path, holder: dict[str, object]) -> str:
    key = holder.get("job")
    if not isinstance(key, str) or not re.fullmatch(r"(?:(?:sync|ensure)-)?[a-f0-9]{32}", key):
        return "Lock holder: unknown (no live record)"
    kind = key.split("-", 1)[0] if "-" in key else (
        "task" if (root / "inbox/objects" / key).is_dir() else "job")
    host = holder.get("client_host")
    if not isinstance(host, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,253}", host):
        host = "unknown"
    started = number(holder.get("started"))
    age = f"{int(max(0, time.time() - started))}s" if started > 0 and math.isfinite(started) else "unknown"
    repo = holder.get("repo", "-")
    repo = repo if isinstance(repo, str) and repo.isprintable() else "unknown"
    return (f"Lock holder: {kind} {key}; PID {holder['pid']}; client host {host}; age {age}; "
            f"repo {repo}; slot {holder.get('slot', 0)}")


def duration(root: Path, repo: object) -> float:
    if not isinstance(repo, str) or not repo or "/" in repo or repo in (".", ".."):
        return -1
    path = root / "warm" / repo
    return number(read(path).get("duration"), -1) if confined(root, path) else -1


def snapshot(root: Path, repo: str, busy: bool) -> dict[str, object]:
    holders = live_holders(root)
    holder = holders[0] if holders else {}
    queued = [record for path in (root / "queue").glob("*")
              if re.fullmatch(r"(?:sync-)?[a-f0-9]{32}", path.name) and alive(record := read(path))]
    age = max(0, time.time() - number(holder.get("started"))) if holder else 0
    wait = 0.0
    if busy:
        wait = duration(root, holder.get("repo")) - age if holder else -1
        if wait <= 0:
            wait = -1
    for record in queued:
        estimate = duration(root, record.get("repo"))
        wait = wait + estimate if wait >= 0 and estimate > 0 else -1
    slots = int((root / "slots").read_text()) if (root / "slots").is_file() else 1
    free = free_slots(root, slots, holders)
    if busy and not holders:
        free = 0
    result = {"warm": duration(root, repo) > 0, "wait": wait,
            "holder": holder.get("job", "?" if busy else "-"),
            "repo": holder.get("repo", "-"), "age": int(age), "waiting": len(queued) + inbox_waiting(root),
            "warm_repos": warm_repos(root), "jobs_running": jobs_running(root)}
    if (root / "slots").is_file() or any(h.get("slot") is not None for h in holders):
        result.update(slots=slots, free_slots=free, holders=[holder_summary(root, h) for h in holders])
    return result


def free_slots(root: Path, slots: int, holders: list[dict[str, object]]) -> int:
    if any(h.get("repo") == "-" for h in holders):
        return 0
    occupied = {h.get("slot") or 0 for h in holders}
    free = 0
    for slot in range(slots):
        path = root / "locks" / f"slot-{slot}.lock"
        if slot in occupied or not confined(root, path):
            continue
        try:
            with path.open("rb") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            free += 1
        except FileNotFoundError:
            free += 1
        except (OSError, BlockingIOError):
            continue
    return free


def holder_summary(root: Path, holder: dict[str, object]) -> dict[str, object]:
    key = str(holder.get("job", "?"))
    kind = key.split("-", 1)[0] if "-" in key else (
        "task" if (root / "inbox/objects" / key).is_dir() else "job")
    return {"job": key, "repo": holder.get("repo", "-"), "slot": holder.get("slot", 0),
            "kind": kind, "age_s": int(max(0, time.time() - number(holder.get("started"))))}


def inbox_waiting(root: Path) -> int:
    path = root / "inbox/tasks.sqlite"
    if not path.is_file():
        return 0
    with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)) as connection:
        return connection.execute("SELECT count(*) FROM tasks WHERE state='QUEUED'").fetchone()[0]


def protected_paths(root: Path) -> list[str]:
    records = live_holders(root) + [record for path in (root / "queue").glob("*")
                                   if alive(record := read(path))]
    repos = {str(record.get("repo", "")) for record in records}
    return [str(root / kind / repo) for repo in sorted(repos) if repo and repo != "-" and "/" not in repo
            for kind in ("work", "target")]


def warm_repos(root: Path) -> list[str]:
    stamps = {path.name for path in (root / "warm").glob("*")
              if confined(root, path) and path.is_file()}
    targets = {path.name for path in (root / "target").glob("*")
               if confined(root, path) and path.is_dir()}
    return sorted(stamps | targets)


def jobs_running(root: Path) -> int:
    running = 0
    for job in (root / "jobs").glob("*"):
        if not re.fullmatch(r"[a-f0-9]{32}", job.name) or (job / "exit").exists():
            continue
        try:
            pid = int((job / "pid").read_text())
            if pid > 0 and identity(pid):
                running += 1
        except (OSError, ValueError):
            continue
    return running


def other_job_uses(root: Path, job: Path, directory: Path) -> bool:
    for other in (root / "jobs").glob("*"):
        if other == job:
            continue
        try:
            pid = int((other / "pid").read_text())
            os.kill(pid, 0)
        except ProcessLookupError:
            continue
        except (OSError, ValueError):
            if (other / "exit").is_file():
                continue
        try:
            used = Path((other / "directory").read_text().strip())
        except OSError:
            return True
        if used == directory or directory in used.parents or used in directory.parents:
            return True
    return False


def remove_tmp(root: Path, key: str) -> None:
    path = root / "jobs" / key / "tmp"
    if confined(root, path) and path.is_dir():
        shutil.rmtree(path)


def finish(root: Path, key: str, repo: str, code: int, ttl: int = 86400) -> None:
    job = root / "jobs" / key
    remove_tmp(root, key)
    holder = next((h for h in live_holders(root) if h.get("job") == key), {})
    now = time.time()
    elapsed = max(1, now - number(holder.get("started"), now))
    if code == 0:
        remove_checkout(root, job, repo)
    if (job / "directory").is_file() or holder.get("job") == key:
        path = root / "warm" / repo
        if not confined(root, path):
            raise ValueError("Unsafe scheduling record path")
        expires = max(number(read(path).get("expires")), now + ttl)
        record = read(path)
        record.update(finished=now, expires=expires)
        if not (job / "state").is_file() or (job / "state").read_text().strip() != "cancelled":
            record["duration"] = elapsed
        write(root, path, record)


def remove_checkout(root: Path, job: Path, repo: str) -> None:
    try:
        directory = Path((job / "directory").read_text().strip())
        relative = directory.relative_to(root / "work" / repo)
    except (OSError, ValueError):
        return
    if (len(relative.parts) == 1
            and re.fullmatch(r"(?:[a-f0-9]{40}|[a-f0-9]{64})(?:-[a-f0-9]{12})?", relative.name)
            and confined(root, directory) and not other_job_uses(root, job, directory)
            and not processes_use(directory, lock=root / "lock")):
        if directory.is_dir():
            shutil.rmtree(directory)



def main(arguments: list[str]) -> None:
    root = Path.home().resolve() / ".rbox"
    action, *args = arguments
    if action == "snapshot":
        print(json.dumps(snapshot(root, args[0], args[1] == "1")))
    elif action == "protected":
        print("\n".join(protected_paths(root)))
    elif action == "lock-holder":
        print(holder_detail(root))
    elif action == "register":
        register(root, args[0], args[1], args[2], int(args[3]), args[4] if len(args) > 4 else "")
    elif action == "identity":
        print(identity(int(args[0])))
    elif action == "finish":
        finish(root, args[0], args[1], int(args[2]), int(args[3]) if len(args) > 3 else 86400)
    elif action in ("remove", "dequeue"):
        for path in ((root / "queue" / args[0],) if action == "dequeue" else
                     (root / "queue" / args[0], root / "holder", *(root / "holders").glob("*"))):
            if confined(root, path) and (path.name == args[0] or read(path).get("job") == args[0]):
                path.unlink(missing_ok=True)


if __name__ != "__main__":
    from rbox.scheduling.finishing import processes_use

if __name__ == "__main__":
    main(sys.argv[1:])
