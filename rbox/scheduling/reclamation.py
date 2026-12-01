# Expiry and fleet pressure selection with box and candidate repository leases.
# Uses the existing confined target walker/pruner; also bundled for standalone remote execution.
import fcntl
import json
import math
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from contextlib import contextmanager
from collections.abc import Iterator

from rbox.scheduling import targets
from rbox.scheduling.deletion import remove_confined
from rbox.clean import task_work

LEGACY_TTL = 86400


@contextmanager
def repo_lease(root: Path, repo: str, shared: bool) -> Iterator[bool]:
    if not shared:
        yield True
        return
    path = root / 'locks' / f'repo-{repo}.lock'
    try:
        targets.confined(root, path)
        path.parent.mkdir(exist_ok=True)
        lock = path.open('a')
    except (OSError, ValueError):
        yield False
        return
    with lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True


def timestamp(value: object) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        return float(value)
    return None


def metadata(path: Path) -> dict[str, object]:
    try:
        value = json.loads(path.read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def overlaps(path: Path, protected: tuple[Path, ...]) -> bool:
    return any(path == other or path in other.parents or other in path.parents for other in protected)


def candidates(root: Path, protected_repo: str, protected: tuple[Path, ...]
               ) -> list[tuple[float, float, Path]]:
    rows: list[tuple[float, float, Path]] = []
    parent = root / "target"
    try:
        targets.confined(root, parent)
        paths = sorted(parent.iterdir())
    except (OSError, ValueError):
        return rows
    for path in paths:
        if "\n" in path.name or "\r" in path.name:
            continue
        work = root / "work" / path.name
        if path.name == protected_repo or overlaps(path, protected) or overlaps(work, protected):
            continue
        try:
            stamp = root / "warm" / path.name
            for item in (path, stamp, work):
                targets.confined(root, item)
            if stamp.exists() and not stamp.is_file():
                continue
            if not path.is_dir():
                continue
            newest = max(child.lstat().st_mtime for child in targets.entries(path))
            record = metadata(stamp)
            expires = timestamp(record.get("expires")) if "expires" in record else newest + LEGACY_TTL
            if expires is None:
                continue
            finished = timestamp(record.get("finished"))
            rows.append((finished if finished is not None else newest, expires, path))
        except (OSError, ValueError):
            continue
    return sorted(rows)


def report(path: Path, size: int, reason: str, dry_run: bool) -> None:
    verb = "would remove" if dry_run else "removed"
    print(f"rbox: {verb} {path} ({size / 1048576:.1f} GiB, {reason})")


def remove(root: Path, path: Path, reason: str, dry_run: bool, pruned: int = 0) -> int:
    stamp = root / "warm" / path.name
    targets.confined(root, stamp)
    size = targets.size_kib(path) - (pruned if dry_run else 0)
    if not dry_run:
        targets.confined(root, path)
        remove_confined(root, path, directory=True)
        targets.confined(root, stamp)
        remove_confined(root, stamp)
    report(path, size, reason, dry_run)
    return size


def expire(root: Path, *, now: float, dry_run: bool = False, protected_repo: str = "",
           protected: tuple[Path, ...] = (), shared: bool = False) -> int:
    freed = 0
    for _, expires, path in candidates(root, protected_repo, protected):
        if expires < now:
            with repo_lease(root, path.name, shared) as acquired:
                if acquired:
                    freed += remove(root, path, "expired", dry_run)
    return freed


def prune(root: Path, path: Path, dry_run: bool) -> int:
    # Keep lifetime metadata: executable pruning does not end a repository's cache lease.
    paths = targets.stale_executables(root, path)
    freed = targets.prunable_kib(paths)
    for child in paths:
        size = (child.lstat().st_blocks * 512 + 1023) // 1024
        if not dry_run:
            targets.confined(root, child)
            remove_confined(root, child)
        report(child, size, "stale", dry_run)
    return freed


def pressure(root: Path, min_free: int, *, dry_run: bool = False, protected_repo: str = "",
             protected: tuple[Path, ...] = (), estimated: int = 0,
             now: float | None = None, shared: bool = False, started: bool = False) -> int:
    free = targets.disk_free_kib(root.parent) + (estimated if dry_run else 0)
    if free >= min_free * (1.5 if started else 1):
        return 0
    freed = pressure_work(root, min_free, dry_run, estimated, protected)
    if freed and (targets.disk_free_kib(root.parent) +
                  (estimated + freed if dry_run else 0) >= min_free * 1.5):
        return freed
    rows = candidates(root, protected_repo, protected)
    if dry_run and now is not None:
        rows = [row for row in rows if row[1] >= now]
    pruned: dict[Path, int] = {}
    for _, _, path in rows:
        with repo_lease(root, path.name, shared) as acquired:
            if acquired:
                pruned[path] = prune(root, path, dry_run)
                freed += pruned[path]
    for _, _, path in rows:
        free = targets.disk_free_kib(root.parent) + (estimated + freed if dry_run else 0)
        if free >= min_free * 1.5:
            break
        with repo_lease(root, path.name, shared) as acquired:
            if acquired:
                freed += remove(root, path, "pressure", dry_run, pruned.get(path, 0))
    return freed


def pressure_work(root: Path, floor: int, dry_run: bool, estimated: int,
                  protected: tuple[Path, ...]) -> int:
    def enough(freed: int) -> bool:
        free = targets.disk_free_kib(root.parent) + (estimated + freed if dry_run else 0)
        return free >= floor * 1.5

    try:
        if not (root / "task-work").exists() or not (root / "inbox/tasks.sqlite").exists():
            return 0
        if targets.disk_free_kib(root.parent) + (estimated if dry_run else 0) >= floor:
            return 0
        return task_work.clean(root, float("inf"), "", dry_run, "", stop=enough, protected=protected)
    except (OSError, ValueError, LookupError, sqlite3.Error, subprocess.SubprocessError) as error:
        print(f"rbox: task-work pressure cleanup skipped: {error}", file=sys.stderr)
        return 0


def main(arguments: list[str]) -> None:
    action, base, floor, preview, repo, estimate, shared, *paths = arguments
    root = Path(base)
    targets.confined(root, root)
    protected = tuple(Path(path) for path in paths)
    now = time.time()
    if action == "task-work":
        freed = pressure_work(root, int(floor), preview == "1", int(estimate), protected)
    elif action == "expire":
        freed = expire(root, now=now, dry_run=preview == "1", protected_repo=repo,
                       protected=protected, shared=shared == "1")
    else:
        freed = pressure(root, int(floor), estimated=int(estimate), now=now,
                         dry_run=preview == "1", protected_repo=repo, protected=protected,
                         shared=shared == "1", started=action == "pressure-started")
    print(freed)


if __name__ == "__main__":
    main(sys.argv[1:])


if __name__ != "__main__":
    from functools import partial
    from rbox.slots.repository import repository_lease

    repo_lease = partial(repository_lease, check_path=targets.confined)
