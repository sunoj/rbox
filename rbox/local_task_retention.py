# Bound local frozen archives while preserving active tasks and usable delta bases; a group idle
# for BASE_IDLE keeps no bases. Exports prune and artifact_lock; uses journal metadata and
# nonblocking per-task locks.
import fcntl
import sys
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

from rbox.journal_rows import scan
from rbox.tasks.model import COMPLETED, Record
from rbox.tasks.store import Store

PRUNABLE = COMPLETED  # never redelivered: resume answers these from their receipt
PAYLOAD_AGE = 24 * 60 * 60
BASE_IDLE = 7 * 24 * 60 * 60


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


def active_groups(records: list[Record], now: float) -> set[tuple[str, str, str]]:
    """Groups with a task submitted, observed or finished within BASE_IDLE; only they keep bases."""
    active: set[tuple[str, str, str]] = set()
    for record in records:
        times = (record.submitted_at, record.observed_at, record.finished_at)
        seen = max((at for at in times if at), default=0.0)
        if now - seen <= BASE_IDLE:
            active.add((record.spec.repo, record.spec.box, record.spec.user))
    return active


def protected(records: list[Record], objects: Path, now: float) -> set[str]:
    active = active_groups(records, now)
    bindings: dict[tuple[str, str, str], str] = {}
    hashes: dict[tuple[str, str, str], set[str]] = {}
    keep: set[str] = set()
    for record in records:
        group = (record.spec.repo, record.spec.box, record.spec.user)
        if record.binding:
            bindings.setdefault(group, record.binding)
        if group not in active or not record.receipt_received or record.state == 'DISCARDED':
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
    now = time.time()
    try:
        records = list(scan(rows, database.decode))
        keep = protected(records, objects, now)
    except (OSError, ValueError):
        return
    for record in records:
        if record.state in PRUNABLE:
            try:
                prune_task(database, record, objects / record.spec.id, keep, now)
            except ValueError as error:
                print(f"rbox: skipping undecodable {error}", file=sys.stderr)
            except OSError:
                continue
