# Acquire repository descriptors before trying box slots.
# Bundled after the legacy lock helper so both modes use the same box locking and notices.
import fcntl
import os
import sys
import time
from pathlib import Path

if __name__ != '__main__':
    from rbox.scheduling.records import holder_detail
    from rbox.slots import capacity, repo_capacity
    from rbox.slots.locks import maintenance_waiting, take


def take_repositories(repos: list[int], durable: bool) -> list[int]:
    if durable:
        index = take(2, repos)
        return [] if index is None else [repos[index]]
    for index, descriptor in enumerate(repos):
        if take(2, [descriptor]) is None:
            release_repositories(repos[:index])
            return []
    return repos


def release_repositories(descriptors: list[int]) -> None:
    for descriptor in descriptors:
        fcntl.flock(descriptor, fcntl.LOCK_UN)


def acquire_multiple(timeout: float, slots: list[int], repos: list[int], durable: bool) -> int:
    root = Path.home() / '.rbox'
    deadline = time.monotonic() + timeout
    box = announced = False
    held: list[int] = []
    while True:
        if maintenance_waiting():
            release_repositories(held)
            held = []
            for descriptor in (9, 8):
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            box = False
        elif box:
            if not held:
                held = take_repositories(repos, durable)
            if held:
                slot = take(2, slots)
                if slot is not None:
                    print(slot, held[0])
                    return 0
        elif take(0, slots) is not None:
            if (capacity(root), repo_capacity(root)) != (len(slots), len(repos)):
                print('rbox: installed capacity changed while waiting; retry the command', file=sys.stderr)
                return 75
            box = True
            continue
        if not announced:
            key = os.environ.get('RBOX_WAIT_JOB', '')
            print(f'rbox: waiting for lock (timeout {timeout:g} s); job {key}; ' +
                  holder_detail(root), file=sys.stderr)
            announced = True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            release_repositories(held)
            print(f'Box lock not acquired within {timeout:g} s', file=sys.stderr)
            return 75
        time.sleep(min(0.05, remaining))


def main_multiple() -> None:
    slots, repos = (list(map(int, group.split(','))) for group in sys.argv[2:4])
    raise SystemExit(acquire_multiple(float(sys.argv[1]), slots, repos, sys.argv[4] == 'durable'))
