# Serialize inspect requests and every journal reconciliation for each durable task.
# Exports observation_lock and inspect_and_remember; uses stdlib flock and client transport helpers.
import fcntl
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from rbox import runner
from rbox.remote import Remote
from rbox.task_observation import reconciled


@contextmanager
def observation_lock(directory: Path) -> Iterator[None]:
    # Innermost lock: delivery.lock and collect.lock are taken first; never held across upload.
    with (directory / "observe.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def inspect_and_remember(remote: Remote, key: str, offset: int = 0,
                         timeout: float = runner.POLL_TIMEOUT) -> tuple[dict[str, object], dict[str, object]]:
    from rbox.tasks.client import journal, query, remember, task_directory
    with observation_lock(task_directory(key)):
        record = journal().get(key)
        try:
            raw = query(remote, record, offset, timeout)
        except (OSError, RuntimeError) as error:
            error.observation_basis = record.state
            raise
        receipt = remember(record, reconciled(remote, record, raw))
        return raw, receipt
