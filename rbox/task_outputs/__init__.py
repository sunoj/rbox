# Frozen literal output declarations and bounded manifest validation.
# Shared by staging and download; the box never supplies destination paths.
import json
import re
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Literal, TypedDict, cast

if TYPE_CHECKING:
    from rbox.tasks.model import Record

MAX_OUTPUTS = 64
MAX_MEMBERS = 10000
MAX_BYTES = 512 * 1024 ** 2
MAX_MANIFEST = 128 * 1024
MAX_ARCHIVE = MAX_BYTES + 16 * 1024 ** 2


class MissingEntry(TypedDict):
    declaration: str
    name: str
    type: Literal["missing"]


class StagedEntry(TypedDict):
    declaration: str
    name: str
    type: Literal["file", "directory"]
    size: int
    archive_size: int
    sha256: str


Entry = MissingEntry | StagedEntry


def declarations(paths: tuple[str, ...]) -> tuple[str, ...]:
    if len(paths) > MAX_OUTPUTS or sum(len(json.dumps(p).encode()) for p in paths) > MAX_MANIFEST // 4:
        raise ValueError('Too many output declarations')
    names: set[str] = set()
    for value in paths:
        path = PurePosixPath(value)
        if (not value or len(value.encode()) > 4096 or any(c in value for c in '\0\n\r*?[]')
                or '..' in path.parts or any(p.startswith('.rbox') for p in path.parts)
                or value.startswith('~')
                or path.name in ('', '.', '..') or path.name in names):
            raise ValueError(f'Invalid or duplicate output declaration: {value!r}')
        names.add(path.name)
    return paths


def identity(record: "Record") -> dict[str, object]:
    return {'version': 1, 'id': record.spec.id, 'spec_digest': record.spec_digest,
            'token': record.token, 'launch': record.launch, 'instance': record.instance,
            'payload_hash': record.digest}


def manifest(data: bytes, record: "Record") -> list[Entry]:
    if len(data) > MAX_MANIFEST:
        raise ValueError('Output manifest exceeds limit')
    raw = json.loads(data)
    expected = identity(record)
    if not isinstance(raw, dict) or any(raw.get(k) != v for k, v in expected.items()):
        raise ValueError('Output manifest execution identity mismatch')
    values = raw.get('outputs')
    if not isinstance(values, list) or len(values) != len(record.spec.outputs):
        raise ValueError('Output manifest declaration count mismatch')
    total = wire = 0
    for value, declaration in zip(values, declarations(record.spec.outputs)):
        if (not isinstance(value, dict) or value.get('declaration') != declaration
                or value.get('name') != PurePosixPath(declaration).name):
            raise ValueError('Output manifest declaration mismatch')
        if value.get('type') == 'missing':
            continue
        if value.get('type') not in ('file', 'directory'):
            raise ValueError('Invalid output type')
        for field in ('size', 'archive_size'):
            if type(value.get(field)) is not int or value[field] < 0:
                raise ValueError('Invalid output size')
        total += value['size']
        wire += value['archive_size']
        if total > MAX_BYTES or wire > MAX_ARCHIVE:
            raise ValueError('Output size exceeds limit')
        if not isinstance(value.get('sha256'), str) or not re.fullmatch('[a-f0-9]{64}', value['sha256']):
            raise ValueError('Invalid output hash')
    return cast(list[Entry], values)
