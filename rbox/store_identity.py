# Private per-database random identity, published once with durable atomic files.
# Exports store_instance; uses only stdlib and is inlined into standalone task endpoints.
import os
import tempfile
import uuid
from pathlib import Path


def store_instance(database: Path, *, create: bool = True) -> str:
    path = database.with_name(database.name + ".instance")
    if path.is_symlink():
        raise ValueError("Task store instance must not be a symlink")
    if not path.exists():
        if not create:
            return ""
        descriptor, temporary = tempfile.mkstemp(dir=path.parent)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(uuid.uuid4().hex.encode())
                stream.flush()
                os.fsync(stream.fileno())
            try:
                os.link(temporary, path)
            except FileExistsError:
                pass
        finally:
            Path(temporary).unlink(missing_ok=True)
    if create:
        descriptor = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(descriptor, "r") as stream:
        value = stream.read()
    if len(value) != 32 or any(character not in "0123456789abcdef" for character in value):
        raise ValueError("Invalid task store instance")
    return value
