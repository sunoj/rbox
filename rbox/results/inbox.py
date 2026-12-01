# Authenticate task-scoped completion pushes and durably acknowledge original results.
# Shares the pull collector's file lock and prevents stale observations from replacing completion.
import fcntl
import hmac
import os
from pathlib import Path

from rbox.task_inspection import observation_lock
from rbox.results.protocol import Callback, COMPLETED, Envelope
from rbox.tasks import client
from rbox.tasks.files import digest, durable_write, private_directory
from rbox.tasks.model import Record, task_id
from rbox.tasks.store import Store


class Unauthorized(ValueError):
    pass


class Inbox:
    def __init__(self, root: Path) -> None:
        self.root = private_directory(root)
        self.database = Store(root / "tasks.sqlite")

    def authenticate(self, key: str, authorization: str) -> Record:
        try:
            record = self.database.get(task_id(key))
            callback = Callback.read(self.root / "objects" / key / "callback.json")
        except (ValueError, OSError):
            raise Unauthorized("Unknown result capability") from None
        if not hmac.compare_digest(authorization, "Bearer " + callback.secret) or not record.binding:
            raise Unauthorized("Invalid result capability")
        return record

    def accept(self, record: Record, encoded: bytes) -> dict[str, object]:
        envelope = Envelope.decode(encoded)
        raw = client.validate(record, envelope.receipt)
        if raw["state"] not in COMPLETED or any(raw.get(field) != record.receipt()[field]
                                               for field in ("box", "repo")):
            raise ValueError("Invalid original completion")
        directory = private_directory(self.root / "objects" / record.spec.id)
        with (directory / "collect.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            offset = append(directory / "collected.log", envelope)
            complete = envelope.complete and offset == envelope.size
            if complete:
                if digest(directory / "collected.log") != envelope.digest:
                    raise ValueError("Complete result log digest mismatch")
                with observation_lock(directory):
                    self.database.observed(record.spec.id, str(raw["state"]), raw["command_exit"],
                                           str(raw["detail"]), markers=raw, basis=record.state)
                durable_write(directory / "result-receipt.json", encoded)
        return {"id": record.spec.id, "payload_hash": record.digest, "offset": offset,
                "complete": complete}


def append(path: Path, envelope: Envelope) -> int:
    if path.is_symlink():
        raise ValueError("Result log must not be a symlink")
    with path.open("a+b") as output:
        current = output.tell()
        if current > envelope.size:
            raise ValueError("Result log size conflicts with collected bytes")
        if envelope.offset > current:
            return current
        overlap = min(current - envelope.offset, len(envelope.data))
        output.seek(envelope.offset)
        if output.read(overlap) != envelope.data[:overlap]:
            raise ValueError("Result log conflicts with collected bytes")
        output.seek(0, os.SEEK_END)
        output.write(envelope.data[overlap:])
        output.flush()
        os.fsync(output.fileno())
        from rbox.tasks.files import flush_directory
        flush_directory(path.parent)
        return output.tell()
