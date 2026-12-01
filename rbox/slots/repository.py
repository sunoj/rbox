# Exclusive repository-wide leases for shared cache and checkout maintenance.
# Bundled with the target helpers for remote cleanup without a package install.
import fcntl
import os
import stat
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

if __name__ == 'rbox.slots.repository':
    from rbox.slots import repo_capacity
    from rbox.scheduling.targets import confined


@contextmanager
def repository_lease(root: Path, repo: str, shared: bool, check_path: Callable[[Path, Path], None],
                     *, own: int | None = None) -> Iterator[bool]:
    directory = root / 'locks'
    with ExitStack() as leases:
        try:
            check_path(root, root / 'repo_slots')
            check_path(root, root / 'slots')
            check_path(root, directory)
            owned = os.fstat(own) if own is not None else None
            if shared:
                directory.mkdir(exist_ok=True)
            for index in range(repo_capacity(root)):
                name = f'repo+{index}+{repo}.lock' if index else f'repo-{repo}.lock'
                path = directory / name
                check_path(root, path)
                flags = os.O_NOFOLLOW | os.O_NONBLOCK | os.O_RDONLY
                if shared:
                    flags |= os.O_CREAT
                try:
                    descriptor = os.open(path, flags, 0o666)
                except FileNotFoundError:
                    # Box EX excludes new jobs, so absent files need not be created.
                    if shared:
                        raise
                    continue
                leases.callback(os.close, descriptor)
                info = os.fstat(descriptor)
                if not stat.S_ISREG(info.st_mode):
                    raise ValueError('Invalid repository lock')
                if owned is None or not os.path.samestat(owned, info):
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (OSError, ValueError):
            leases.close()
            yield False
        else:
            yield True


def reclaim_with_leases(reclaim: Callable[[Path, Path, int, int], None],
                        root: Path, target: Path, cap: int, min_free: int = 0) -> None:
    # The caller already holds reservation and box EX.
    with repository_lease(root, target.name, False, confined) as acquired:
        if acquired:
            reclaim(root, target, cap, min_free)
