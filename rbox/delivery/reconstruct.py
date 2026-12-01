# Standalone delta receiver operations, sharing existing acceptance and identity checks.
# Inlined with delta/bases; staged deltas use their own digest and normal chunk acknowledgements.
import fcntl
import os
import shutil
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType, SimpleNamespace

if __name__ != '__main__':
    from rbox.delivery.bases import base_digest, base_lock, find_base, verify_base
    from rbox.delivery.delta import apply_delta


def receiver_api() -> ModuleType | SimpleNamespace:
    if __name__ == '__main__':
        return SimpleNamespace(**globals())
    from rbox.tasks import receive
    return receive


@contextmanager
def delta_partial(root: Path, key: str, expected: str, wire: str,
                  size: int, boundary: list[bool] | None = None) -> Iterator[Path | dict[str, object]]:
    if wire == expected:
        raise ValueError('Task delta digest equals payload digest')
    api = receiver_api()
    base_digest(wire)
    if not 0 < size <= api.MAX_PAYLOAD:
        raise ValueError('Task delta exceeds storage limit')
    api.validate_root(root, key)
    root.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(root.parent, os.O_RDONLY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_SH)
        # A distinct namespace: a wire digest can never alias any full-payload staging lock.
        staging = root.parent / f'sync.task-delta-{key}-{wire}'
        if any(path.is_symlink() for path in (staging, staging / 'lock', staging / 'delta')):
            raise ValueError('Task delta staging must not be a symlink')
        staging.mkdir(exist_ok=True, mode=0o700)
        with (staging / 'lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            api.refusal(root, key)
            existing = api.inspect(root, key, expected, 0, boundary=boundary)
            if existing['state'] != 'MISSING':
                yield existing
                return
            package = staging / 'delta'
            package.touch(exist_ok=True, mode=0o600)
            if package.stat().st_size > size:
                raise ValueError('Task delta partial exceeds storage limit')
            os.utime(staging, None)
            api.flush_directory(staging)
            api.flush_directory(root.parent)
            yield package
    except FileNotFoundError:
        raise ValueError('Task delta staging disappeared; retry the original task') from None
    finally:
        os.close(descriptor)


def delta_append(package: Path, size: int, offset: int, length: int) -> dict[str, object]:
    api = receiver_api()
    if offset != package.stat().st_size or not 0 < length <= api.CHUNK_SIZE or offset + length > size:
        raise ValueError('Task delta chunk offset or size mismatch')
    data = api.read_chunk(sys.stdin.fileno(), length)
    with package.open('ab') as output:
        output.write(data)
        output.flush()
        os.fsync(output.fileno())
    os.utime(package.parent, None)
    api.flush_directory(package.parent)
    return {'offset': offset + length}


def reconstruct_payload(root: Path, key: str, expected: str, patch: Path,
                        base: str, size: int, boundary: list[bool] | None = None) -> bool | dict[str, object]:
    api = receiver_api()
    if not 0 < size <= api.MAX_PAYLOAD:
        raise ValueError('Task payload exceeds storage limit')
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    if shutil.disk_usage(root).free < size * 4 + 8 * 1024 ** 2:
        raise ValueError('Insufficient task staging capacity')
    with api.partial(root, key, expected, size, boundary=boundary) as package:
        if isinstance(package, dict):
            return package
        with base_lock(root) as directory:
            source = find_base(directory, base)
            if source is None or not verify_base(source, base):
                return False
            temporary = package.with_name('reconstructed')
            if temporary.is_symlink():
                raise ValueError('Task reconstruction must not be a symlink')
            try:
                apply_delta(source, patch, temporary, size, expected)
                temporary.replace(package)
                api.flush_directory(package.parent)
            finally:
                temporary.unlink(missing_ok=True)
    return True


def delta_request(operation: str, root: Path, key: str, expected: str,
                  arguments: list[str]) -> dict[str, object]:
    api = receiver_api()
    with api.acceptance_guard() as boundary:
        api.validate_root(root, key)
        if operation == 'delta-bases':
            candidates = arguments[:4]
            with base_lock(root) as directory:
                return {'bases': [value for value in candidates if find_base(directory, value) is not None]}
        if operation not in ('delta-offset', 'delta-chunk', 'delta-accept'):
            raise ValueError('Unknown task operation')
        size, wire, *rest = arguments
        if wire == expected:
            raise ValueError('Task delta digest equals payload digest')
        existing = api.inspect(root, key, expected, 0, boundary=boundary)
        if existing['state'] != 'MISSING':
            return existing
        with delta_partial(root, key, expected, wire, int(size), boundary=boundary) as package:
            if isinstance(package, dict):
                return package
            if operation == 'delta-offset':
                return {'offset': package.stat().st_size}
            if operation == 'delta-chunk':
                return delta_append(package, int(size), *map(int, rest))
            api.receive(package, int(size), wire)
            base, payload_size, generation, *overlay = rest
            rebuilt = reconstruct_payload(root, key, expected, package, base, int(payload_size), boundary)
            if isinstance(rebuilt, dict):
                return rebuilt
            if not rebuilt:
                return {'error': 'DELTA_BASE_UNAVAILABLE'}
            boundary[0] = True
            result = api.accept(root, key, expected, int(payload_size), generation,
                                overlay[0] if overlay else '')
            shutil.rmtree(package.parent)
            api.flush_directory(root.parent)
            return result
