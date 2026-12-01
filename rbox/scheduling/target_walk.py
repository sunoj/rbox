# Stream confined target entries with per-entry deadlines and a reporting entry limit.
# Shared by local accounting and the bundled remote helper; uses stdlib scandir only.
import os
import stat
import time
from collections.abc import Iterator
from pathlib import Path

REPORT_ENTRY_LIMIT = 4096


class SkippedTarget(ValueError):
    pass


def entries(path: Path, *, tolerate_missing: bool = False,
            deadline: float | None = None) -> Iterator[Path]:
    if not path.exists():
        return
    try:
        device = path.stat().st_dev
    except FileNotFoundError:
        if tolerate_missing:
            return
        raise
    yield path
    pending = [path]
    remaining = REPORT_ENTRY_LIMIT
    while pending:
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError("target reporting budget exhausted")
        directory = pending.pop()
        try:
            with os.scandir(directory) as children:
                for entry in children:
                    if deadline is not None:
                        if remaining == 0 or time.monotonic() >= deadline:
                            raise TimeoutError("target reporting budget exhausted")
                        remaining -= 1
                    child = Path(entry.path)
                    try:
                        info = child.lstat()
                    except FileNotFoundError:
                        if tolerate_missing:
                            continue
                        raise
                    if stat.S_ISDIR(info.st_mode):
                        if info.st_dev != device:
                            raise SkippedTarget("target contains another filesystem")
                        pending.append(child)
                    yield child
        except FileNotFoundError:
            if not tolerate_missing:
                raise

