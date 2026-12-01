# Bounded output download and validation before existing confined fetch publication.
# Uses only the journal-bound identity and local declaration names, never remote-selected paths.
import gzip
import sys
import tarfile
import tempfile
import time
import zlib
from pathlib import Path, PurePosixPath

from rbox import fetching, runner, transfer
from rbox.jobs import remote_path
from rbox.remote import Remote
from rbox.task_observation import remote_for
from rbox.task_outputs import Entry, StagedEntry, MAX_ARCHIVE, MAX_BYTES, MAX_MANIFEST, MAX_MEMBERS
from rbox.task_outputs import manifest
from rbox.tasks.files import digest
from rbox.tasks.model import Record
from rbox.tasks.snapshot import journal

# A local downstream consumer stops a hostile producer before it fills local storage.
LIMITER = '''import os, sys
remaining = int(sys.argv[1])
while True:
    chunk = os.read(0, min(65536, remaining + 1))
    if len(chunk) > remaining:
        raise SystemExit("Output download exceeds limit")
    if not chunk:
        break
    sys.stdout.buffer.write(chunk)
    remaining -= len(chunk)
'''


def download(remote: Remote, record: Record, name: str, destination: Path, limit: int) -> None:
    source = f'~/.rbox/inbox/objects/{record.spec.id}/outputs/{name}'
    command = 'cat -- ' + remote_path(source)
    argv = remote.command_argv(command, time.monotonic() + transfer.FETCH_TIMEOUT)
    # Remote diagnostics are untrusted too; do not spool unlimited stderr to disk.
    producer = ['sh', '-c', 'exec "$@" 2>/dev/null', 'rbox-output', *argv]
    runner.pipeline([producer, [sys.executable, '-c', LIMITER, str(limit)]],
                    output=destination, timeout=transfer.FETCH_TIMEOUT).check()


def read_manifest(remote: Remote, record: Record, stage: Path) -> list[Entry]:
    path = stage / 'manifest.json'
    download(remote, record, 'manifest.json', path, MAX_MANIFEST)
    return manifest(path.read_bytes(), record)


def validate_archive(path: Path, entry: StagedEntry, budget: list[int]) -> None:
    if path.stat().st_size != entry['archive_size'] or digest(path) != entry['sha256']:
        raise ValueError('Output archive size or hash mismatch')
    # Bound decompression, including tar headers, padding and PAX metadata, before tar parsing.
    with tempfile.TemporaryFile() as raw, gzip.open(path, 'rb') as compressed:
        expanded = 0
        while chunk := compressed.read(65536):
            expanded += len(chunk)
            if expanded + budget[2] > MAX_ARCHIVE:
                raise ValueError('Expanded output archive exceeds limit')
            raw.write(chunk)
        budget[2] += expanded
        raw.seek(0)
        with tarfile.open(fileobj=raw, mode='r:') as archive:
            validate_members(archive, entry, budget)


def validate_members(archive: tarfile.TarFile, entry: StagedEntry, budget: list[int]) -> None:
    seen: dict[str, bool] = {}
    total = 0
    for member in archive:
        path = PurePosixPath(member.name)
        name = str(path)
        if (not path.parts or path.is_absolute() or '..' in path.parts
                or path.parts[0] != entry['name'] or name in seen
                or len(member.name.encode()) > 4096 or '\0' in member.name
                or not (member.isfile() or member.isdir()) or member.size < 0
                or (member.isdir() and member.size != 0) or member.sparse is not None):
            raise ValueError('Unsafe output archive member')
        if not seen and (name != entry['name'] or
                         member.isdir() != (entry['type'] == 'directory')):
            raise ValueError('Output archive root/type mismatch')
        if any(str(parent) not in seen or not seen[str(parent)] for parent in path.parents
               if str(parent) != '.'):
            raise ValueError('Output archive parent missing or not a directory')
        seen[name] = member.isdir()
        total += member.size
        budget[0] += 1
        budget[1] += member.size
        if budget[0] > MAX_MEMBERS or budget[1] > MAX_BYTES:
            raise ValueError('Output archive exceeds limit')
    if not seen or total != entry['size']:
        raise ValueError('Output contents size mismatch')


def unreachable(key: str) -> bool:
    """Observe once; an unreachable box (a provider lockout too) prints its reason, not a misleading one."""
    from rbox.tasks.client import observe
    receipt, code = observe(key, False, runner.POLL_TIMEOUT)
    failure = receipt.get('observation_error')
    if code != 75 or journal().get(key).state in ('SUCCEEDED', 'FAILED'):
        return False
    print('rbox: ' + (str(failure['message']) if isinstance(failure, dict) else
                      'task observation unreachable; retry with the same task ID'), file=sys.stderr)
    return True


def fetch(key: str, local: str = '.', *, force: bool = False) -> int:
    record = journal().get(key)
    if not record.spec.outputs:
        raise ValueError('Task has no declared outputs')
    if record.state not in ('SUCCEEDED', 'FAILED') and record.binding:
        if unreachable(key):
            return 75
        record = journal().get(key)
    if record.state not in ('SUCCEEDED', 'FAILED') or not record.token or not record.binding:
        raise ValueError('Task outputs require an observed original completion')
    if record.attempt_change:
        print(record.attempt_change, file=sys.stderr)
    remote = remote_for(record)
    destination = Path(local).absolute()
    destination.mkdir(parents=True, exist_ok=True)
    destination = destination.resolve()
    with tempfile.TemporaryDirectory(prefix='.rbox-outputs-', dir=destination) as temporary:
        stage = Path(temporary)
        try:
            entries = read_manifest(remote, record, stage)
        except (OSError, RuntimeError, ValueError) as error:
            raise ValueError('Unavailable declared outputs: ' + ', '.join(record.spec.outputs)) from error
        missing = [entry['declaration'] for entry in entries if entry['type'] == 'missing']
        budget = [0, 0, 0]
        for index, entry in enumerate(entries):
            if entry['type'] == 'missing':
                continue
            path = stage / f'{index}.tar.gz'
            try:
                download(remote, record, path.name, path, entry['archive_size'])
                validate_archive(path, entry, budget)
                extracted = stage / str(index)
                extracted.mkdir()
                transfer.extract(path, extracted / entry['name'], basename=entry['name'])
                target = fetching.child(destination, entry['name'], force=force)
                if entry['type'] == 'directory' and target.exists():
                    raise ValueError('fetch cannot replace a file with a directory')
            except (OSError, RuntimeError, ValueError, tarfile.TarError, EOFError, zlib.error) as error:
                raise ValueError(f"Unavailable or invalid output {entry['declaration']}: {error}") from error
        for index, entry in enumerate(entries):
            if entry['type'] != 'missing':
                fetching.publish(stage / str(index) / entry['name'],
                                 destination / entry['name'], force=force)
        if missing:
            raise ValueError('Missing declared outputs: ' + ', '.join(missing))
    return 0
