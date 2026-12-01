# Confirm remote refusal before retiring attempted, never-receipted local tasks.
# Exports mutation; takes delivery.lock then observe.lock and checks the request basis.
import fcntl
from contextlib import contextmanager
from collections.abc import Iterator
from rbox.task_inspection import observation_lock
from rbox.tasks.model import Record, object_json
from rbox.tasks.files import payload_file
from rbox.tasks.store import Store
from pathlib import Path


@contextmanager
def mutation(database: Store, key: str, *, unchanged: bool = False) -> Iterator[Record]:
    basis = database.get(key)
    if unchanged or not basis.delivery_attempted or basis.receipt_received or basis.state != 'LOCAL_PENDING':
        yield basis
        return
    directory = database.path.parent / 'objects' / key
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / 'delivery.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError('Task delivery outcome is unknown: delivery is busy; mutation refused') from None
        with observation_lock(directory):
            record = database.get(key)
            if not unchanged and record.state == 'LOCAL_PENDING' and not record.receipt_received \
                    and record.delivery_attempted:
                confirm(record, payload_file(directory))
            yield record


def confirm(record: Record, package: Path) -> None:
    from rbox.tasks.client import endpoint, remote_for, observation_error
    if not record.binding or not record.generation:
        raise ValueError('Task delivery outcome is unknown: missing binding; mutation refused')
    try:
        remote = remote_for(record)
        result = remote.execute(endpoint('fence', record, str(package.stat().st_size),
                                         record.generation)).check()
        raw = object_json(result.stdout)
    except (OSError, RuntimeError, ValueError) as error:
        diagnostic = observation_error(error)
        classification = diagnostic['classification']
        # Receiver refusal messages contain specific policy reasons, rather than transport output.
        reasons = ('box generation changed', 'task is accepted or published',
                   'box state QUEUED', 'box state PREPARING', 'box state STARTING',
                   'box state RUNNING', 'box state SUCCEEDED', 'box state FAILED',
                   'box state NOT_STARTED', 'box state UNKNOWN', 'box state CANCELLED')
        reason = next((text for text in reasons if text in str(error)), classification)
        if classification == 'identity changed':
            reason = 'refused: ' + diagnostic['message']
        raise ValueError(f'Task delivery outcome is unknown: fence {reason}; mutation refused') from None
    rollback_prone = raw.pop('rollback_prone', None)
    confirmed = {'id': record.spec.id, 'state': 'MISSING',
                 'generation': record.generation, 'fenced': True}
    if type(rollback_prone) is not bool or raw != confirmed:
        from rbox.tasks.model import STATES
        state = raw.get("state")
        reason = state if state in (*STATES, "MISSING") else "invalid response"
        raise ValueError(f"Task retirement refused: unconfirmed fence (box state {reason})")
    if record.accept_sent is not False and rollback_prone:
        raise ValueError('accept was sent to a rollback-prone box; '
                         'its outcome cannot be fenced; mutation refused')
