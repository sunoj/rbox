# Digest-checked cancellation requests for the shared remote inbox.
# Current journal helpers are carried by the client; frozen agents advertise their capability.
from collections.abc import Callable
import os
import signal
import time
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from rbox.tasks.store import Store


def cancel_task(root: Path, key: str, expected: str) -> None:
    runtime = root / 'objects' / key / 'runtime'
    if 'CANCEL_RUNTIME' in globals():
        import base64
        import zlib
        exec(zlib.decompress(base64.b64decode(CANCEL_RUNTIME)), {})
    from rbox.tasks.store import Store
    from rbox.tasks.files import boot_id
    from rbox.tasks.model import TERMINAL
    if not (root / 'tasks.sqlite').is_file():
        raise ValueError('Unknown remote task; cancellation refused')
    database = Store(root / 'tasks.sqlite')
    if cancel_queued(database, root / 'objects' / key, key, expected):
        return
    descriptor = None
    try:
        with database.transaction() as connection:
            row = connection.execute('SELECT * FROM tasks WHERE id=?', (key,)).fetchone()
            if row is None or row['digest'] != expected:
                raise ValueError('Unknown task or digest mismatch; cancellation refused')
            if row['state'] in TERMINAL:
                return
            if row['state'] == 'LOCAL_PENDING':
                raise ValueError('Undelivered task; use task-discard')
            if not (runtime / 'rbox/task_agent_cancel.py').is_file():
                raise ValueError('Frozen runtime predates cancel support; cancellation refused')
            if row['pid'] and row['boot'] == boot_id():
                descriptor = pin_agent(row['pid'], row['start'])
            connection.execute('UPDATE tasks SET cancel_requested_at=COALESCE(cancel_requested_at,?) '
                               'WHERE id=?', (time.time(), key))
        if descriptor is not None:
            try:
                signal.pidfd_send_signal(descriptor, signal.SIGTERM)
            except ProcessLookupError:
                pass
    finally:
        if descriptor is not None:
            os.close(descriptor)
    database.settle(key, database.get(key).token)


def cancel_queued(database: 'Store', directory: Path, key: str, expected: str) -> bool:
    from rbox.tasks.custody import log_writer
    with log_writer(directory) as lease:
        if lease is None:
            return False
        with database.transaction() as connection:
            row = connection.execute('SELECT * FROM tasks WHERE id=?', (key,)).fetchone()
            if row is None or row['state'] != 'QUEUED':
                return False
            if row['digest'] != expected:
                raise ValueError('Task digest mismatch; cancellation refused')
            connection.execute('UPDATE tasks SET cancel_requested_at=COALESCE(cancel_requested_at,?) '
                               'WHERE id=?', (time.time(), key))
            # Publish before releasing the transaction: old coordinators do not know the request column.
            return database._publish(directory, key, row['token'], connection)


def pin_agent(pid: int, expected: str) -> int | None:
    from rbox.tasks.files import process_start
    try:
        descriptor = os.pidfd_open(pid)
    except ProcessLookupError:
        return None
    except AttributeError:
        raise ValueError('Cancellation requires Linux pidfd support') from None
    if not expected or process_start(pid) != expected:
        os.close(descriptor)
        return None
    if not hasattr(signal, 'pidfd_send_signal'):
        os.close(descriptor)
        raise ValueError('Cancellation requires pidfd_send_signal support')
    return descriptor


def cancel_receipt(root: Path, key: str, expected: str,
                   inspect: Callable[..., dict[str, object]]) -> dict[str, object]:
    receipt = inspect(root, key, expected, 0, no_kick=True)
    state = receipt['state']
    if state == 'MISSING':
        raise ValueError('Unknown remote task; cancellation refused')
    if state == 'LOCAL_PENDING':
        raise ValueError('Undelivered task; use task-discard')
    if state not in ('QUEUED', 'PREPARING', 'STARTING', 'RUNNING'):
        return receipt
    if state != 'QUEUED' and not (root / 'objects' / key / 'runtime/rbox/task_agent_cancel.py').is_file():
        raise ValueError('Frozen runtime predates cancel support; cancellation refused')
    import sys
    sys.path.insert(0, str(root / 'objects' / key / 'runtime'))
    cancel_task(root, key, expected)
    return inspect(root, key, expected, 0, no_kick=True)
