# Publish pending task results under the Store's exclusive log-writer custody.
# Shared by the journal and cancellation receiver; SQLite commits only after log durability.
import os
import sqlite3
from contextlib import nullcontext
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING
from rbox.observation_state import record_measurements
from rbox.tasks.files import pending_startup, log_startup, flush_directory
from rbox.tasks.model import object_json, integer

if TYPE_CHECKING:
    from rbox.tasks.store import Store
    from rbox.tasks.model import Record


def verdict(record: "Record", directory: Path) -> tuple[str, int | None, str, dict[str, object]] | None:
    pending, _ = pending_startup(directory, record.token)
    detail = pending or record.detail
    completion = directory / "completion.json"
    result = object_json(completion.read_bytes()) if completion.exists() else {}
    if result.get("token") == record.token:
        code = integer(result, "code")
        launched = result["launched"]
        if code > 255 or type(launched) is not bool:
            raise ValueError("Invalid pending completion")
        before = ("STARTING", "RUNNING", "UNKNOWN") if launched else ("PREPARING",)
        if record.state not in before:
            return None
        if (record.cancel_requested_at is not None
                and record.cancel_requested_at < completion.stat().st_mtime and (
                not launched or (code == 143 and result.get("cancelled") is True))):
            return "CANCELLED", code, "cancelled", result
        state = ("SUCCEEDED" if code == 0 else "FAILED") if launched else "NOT_STARTED"
        return state, code, detail, result
    if record.cancel_requested_at is not None:
        return "CANCELLED", None, "cancelled before start" if record.state in (
            "QUEUED", "PREPARING") else "cancelled; original attempt stopped", {}
    if record.state == "PREPARING" and detail:
        return "NOT_STARTED", None, detail, {}
    return None


def publish(database: "Store", directory: Path, key: str, token: str,
            connection: sqlite3.Connection | None = None, *,
            sync: Callable[[Path], None] = flush_directory) -> bool:
    with nullcontext(connection) if connection is not None else database.transaction() as connection:
        row = connection.execute("SELECT * FROM tasks WHERE id=?", (key,)).fetchone()
        if row is None:
            return False
        record = database.decode(row)
        if record.token != token or record.state not in (
                "QUEUED", "PREPARING", "STARTING", "RUNNING", "UNKNOWN"):
            return False
        outcome = verdict(record, directory)
        if outcome is None:
            return False
        state, code, detail, result = outcome
        with (directory / "log").open("ab") as log:
            if state == "CANCELLED":
                log.write((detail + "\n").encode())
            elif record.state == "PREPARING" and detail:
                if pending_startup(directory, token)[0]:
                    log_startup(directory, token)
                else:
                    log.write((detail + "\n").encode())
            log.flush()
            os.fsync(log.fileno())
        sync(directory)
        connection.execute("UPDATE tasks SET state=?, command_exit=?, detail=? WHERE id=?",
                           (state, code, detail, key))
        if state in ("SUCCEEDED", "FAILED", "CANCELLED"):
            record_measurements(connection, key, result)
        return True
