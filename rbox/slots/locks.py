# Ordered inherited-descriptor locking for generated job and sync launchers.
# Uses live scheduling records for bounded waits; bundled without package installation.
import fcntl
import os
import sys
import time
from pathlib import Path


if __name__ != "__main__":
    from rbox.scheduling.records import alive, holder_detail, read


# Waiter key prefixes of scheduling.exclusive(); a live one closes shared admission.
MAINTENANCE_KINDS = ('ensure', 'clean')


def acquire_locks(timeout: float, descriptors: list[int]) -> int:
    # Reservation SH + box SH -> repo EX -> first free slot EX, never the reverse.
    # All descriptors belong to the parent shell, so the leases survive this helper.
    # Until a slot is won, a live maintenance waiter makes this waiter drop every lease.
    deadline = time.monotonic() + timeout
    announced = False
    key = os.environ.get("RBOX_WAIT_JOB", "")
    stage = 0
    while True:
        if maintenance_waiting():
            stage = release_leases()
        else:
            taken = take(stage, descriptors)
            if taken is not None and stage == 2:
                print(taken)
                return 0
            if taken is not None:
                stage += 1
                continue
        if not announced:
            print(f'rbox: waiting for lock (timeout {timeout:g} s); job {key}; ' +
                  holder_detail(Path.home() / '.rbox'), file=sys.stderr)
            announced = True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            print(f'Box lock not acquired within {timeout:g} s', file=sys.stderr)
            return 75
        time.sleep(min(0.05, remaining))


def take(stage: int, descriptors: list[int]) -> int | None:
    """Try one hierarchy stage without blocking; the won slot index for the last stage."""
    try:
        if stage == 0:
            fcntl.flock(8, fcntl.LOCK_SH | fcntl.LOCK_NB)
            try:
                fcntl.flock(9, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                fcntl.flock(8, fcntl.LOCK_UN)
                raise
        elif stage == 1:
            fcntl.flock(7, fcntl.LOCK_EX | fcntl.LOCK_NB)
        else:
            for index, descriptor in enumerate(descriptors):
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return index
                except BlockingIOError:
                    continue
            return None
    except BlockingIOError:
        return None
    return 0


def release_leases() -> int:
    """Yield to maintenance: drop the repo, box and reservation leases; restart at stage 0."""
    for descriptor in (7, 9, 8):
        fcntl.flock(descriptor, fcntl.LOCK_UN)
    return 0


def maintenance_waiting() -> bool:
    root = Path.home() / '.rbox'
    return any(alive(read(path)) for kind in MAINTENANCE_KINDS
               for path in (root / 'queue').glob(kind + '-*'))


def main() -> None:
    raise SystemExit(acquire_locks(float(sys.argv[1]), list(map(int, sys.argv[2:]))))
