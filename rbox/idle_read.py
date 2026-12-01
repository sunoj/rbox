# Bounded chunk and sync reception with deadlines renewed by small input reads.
# Exports read_chunk and pump_stream; stdlib only, inlined into receiver requests.
import os
import select
import time
from collections.abc import Callable

CHUNK_IDLE_TIMEOUT = 60.0
READ_LIMIT = 64 * 1024


def read_chunk(descriptor: int, length: int) -> bytes:
    data = bytearray()
    while len(data) <= length:
        ready, _, _ = select.select([descriptor], [], [], CHUNK_IDLE_TIMEOUT)
        if not ready:
            raise ValueError("Task chunk idle timeout; retry the original task")
        part = os.read(descriptor, min(READ_LIMIT, length + 1 - len(data)))
        if not part:
            break
        data.extend(part)
    if len(data) != length:
        raise ValueError("Incomplete task chunk or size mismatch")
    return bytes(data)


def pump_stream(source: int, sink: int, idle: float, overall: float,
                progress: Callable[[int], None]) -> None:
    """Bound memory and both read/write waits by actual input-byte progress."""
    started = last = time.monotonic()
    pending = b""
    eof = False
    os.set_blocking(sink, False)
    while pending or not eof:
        now = time.monotonic()
        remaining = min(last + idle, started + overall) - now
        if remaining <= 0:
            if now >= started + overall:
                raise TimeoutError("sync overall timeout")
            raise TimeoutError("sync stream idle")
        readable, writable, _ = select.select(
            [source] if not pending and not eof else [], [sink] if pending else [], [], remaining)
        if readable:
            pending = os.read(source, READ_LIMIT)
            eof = not pending
            if pending:
                last = time.monotonic()
                progress(len(pending))
        if writable:
            try:
                pending = pending[os.write(sink, pending):]
            except BlockingIOError:
                pass
