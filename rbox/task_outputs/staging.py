# Snapshot declared outputs into private archives before releasing task locks.
# Uses descriptor-relative reads, rejecting links and changed files; failures become missing entries.
import json
import os
import stat
import tarfile
import tempfile
from pathlib import Path, PurePosixPath

from rbox.task_outputs import MAX_ARCHIVE, MAX_BYTES, MAX_MEMBERS, declarations, identity
from rbox.tasks.files import digest, durable_write, flush_directory
from rbox.tasks.model import Record


def source_parent(checkout: Path, declaration: str) -> tuple[int, str]:
    path = PurePosixPath(declaration)
    descriptor = os.open('/' if path.is_absolute() else checkout,
                         os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        parts = path.parts[1:] if path.is_absolute() else path.parts
        for part in parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        return descriptor, parts[-1]
    except BaseException:
        os.close(descriptor)
        raise


def add(archive: tarfile.TarFile, parent: int, name: str, local: str, budget: list[int]) -> str:
    if name.startswith('.rbox'):
        raise ValueError('Output contains an rbox control path')
    descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    try:
        before = os.fstat(descriptor)
        directory = stat.S_ISDIR(before.st_mode)
        if not directory and (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1):
            raise ValueError('Outputs support regular files and directories only')
        budget[0] += 1
        budget[1] += 0 if directory else before.st_size
        if (budget[0] > MAX_MEMBERS or budget[1] > MAX_BYTES
                or len(local.encode()) > 4096 or local.count('/') > 64):
            raise ValueError('Output snapshot exceeds limit')
        member = tarfile.TarInfo(local)
        member.mtime = before.st_mtime
        member.mode = before.st_mode & 0o777
        member.type = tarfile.DIRTYPE if directory else tarfile.REGTYPE
        member.size = 0 if directory else before.st_size
        if directory:
            archive.addfile(member)
            with os.scandir(descriptor) as children:
                for child in children:
                    add(archive, descriptor, child.name, local + '/' + child.name, budget)
        else:
            with os.fdopen(os.dup(descriptor), 'rb') as stream:
                archive.addfile(member, stream)
        after = os.fstat(descriptor)
        if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            raise ValueError('Output changed during snapshot')
        return 'directory' if directory else 'file'
    finally:
        os.close(descriptor)


def snapshot(record: Record) -> None:
    paths = declarations(record.spec.outputs)
    if not paths:
        return
    root = Path.home() / '.rbox'
    directory = root / 'inbox/objects' / record.spec.id
    checkout = root / 'task-work' / record.spec.id
    budget = [0, 0]
    wire = 0
    entries: list[dict[str, object]] = []
    with tempfile.TemporaryDirectory(prefix='.rbox-outputs-', dir=checkout) as temporary:
        stage = Path(temporary)
        for index, declaration in enumerate(paths):
            entry: dict[str, object] = {'declaration': declaration,
                                        'name': PurePosixPath(declaration).name, 'type': 'missing'}
            archive = stage / f'{index}.tar.gz'
            previous = (*budget, wire)
            try:
                parent, name = source_parent(checkout, declaration)
                start = budget[1]
                try:
                    with tarfile.open(archive, 'w:gz', format=tarfile.PAX_FORMAT) as stream:
                        kind = add(stream, parent, name, str(entry['name']), budget)
                finally:
                    os.close(parent)
                wire += archive.stat().st_size
                if wire > MAX_ARCHIVE:
                    raise ValueError('Output archives exceed limit')
                with archive.open('rb') as saved:
                    os.fsync(saved.fileno())
                entry.update(type=kind, size=budget[1] - start, archive_size=archive.stat().st_size,
                             sha256=digest(archive))
            except (OSError, ValueError, tarfile.TarError):
                budget[:], wire = list(previous[:2]), previous[2]
                archive.unlink(missing_ok=True)
            entries.append(entry)
        durable_write(stage / 'manifest.json', json.dumps({**identity(record), 'outputs': entries}).encode())
        output = checkout / '.rbox-outputs'
        stage.rename(output)
        flush_directory(checkout)
        (directory / 'outputs').symlink_to(output, target_is_directory=True)
        flush_directory(directory)
