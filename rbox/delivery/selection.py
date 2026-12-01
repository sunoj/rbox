# Choose local accepted plain archives, negotiate a retained base and deliver a deterministic delta.
# Falls back only for unavailable bases; original task identity, fence and acceptance remain unchanged.
import sys
import tarfile
from contextlib import ExitStack
from pathlib import Path

from rbox.journal_rows import scan
from rbox.delivery.delta import make_delta
from rbox.delivery import upload
from rbox.delivery.diagnostics import step
from rbox.remote import Remote
from rbox.tasks.files import digest, flush_directory, payload_file
from rbox.tasks.model import Record, object_json


def candidates(record: Record, locks: ExitStack | None = None) -> dict[str, Path]:
    from rbox.local_task_retention import artifact_lock
    from rbox.tasks.snapshot import journal, task_directory
    database = journal()
    with database.transaction() as connection:
        rows = connection.execute('SELECT * FROM tasks WHERE seq < '
                                  '(SELECT seq FROM tasks WHERE id=?) AND receipt_received=1 '
                                  'ORDER BY seq DESC', (record.spec.id,)).fetchall()
    result: dict[str, Path] = {}
    for previous in scan(rows, database.decode):
        package = task_directory(previous.spec.id) / 'payload.tar'
        if (previous.spec.repo == record.spec.repo and previous.spec.box == record.spec.box
                and previous.spec.user == record.spec.user and previous.binding == record.binding
                and previous.state != 'DISCARDED'):
            with ExitStack() as candidate:
                if not candidate.enter_context(artifact_lock(package.parent)):
                    continue
                if package.is_file() and not package.is_symlink() and digest(package) == previous.digest:
                    result.setdefault(previous.digest, package)
                    if locks is not None:
                        locks.enter_context(candidate.pop_all())
                    if len(result) == 4:
                        break
    return result


def frozen_members(package: Path) -> dict[str, int]:
    with tarfile.open(package, 'r:') as archive:
        return {member.name: member.size for member in archive if member.isfile()}


def report_composition(base: Path, package: Path) -> None:
    try:
        previous = frozen_members(base)
        current = frozen_members(package)
        absent = {name: size for name, size in current.items() if name not in previous}
        members = ', '.join(f'{name!r}={size}' for name, size in absent.items()) or 'none'
        print(f'resume: base payload {base.stat().st_size} bytes; '
              f'absent frozen members: {len(absent)}, {sum(absent.values())} bytes; {members}',
              file=sys.stderr, flush=True)
    except (OSError, tarfile.TarError):
        print('resume: frozen member summary unavailable', file=sys.stderr, flush=True)


def deliver_payload(remote: Remote, record: Record, package: Path,
                    overlay: list[str]) -> dict[str, object] | None:
    with ExitStack() as locks:
        available = (candidates(record, locks) if package.name == 'payload.tar'
                     and remote.box.trust != 'low' else {})
        return deliver_selected(remote, record, package, overlay, available)


def deliver_selected(remote: Remote, record: Record, package: Path, overlay: list[str],
                     available: dict[str, Path]) -> dict[str, object] | None:
    from rbox.tasks.client import endpoint
    held = []
    if available:
        step('delta bases', remote=remote)
        response = remote.execute(endpoint('delta-bases', record, *available)).check()
        held = object_json(response.stdout).get('bases')
        if not isinstance(held, list) or any(value not in available for value in held):
            raise ValueError('Invalid remote delta base response')
    if held:
        base = next(value for value in available if value in held)
        delta = package.parent / f'delta-{base}'
        make_delta(available[base], package, delta)
        flush_directory(package.parent)
        wire = digest(delta)
        total = delta.stat().st_size
        if wire == record.digest or total >= package.stat().st_size:
            print('resume: full upload (delta shares payload digest or is not smaller)',
                  file=sys.stderr, flush=True)
            return upload.upload(remote, record, package)
        print(f'resume: delta vs base {base[:12]}: {total} bytes to send '
              f'(payload {package.stat().st_size})', file=sys.stderr, flush=True)
        report_composition(available[base], package)
        accepted = upload.upload(remote, record, delta, wire=wire)
        if accepted is not None:
            return accepted
        from rbox.delivery.resume import send_accept
        step('delta accept')
        raw = send_accept(remote, record, endpoint('delta-accept', record, str(total), wire, base,
                          str(package.stat().st_size), record.generation, *overlay))
        if raw.get('error') != 'DELTA_BASE_UNAVAILABLE':
            return raw
    print('resume: full upload (no base on box)', file=sys.stderr, flush=True)
    return upload.upload(remote, record, package)
