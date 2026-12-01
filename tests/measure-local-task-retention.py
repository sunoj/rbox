# Reproducible local retention timing over 2,000 settled task directories.
# Builds sparse representative archives in a temporary state root; reports first and steady sweeps.
import json
import os
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

from rbox.local_task_retention import prune
from rbox.tasks.model import Spec
from rbox.tasks.snapshot import journal, task_directory

TASKS = 2000
GROUPS = 16
PAYLOAD_BYTES = 96 * 1024 * 1024
DELTA_BYTES = 95 * 1024 * 1024


def sparse_file(path: Path, size: int) -> None:
    with path.open('wb') as stream:
        stream.write(b'fixture')
        stream.truncate(size)


def populate() -> Path:
    database = journal()
    old = time.time() - 25 * 60 * 60
    with database.transaction() as connection:
        for number in range(1, TASKS + 1):
            key = f'{number:032x}'
            spec = Spec(key, 'box-a', 'builder', f'repo-{number % GROUPS}', 'b' * 40,
                        ('true',), (), 1, 'c' * 64, 0, 1)
            directory = task_directory(key)
            directory.mkdir(parents=True)
            (directory / 'spec.json').write_text(spec.encode())
            sparse_file(directory / 'payload.tar', PAYLOAD_BYTES)
            sparse_file(directory / 'delta-fixture', DELTA_BYTES)
            os.utime(directory / 'payload.tar', (old, old))
            connection.execute('INSERT INTO tasks(id,spec,digest,state,command_exit,binding,'
                               'receipt_received,submitted_at) VALUES(?,?,?,?,?,?,?,?)',
                               (key, spec.encode(), f'{number:064x}', 'SUCCEEDED', 0,
                                'binding-a', 1, old))
    return database.path.parent / 'objects'


def measure() -> float:
    started = time.perf_counter()
    prune()
    return time.perf_counter() - started


def main() -> None:
    with tempfile.TemporaryDirectory(prefix='rbox-retention-measure-') as temporary, \
            patch.dict(os.environ, {'XDG_STATE_HOME': temporary}):
        objects = populate()
        first = measure()
        steady = measure()
        print(json.dumps({'tasks': TASKS, 'groups': GROUPS, 'payload_bytes': PAYLOAD_BYTES,
                          'delta_bytes': DELTA_BYTES, 'sparse': True,
                          'first_seconds': first, 'steady_seconds': steady,
                          'retained_payloads': len(list(objects.glob('*/payload.tar'))),
                          'remaining_deltas': len(list(objects.glob('*/delta-*'))),
                          'retained_metadata': len(list(objects.glob('*/spec.json')))}, sort_keys=True))


if __name__ == '__main__':
    main()
