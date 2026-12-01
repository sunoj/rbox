# Serialize shared warm-record updates and guard completion-time checkout removal.
# Bundled with scheduling records only for launchers that can share a repository.
import fcntl
import os
import stat
from collections.abc import Callable
from pathlib import Path

if __name__ != '__main__':
    from rbox.scheduling.records import confined
    from rbox.slots.repository import repository_lease


def finish_with_lease(finish: Callable[[Path, str, str, int, int], None],
                      root: Path, key: str, repo: str, code: int, ttl: int = 86400) -> None:
    try:
        os.fstat(7)
    except OSError:
        # A failed admission can run completion before it owns a repository lease.
        finish(root, key, repo, code, ttl)
        return
    path = root / 'locks/warm-records.lock'
    if not confined(root, path):
        raise ValueError('Unsafe warm record lock path')
    descriptor = os.open(path, os.O_CREAT | os.O_NOFOLLOW | os.O_RDWR | os.O_NONBLOCK, 0o666)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError('Invalid warm record lock')
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        finish(root, key, repo, code, ttl)
    finally:
        os.close(descriptor)


def remove_checkout_with_lease(
        remove: Callable[[Path, Path, str], None], root: Path, job: Path, repo: str) -> None:
    if 'RBOX_SLOT' not in os.environ:
        return

    def check_path(base: Path, path: Path) -> None:
        if not confined(base, path):
            raise ValueError('Unsafe repository lock path')

    with repository_lease(root, repo, True, check_path, own=7) as acquired:
        if acquired:
            remove(root, job, repo)
