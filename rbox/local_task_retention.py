# Bound local frozen archives while preserving active tasks and usable delta bases.
# Exports prune and artifact_lock; uses journal metadata and nonblocking per-task locks.
import fcntl
import sys
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

from rbox.journal_rows import scan
from rbox.tasks.model import Record
from rbox.tasks.store import Store

PRUNABLE = ('SUCCEEDED', 'FAILED', 'DISCARDED', 'CANCELLED')
PAYLOAD_AGE = 24 * 60 * 60


@contextmanager
def artifact_lock(directory: Path, name: str = 'artifacts.lock') -> Iterator[bool]:
    if directory.is_symlink() or not directory.is_dir():
        yield False
        return
    path = directory / name
    if path.is_symlink():
        yield False
        return
    with path.open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def protected(records: list[Record], objects: Path) -> set[str]:
    bindings: dict[tuple[str, str, str], str] = {}
    hashes: dict[tuple[str, str, str], set[str]] = {}
    keep: set[str] = set()
    for record in records:
        group = (record.spec.repo, record.spec.box, record.spec.user)
        if record.binding:
            bindings.setdefault(group, record.binding)
        if not record.receipt_received or record.state == 'DISCARDED':
            continue
        if record.binding != bindings.get(group, ''):
            continue
        selected = hashes.setdefault(group, set())
        if len(selected) == 4 or record.digest in selected:
            continue
        directory = objects / record.spec.id
        package = directory / 'payload.tar'
        if directory.is_symlink() or package.is_symlink() or not package.is_file():
            continue
        with artifact_lock(directory) as locked:
            if not locked:
                keep.add(record.spec.id)
                continue
            if package.is_file() and not package.is_symlink():
                keep.add(record.spec.id)
                selected.add(record.digest)
    return keep


def has_artifacts(directory: Path) -> bool:
    if directory.is_symlink() or not directory.is_dir():
        return False
    return any(path.name.startswith('delta-') or path.name in ('payload.tar', 'payload.tar.gz')
               for path in directory.iterdir())


def prune_task(database: Store, record: Record, directory: Path, keep: set[str], now: float) -> None:
    if not has_artifacts(directory):
        return
    with ExitStack() as locks:
        for name in ('delivery.lock', 'artifacts.lock', 'observe.lock'):
            if not locks.enter_context(artifact_lock(directory, name)):
                return
        current = database.get(record.spec.id)
        if current.state not in PRUNABLE:
            return
        for path in directory.iterdir():
            if path.is_symlink() or not path.is_file():
                continue
            if path.name.startswith('delta-'):
                path.unlink()
            elif path.name in ('payload.tar', 'payload.tar.gz'):
                if current.state == 'DISCARDED' or (current.spec.id not in keep
                        and now - path.stat().st_mtime > PAYLOAD_AGE):
                    path.unlink()


def prune() -> None:
    from rbox.tasks.snapshot import journal
    database = journal()
    objects = database.path.parent / 'objects'
    if objects.is_symlink():
        return
    with database.transaction() as connection:
        rows = connection.execute('SELECT * FROM tasks ORDER BY seq DESC').fetchall()
    try:
        records = list(scan(rows, database.decode))
        keep = protected(records, objects)
    except (OSError, ValueError):
        return
    now = time.time()
    for record in records:
        if record.state in PRUNABLE:
            try:
                prune_task(database, record, objects / record.spec.id, keep, now)
            except ValueError as error:
                print(f"rbox: skipping undecodable {error}", file=sys.stderr)
            except OSError:
                continue
