# Read-only completed-work and durable-queue collection for the standalone box node.
# Exports collect; uses only stdlib SQLite and existing job/task artifacts.
import re
import sqlite3
import stat
from pathlib import Path

DAY = 24 * 3600
TERMINAL = {"SUCCEEDED", "FAILED", "NOT_STARTED", "UNKNOWN", "CANCELLED"}
STATES = TERMINAL | {"LOCAL_PENDING", "QUEUED", "PREPARING", "STARTING", "RUNNING"}
Task = tuple[str, str, int | None]
ERRORS = (OSError, ValueError, sqlite3.Error)


def regular(path: Path) -> float:
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("Invalid work artifact")
    return info.st_mtime


def tasks(path: Path) -> list[Task]:
    try:
        regular(path)
    except FileNotFoundError:
        return []
    connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0)
    try:
        rows = connection.execute("SELECT id, state, command_exit FROM tasks").fetchall()
    finally:
        connection.close()
    result: list[Task] = []
    seen: set[str] = set()
    for key, state, code in rows:
        if (not isinstance(key, str) or not re.fullmatch(r"[a-f0-9]{32}", key)
                or key in seen or not isinstance(state, str) or state not in STATES
                or (code is not None and (type(code) is not int or not 0 <= code <= 255))):
            raise ValueError("Invalid task work record")
        seen.add(key)
        result.append((key, state, code))
    return result


def exit_record(path: Path) -> tuple[float, int]:
    finished = regular(path)
    with path.open("rb") as stream:
        raw = stream.read(65)
    if len(raw) > 64:
        raise ValueError("Oversized job exit record")
    text = raw.strip()
    if not text.isdigit() or len(text) > 3 or not 0 <= int(text) <= 255:
        raise ValueError("Invalid job exit code")
    return finished, int(text)


def task_completion(root: Path, task: Task) -> tuple[float, bool]:
    key, state, code = task
    try:
        finished, exit_code = exit_record(root / "jobs" / key / "exit")
    except FileNotFoundError:
        # Log mtime approximates completion for attempts without an exit artifact.
        finished = regular(root / "inbox/objects" / key / "log")
        exit_code = code
    if state == "SUCCEEDED" and (code is None or exit_code is None):
        raise ValueError("Missing successful task exit code")
    failed = state != "SUCCEEDED" or code not in (None, 0) or exit_code not in (None, 0)
    return finished, failed


def completed(root: Path, records: list[Task], now: float) -> str:
    outcomes = [task_completion(root, task) for task in records if task[1] in TERMINAL]
    task_ids = {task[0] for task in records}
    try:
        jobs = list((root / "jobs").iterdir())
    except FileNotFoundError:
        jobs = []
    for job in jobs:
        if job.name in task_ids or not re.fullmatch(r"[a-f0-9]{32}", job.name):
            continue
        if not job.is_dir():
            raise ValueError("Invalid job work record")
        try:
            finished, code = exit_record(job / "exit")
        except FileNotFoundError:
            continue  # An unfinished legacy job has no completion artifact.
        outcomes.append((finished, code != 0))
    recent = [failed for finished, failed in outcomes if now - DAY <= finished <= now]
    failed = sum(recent)
    return f"{len(recent)} total · {len(recent) - failed} ok / {failed} failed"


def collect(home: Path, now: float) -> dict[str, str]:
    root = home / ".rbox"
    try:
        records = tasks(root / "inbox/tasks.sqlite")
    except ERRORS:
        return {"completed": "?", "queued": "?"}
    queued = sum(task[1] == "QUEUED" for task in records)
    preparing = sum(task[1] == "PREPARING" for task in records)
    queue = f"{queued} queued" + (f" · {preparing} preparing" if preparing else "")
    try:
        completion = completed(root, records, now)
    except ERRORS:
        completion = "?"
    return {"completed": completion, "queued": queue}
