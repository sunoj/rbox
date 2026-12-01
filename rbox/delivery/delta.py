# Deterministic content-defined copy/literal deltas for plain task archives.
# Uses C-speed marker searches and SHA-256; reconstruction is bounded by the frozen size.
import hashlib
import os
import struct
from collections.abc import Iterator
from pathlib import Path

DELTA_MAGIC = b'RBOXDELTA1\n'
DELTA_WORD = struct.Struct('!QQ')
DELTA_MIN = 2048
DELTA_MAX = 128 * 1024


def delta_chunks(data: bytes) -> Iterator[tuple[int, bytes]]:
    start = 0
    while start < len(data):
        limit = min(start + DELTA_MAX, len(data))
        boundary = data.find(b'\x00', start + DELTA_MIN, limit)
        end = boundary + 1 if boundary >= 0 else limit
        yield start, data[start:end]
        start = end


def make_delta(base: Path, payload: Path, destination: Path) -> None:
    index: dict[bytes, tuple[int, int]] = {}
    for offset, chunk in delta_chunks(base.read_bytes()):
        index.setdefault(hashlib.sha256(chunk).digest(), (offset, len(chunk)))
    temporary = destination.with_suffix('.tmp')
    try:
        with temporary.open('wb') as output:
            output.write(DELTA_MAGIC)
            for _, chunk in delta_chunks(payload.read_bytes()):
                match = index.get(hashlib.sha256(chunk).digest())
                if match is None:
                    output.write(b'L' + DELTA_WORD.pack(0, len(chunk)) + chunk)
                else:
                    output.write(b'C' + DELTA_WORD.pack(*match))
            output.flush()
            os.fsync(output.fileno())
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)


def apply_delta(base: Path, delta: Path, destination: Path, size: int, expected: str) -> None:
    total = 0
    checksum = hashlib.sha256()
    with base.open('rb') as source, delta.open('rb') as patch, destination.open('wb') as output:
        if patch.read(len(DELTA_MAGIC)) != DELTA_MAGIC:
            raise ValueError('Invalid task delta format')
        while operation := patch.read(1):
            raw = patch.read(DELTA_WORD.size)
            if len(raw) != DELTA_WORD.size:
                raise ValueError('Truncated task delta')
            offset, length = DELTA_WORD.unpack(raw)
            if not 0 < length <= DELTA_MAX or total + length > size:
                raise ValueError('Task delta exceeds frozen size')
            if operation == b'C':
                source.seek(offset)
                data = source.read(length)
            elif operation == b'L' and offset == 0:
                data = patch.read(length)
            else:
                raise ValueError('Invalid task delta operation')
            if len(data) != length:
                raise ValueError('Truncated task delta data')
            output.write(data)
            checksum.update(data)
            total += length
        if total != size or checksum.hexdigest() != expected:
            raise ValueError('Task delta payload digest or size mismatch')
        output.flush()
        os.fsync(output.fileno())
