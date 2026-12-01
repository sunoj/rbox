# Expire only frozen input directories of eligible terminal tasks, including crash quarantines.
# Reuses task_work's journal eligibility, pinned records, log lock and confined quarantine removal.
import os
from collections.abc import Callable
import re
import sqlite3
import sys
import uuid
from contextlib import ExitStack
from pathlib import Path

from rbox.clean import task_work
from rbox.scheduling.deletion import parent_descriptor

PREFIX = ".reclaim-input-"


def expire(root: Path, directory: Path, connection: sqlite3.Connection, cutoff: float,
           repo: str, dry_run: bool, box: str) -> int:
    with ExitStack() as held:
        parent = parent_descriptor(root, directory / "input")
        held.callback(os.close, parent)
        total = 0
        for name in os.listdir(parent):
            if not re.fullmatch(re.escape(PREFIX) + "[a-f0-9]{32}", name):
                continue
            private = directory / name
            descriptor = parent_descriptor(root, private / "input")
            held.callback(os.close, descriptor)
            if os.listdir(descriptor) != ["input"]:
                continue
            total += task_work.reclaim(root, private / "input", connection, cutoff, repo, dry_run,
                                       box, descriptor, key=directory.name)
            if not dry_run and not os.listdir(descriptor):
                os.rmdir(name, dir_fd=parent)
        if "input" not in os.listdir(parent):
            return total
        if dry_run:
            return total + task_work.reclaim(root, directory / "input", connection, cutoff, repo,
                                             True, box, key=directory.name)
        name = PREFIX + uuid.uuid4().hex
        os.mkdir(name, mode=0o700, dir_fd=parent)
        descriptor = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        held.callback(os.close, descriptor)
        try:
            return total + task_work.reclaim(root, directory / "input", connection, cutoff, repo,
                                             False, box, descriptor, key=directory.name)
        finally:
            if not os.listdir(descriptor):
                os.rmdir(name, dir_fd=parent)


def clean(root: Path, cutoff: float, repo: str, dry_run: bool, box: str, *,
          stop: Callable[[int], bool] | None = None, protected: tuple[Path, ...] = ()) -> int:
    database = root / "inbox/tasks.sqlite"
    with ExitStack() as held:
        try:
            task_work.regular(root, database)
            parent = parent_descriptor(root, root / "inbox/objects/placeholder")
        except (OSError, ValueError):
            return 0
        held.callback(os.close, parent)
        connection = held.enter_context(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True))
        connection.row_factory = sqlite3.Row
        rows = {row["id"]: row for row in connection.execute("SELECT * FROM tasks").fetchall()}
        total = 0
        for key in os.listdir(parent):
            if stop is not None and stop(total):
                break
            if not re.fullmatch("[a-f0-9]{32}", key):
                continue
            if key not in rows:
                continue
            try:
                if root / "inbox/objects" / key / "input" in protected:
                    continue
                total += expire(root, root / "inbox/objects" / key, connection, cutoff, repo, dry_run, box)
            except (OSError, ValueError, LookupError, TypeError) as error:
                print(f"rbox: retained inbox/objects/{key}/input: {error}", file=sys.stderr)
        return total
