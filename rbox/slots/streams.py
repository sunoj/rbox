# Forward lock-wait notices while subprocess output remains buffered for callers.
# Context-managed monitors read temporary stderr files; uses only stdlib threads and I/O.
import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from threading import Event, Thread
from typing import BinaryIO


def monitor(stream: BinaryIO, stop: Event) -> None:
    offset = 0
    pending = b''
    while True:
        data = os.pread(stream.fileno(), 65536, offset)
        offset += len(data)
        pending += data
        while b'\n' in pending:
            line, pending = pending.split(b'\n', 1)
            if line.startswith(b'rbox: waiting for lock '):
                print(line.decode(errors='replace'), file=sys.stderr, flush=True)
        if stop.wait(0.05):
            if not os.pread(stream.fileno(), 1, offset):
                return


def buffered(data: bytes) -> bytes:
    return b''.join(line for line in data.splitlines(keepends=True)
                    if not line.startswith(b'rbox: waiting for lock '))


@contextmanager
def notices(stream: BinaryIO) -> Iterator[None]:
    stop = Event()
    thread = Thread(target=monitor, args=(stream, stop), daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join()
