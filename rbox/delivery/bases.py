# Verified plain-tar bases with bounded retention under a single inbox directory flock.
# The same exclusive lock serializes retention, eviction, clean and reconstruction.
import fcntl
import hashlib
import os
import re
import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

BASE_REPO_LIMIT = 2
BASE_BYTE_LIMIT = 1024 * 1024 ** 2


def base_digest(value: str) -> str:
    if not re.fullmatch(r'[a-f0-9]{64}', value):
        raise ValueError('Invalid delta base digest')
    return value


@contextmanager
def base_lock(root: Path) -> Iterator[Path]:
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    directory = root / 'bases'
    if root.is_symlink() or directory.is_symlink():
        raise ValueError('Delta base store must not be a symlink')
    directory.mkdir(exist_ok=True, mode=0o700)
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield directory
    finally:
        os.close(descriptor)


def base_files(directory: Path) -> list[Path]:
    return sorted((path for path in directory.glob('*/*')
                   if re.fullmatch(r'[a-f0-9]{64}', path.name) and path.is_file()
                   and not path.is_symlink() and not path.parent.is_symlink()),
                  key=lambda path: (path.stat().st_mtime_ns, str(path)), reverse=True)


def evict_bases(directory: Path, cap: int = BASE_BYTE_LIMIT) -> None:
    counts: dict[str, int] = {}
    total = 0
    for path in base_files(directory):
        count = counts.get(path.parent.name, 0)
        size = path.stat().st_size
        if count >= BASE_REPO_LIMIT or total + size > cap:
            path.unlink()
        else:
            counts[path.parent.name] = count + 1
            total += size


def retain_base(root: Path, package: Path, repo: str, expected: str) -> None:
    with package.open('rb') as stream:
        if stream.read(2) == b'\x1f\x8b':
            return
    base_digest(expected)
    if not repo or repo in ('.', '..') or '/' in repo:
        raise ValueError('Invalid delta base repository')
    with base_lock(root) as directory:
        target = directory / repo
        if target.is_symlink():
            raise ValueError('Delta base repository must not be a symlink')
        target.mkdir(exist_ok=True, mode=0o700)
        destination = target / expected
        if destination.is_symlink():
            raise ValueError('Delta base must not be a symlink')
        destination.unlink(missing_ok=True)
        os.link(package, destination)
        destination.chmod(0o600)
        os.utime(destination, None)
        with destination.open('rb') as stream:
            os.fsync(stream.fileno())
        evict_bases(directory)
        for path in (target, directory):
            descriptor = os.open(path, os.O_RDONLY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)


def find_base(directory: Path, expected: str) -> Path | None:
    base_digest(expected)
    return next((path for path in base_files(directory) if path.name == expected), None)


def verify_base(path: Path, expected: str) -> bool:
    with path.open('rb') as stream:
        checksum = hashlib.sha256()
        while data := stream.read(4 * 1024 ** 2):
            checksum.update(data)
    return checksum.hexdigest() == expected


def clean_bases(root: Path, cutoff: float, repo: str, dry_run: bool, min_free: int) -> int:
    if not (root / 'bases').exists():
        return 0
    freed = 0
    with base_lock(root) as directory:
        free = shutil.disk_usage(root).free
        for path in reversed(base_files(directory)):
            if repo and path.parent.name != repo:
                continue
            if path.stat().st_mtime >= cutoff and free + freed >= min_free:
                continue
            freed += path.stat().st_size
            if not dry_run:
                path.unlink()
    return (freed + 1023) // 1024
