# Generation-scoped durable refusals outside staging and its cleanup lifecycle.
# Inlined receiver helpers serialize retirement with partial/accept staging locks.
import os
import sqlite3
from contextlib import closing
from pathlib import Path


def receiver_generation() -> str:
    return Path('/proc/sys/kernel/random/boot_id').read_text().strip()


def refusal(root: Path, key: str, *, write: bool = False) -> None:
    path = root / 'refusals.sqlite'
    if not write and not path.exists():
        return
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink():
        raise ValueError('Task refusal database must not be a symlink')
    generation = receiver_generation()
    with closing(sqlite3.connect(path, timeout=30)) as connection:
        connection.execute('PRAGMA synchronous=EXTRA')
        connection.execute('CREATE TABLE IF NOT EXISTS refusals (id TEXT PRIMARY KEY, generation TEXT)')
        with connection:
            connection.execute('DELETE FROM refusals WHERE generation != ?', (generation,))
            if write:
                connection.execute('INSERT OR REPLACE INTO refusals VALUES (?,?)', (key, generation))
            elif connection.execute('SELECT 1 FROM refusals WHERE id=?', (key,)).fetchone():
                raise ValueError('Task delivery fenced; retirement was confirmed')
    descriptor = os.open(root, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def fence(root: Path, key: str, expected: str, size: int, generation: str) -> dict[str, object]:
    if __name__ != "__main__":
        from rbox.tasks.receive import partial as staging_partial, inspection as read_inspection
        from rbox.tasks.receive import LAUNCH_PATH as launch_path
    else:
        staging_partial, read_inspection, launch_path = partial, inspection, LAUNCH_PATH
    # Retry of a lost fence response must be idempotent, under the same staging lock.
    with staging_partial(root, key, expected, size, retiring=True) as package:
        if isinstance(package, dict):
            raise ValueError(f"Task retirement refused: box state {package['state']}")
        if generation != receiver_generation():
            raise ValueError('Task retirement refused: box generation changed')
        row, result = read_inspection(root, key, expected, None, launch_path)
        accepted = False
        if (root / "tasks.sqlite").exists():
            with closing(sqlite3.connect(root / "tasks.sqlite")) as connection:
                accepted = connection.execute("SELECT 1 FROM tasks WHERE id=?", (key,)).fetchone() is not None
        published = (root / 'objects' / key).exists()
        if accepted or row is not None or result.get('state') != 'MISSING' or published:
            raise ValueError('Task retirement refused: task is accepted or published')
        refusal(root, key, write=True)
    return {'id': key, 'state': 'MISSING', 'generation': generation, 'fenced': True,
            'rollback_prone': launch_path.exists()}
