# Resolve fetch destinations and publish validated payloads without writing through target links.
# Exports destination, child and publish; depends only on stdlib filesystem operations.
import errno
import os
import stat
import tempfile
from pathlib import Path


def check(path: Path, *, force: bool) -> None:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return
    if not force:
        raise ValueError("fetch destination already exists")
    if stat.S_ISLNK(mode):
        raise ValueError("fetch destination must not be a symlink")
    if not stat.S_ISREG(mode):
        raise ValueError("fetch --force can replace only a regular file")


def child(directory: Path, name: str, *, force: bool) -> Path:
    if name in ("", ".", "..") or "/" in name:
        raise ValueError("fetch into a directory requires a remote basename")
    if directory.is_symlink():
        raise ValueError("fetch destination must not be a symlink")
    if not directory.is_dir():
        raise ValueError("fetch destination directory no longer exists")
    path = directory / name
    check(path, force=force)
    return path


def destination(source: str, local: str, *, force: bool) -> tuple[Path, bool]:
    path = Path(local).absolute()
    if path.is_dir():
        path = path.resolve()
        name = source.rstrip("/").rsplit("/", 1)[-1]
        # A remote home basename is known only after its archive arrives.
        if name != "~" and source:
            child(path, name, force=force)
        return path, True
    elif local.endswith("/"):
        raise ValueError("fetch destination ending in / must be an existing directory")
    if path.is_symlink():
        raise ValueError("fetch destination must not be a symlink")
    check(path, force=force)
    path.parent.mkdir(parents=True, exist_ok=True)
    return path, False


def publish(staged: Path, path: Path, *, force: bool) -> None:
    check(path, force=force)
    if staged.is_dir():
        if path.exists():
            raise ValueError("fetch cannot replace a file with a directory")
        publish_directory(staged, path)
        return
    descriptor, temporary = tempfile.mkstemp(prefix=".rbox-fetch-", dir=path.parent)
    os.close(descriptor)
    try:
        staged.rename(temporary)
        check(path, force=force)
        if force:
            os.replace(temporary, path)
        else:
            publish_file(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def publish_file(staged: str, path: Path) -> None:
    try:
        os.link(staged, path)
        return
    except FileExistsError as error:
        raise ValueError("fetch destination already exists") from error
    except OSError as error:
        if error.errno not in (errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EMLINK, errno.EXDEV):
            raise
    try:
        descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    except FileExistsError as error:
        raise ValueError("fetch destination already exists") from error
    os.close(descriptor)
    try:
        os.replace(staged, path)
    except OSError:
        path.unlink()
        raise


def publish_directory(staged: Path, path: Path) -> None:
    try:
        os.mkdir(path)
    except FileExistsError as error:
        raise ValueError("fetch destination already exists") from error
    try:
        staged.rename(path)
    except OSError:
        path.rmdir()
        raise
