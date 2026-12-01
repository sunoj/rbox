# Exclusive log-writer custody shared by attempts and completion publication.
# The stdout/stderr file description keeps recovery fenced until every writer closes it.
import fcntl
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO

from rbox.tasks.files import private_directory


@contextmanager
def log_writer(directory: Path) -> Iterator[BinaryIO | None]:
    private_directory(directory)
    with (directory / "log").open("ab") as lease:
        try:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield None
            return
        # Close rather than unlock: inherited stdout/stderr retain custody of the log.
        yield lease
