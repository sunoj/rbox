# SQLite task journal with atomic acceptance and guarded attempt transitions.
# Shared by local and remote processes; metadata transactions never hold the build lock.
import sqlite3
import sys
import json
import time
from contextlib import contextmanager
from pathlib import Path
from collections.abc import Iterator

from rbox.journal_rows import decode, scan
from rbox.observation_state import record_markers, rollback_observation, state_behind
from rbox.observation_state import MEASUREMENTS, record_measurements
from rbox.store_identity import store_instance
from rbox.tasks.custody import log_writer
from rbox.tasks.files import boot_id, flush_directory
from rbox.tasks.files import private_directory, record_startup
from rbox.tasks.model import COMPLETED, MAX_QUEUED, Record, Spec, TaskState, STATES
from rbox.tasks.model import ObservationError, task_id
SCHEMA = """CREATE TABLE IF NOT EXISTS tasks (
seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL, spec TEXT NOT NULL,
digest TEXT NOT NULL, state TEXT NOT NULL, token TEXT NOT NULL DEFAULT '',
pid INTEGER NOT NULL DEFAULT 0, boot TEXT NOT NULL DEFAULT '', start TEXT NOT NULL DEFAULT '',
command_exit INTEGER, detail TEXT NOT NULL DEFAULT '', binding TEXT NOT NULL DEFAULT '',
generation TEXT NOT NULL DEFAULT '', attempts INTEGER NOT NULL DEFAULT 0,
observation_error TEXT, observed_at REAL)"""
class Store:
    def __init__(self, path: Path) -> None:
        self.path = path
        private_directory(path.parent)
        if path.is_symlink():
            raise ValueError("Task database must not be a symlink")
        with self.transaction() as connection:
            self.instance = store_instance(path)
            connection.execute(SCHEMA)
            columns = {row["name"] for row in connection.execute("PRAGMA table_info(tasks)")}
            if "attempts" not in columns:
                connection.execute("ALTER TABLE tasks ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")
                connection.execute("UPDATE tasks SET attempts=1 WHERE token != ''")
            for name, kind in (("observation_error", "TEXT"), ("observed_at", "REAL")):
                if name not in columns:
                    connection.execute(f"ALTER TABLE tasks ADD COLUMN {name} {kind}")
            for name, kind in (("delivery_error", "TEXT"), ("submitted_at", "REAL"),
                               ("delivery_attempted", "INTEGER DEFAULT 0"), ("accept_sent", "INTEGER"),
                               ("receipt_received", "INTEGER DEFAULT 0"),
                               ("previous_boxes", "TEXT DEFAULT '[]'"), ("components", "TEXT"),
                               ("cancel_requested_at", "REAL"),
                               ("fenced", "INTEGER NOT NULL DEFAULT 0"), ("receipt_seq", "INTEGER"),
                               ("receipt_instance", "TEXT NOT NULL DEFAULT ''"),
                               ("receipt_launch", "TEXT NOT NULL DEFAULT ''"), ("attempt_change", "TEXT")):
                if name not in columns:
                    connection.execute(f"ALTER TABLE tasks ADD COLUMN {name} {kind}")
            for name in MEASUREMENTS:
                if name not in columns:
                    kind = "INTEGER" if name == "max_rss_kib" else "REAL"
                    connection.execute(f"ALTER TABLE tasks ADD COLUMN {name} {kind}")
            if "delivery_attempted" not in columns:
                # Older bindings cannot prove that an acceptance upload never started.
                connection.execute("UPDATE tasks SET delivery_attempted=1 WHERE binding != ''")
            if "receipt_received" not in columns:
                connection.execute("UPDATE tasks SET receipt_received=1 WHERE state != 'LOCAL_PENDING'")
        path.chmod(0o600)
        flush_directory(path.parent)

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA synchronous=EXTRA")
            if sys.platform == "darwin":
                connection.execute("PRAGMA fullfsync=ON")
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    decode = staticmethod(decode)

    def get(self, key: str) -> Record:
        with self.transaction() as connection:
            row = connection.execute("SELECT * FROM tasks WHERE id=?", (task_id(key),)).fetchone()
        if row is None:
            raise ValueError("Unknown local task")
        return self.decode(row)

    def accept(self, spec: Spec, digest: str, state: TaskState, generation: str = "") -> Record:
        with self.transaction() as connection:
            row = connection.execute("SELECT * FROM tasks WHERE id=?", (spec.id,)).fetchone()
            if row is not None:
                previous = self.decode(row)
                if previous.digest != digest or previous.spec != spec:
                    raise ValueError("Task id conflicts with an existing submission")
                return previous
            if state == "QUEUED":
                if generation != boot_id():
                    raise ValueError("Box generation changed; task was not accepted")
                count = connection.execute("SELECT count(*) FROM tasks WHERE state IN "
                                           "('QUEUED','PREPARING','STARTING','RUNNING')").fetchone()[0]
                if count >= MAX_QUEUED:
                    raise ValueError("Remote task queue is full")
            connection.execute("INSERT INTO tasks(id,spec,digest,state,generation,submitted_at,"
                               "receipt_received,accept_sent) VALUES(?,?,?,?,?,?,?,0)",
                               (spec.id, spec.encode(), digest, state, generation, time.time(),
                                int(state != "LOCAL_PENDING")))
        return self.get(spec.id)

    def update(self, key: str, **fields: str | int | None) -> Record:
        allowed = {"state", "token", "pid", "boot", "start", "command_exit", "detail",
                   "binding", "generation"}
        if not fields or fields.keys() - allowed:
            raise ValueError("Invalid task update")
        assignments = ",".join(f"{name}=?" for name in fields)
        with self.transaction() as connection:
            connection.execute(f"UPDATE tasks SET {assignments} WHERE id=?", (*fields.values(), task_id(key)))
        return self.get(key)

    def bind(self, key: str, identity: str, generation: str, spec: Spec | None = None) -> Record:
        with self.transaction() as connection:
            row = connection.execute("SELECT * FROM tasks WHERE id=?", (task_id(key),)).fetchone()
            if row is None:
                raise ValueError("Unknown local task")
            current = self.decode(row)
            if current.state == "DISCARDED" or (spec is not None and current.spec != spec):
                raise ValueError("Task was discarded or rebound; delivery refused")
            connection.execute("UPDATE tasks SET binding=?, generation=?, fenced=1 "
                               "WHERE id=? AND binding=''",
                               (identity, generation, task_id(key)))
            row = connection.execute("SELECT * FROM tasks WHERE id=?", (key,)).fetchone()
            if row is None:
                raise ValueError("Unknown local task")
            record = self.decode(row)
            if record.binding != identity or record.generation != generation:
                raise ValueError("Original task identity or generation changed; command was not rerun")
        return record

    def begin_delivery(self, record: Record) -> bool:
        with self.transaction() as connection:
            row = connection.execute("SELECT * FROM tasks WHERE id=?", (record.spec.id,)).fetchone()
            if row is None:
                raise ValueError("Unknown local task")
            current = self.decode(row)
            if current.spec == record.spec and current.receipt_received and current.state != "DISCARDED":
                return False
            if current.state != "LOCAL_PENDING" or current.spec != record.spec or \
                    current.binding != record.binding or current.generation != record.generation:
                raise ValueError("Task changed before upload; delivery refused")
            # A never-attempted row cannot have sent an accept; an attempted one stays unknown.
            connection.execute("UPDATE tasks SET accept_sent=CASE WHEN delivery_attempted=0 "
                               "THEN 0 ELSE accept_sent END, delivery_attempted=1 "
                               "WHERE id=?", (record.spec.id,))
            return True

    def transition(self, key: str, expected_token: str, before: tuple[str, ...], after: TaskState,
                   **fields: str | int | None) -> bool:
        allowed = {"pid", "boot", "start", "command_exit", "detail", "token"}
        if fields.keys() - allowed:
            raise ValueError("Invalid attempt update")
        values: dict[str, str | int | None] = {"state": after, **fields}
        assignments = ",".join(f"{name}=?" for name in values)
        if before == ("QUEUED",) and after == "PREPARING":
            assignments += ",attempts=attempts+1"
        cancel_guard = " AND cancel_requested_at IS NULL" if after in (
            "QUEUED", "STARTING", "RUNNING") or before == ("QUEUED",) else ""
        placeholders = ",".join("?" for _ in before)
        with self.transaction() as connection:
            result = connection.execute(
                f"UPDATE tasks SET {assignments} WHERE id=? AND token=? "
                f"AND state IN ({placeholders}){cancel_guard}",
                (*values.values(), task_id(key), expected_token, *before))
            return result.rowcount == 1

    def not_started(self, key: str, token: str, detail: str) -> None:
        directory = self.path.parent / "objects" / task_id(key)
        detail = record_startup(directory, token, detail)
        if not self.transition(key, token, ("PREPARING",), "PREPARING", detail=detail):
            return
        self.settle(key, token)

    def settle(self, key: str, token: str) -> bool:
        directory = self.path.parent / "objects" / task_id(key)
        try:
            with log_writer(directory) as lease:
                if lease is None:
                    return False
                return self._publish(directory, key, token)
        except OSError:
            # Keep the durable pending verdict for recovery when the log becomes accessible.
            return False

    def _publish(self, directory: Path, key: str, token: str,
                 connection: sqlite3.Connection | None = None) -> bool:
        from rbox.task_publication import publish
        return publish(self, directory, key, token, connection, sync=flush_directory)

    def active(self) -> list[Record]:
        with self.transaction() as connection:
            rows = connection.execute("SELECT * FROM tasks WHERE state IN "
                                      "('QUEUED','PREPARING','STARTING','RUNNING') ORDER BY seq").fetchall()
        return list(scan(rows, self.decode, once=self.path))

    def completed(self) -> list[Record]:
        with self.transaction() as connection:
            rows = connection.execute("SELECT * FROM tasks WHERE state IN "
                                      "('SUCCEEDED','FAILED','NOT_STARTED','CANCELLED') "
                                      "ORDER BY seq").fetchall()
        return list(scan(rows, self.decode, once=self.path))

    def observed(self, key: str, state: str, code: object, detail: str,
                 markers: dict[str, object] | None = None, *, basis: str | None = None) -> Record:
        if state not in STATES or (code is not None and (type(code) is not int or not 0 <= code <= 255)):
            raise ValueError("Invalid original observation")
        if state in ("SUCCEEDED", "FAILED") and code is None:
            raise ValueError("Missing terminal task exit code")
        with self.transaction() as connection:
            row = connection.execute("SELECT * FROM tasks WHERE id=?", (task_id(key),)).fetchone()
            if row is None:
                raise ValueError("Unknown local task")
            current = self.decode(row)
            if current.state == "DISCARDED":
                raise ValueError("Discarded task cannot receive remote observations")
            basis = current.state if basis is None else basis
            if not state_behind(basis, state) and state_behind(current.state, state):
                if markers is not None and current.seq is None:
                    record_markers(connection, key,
                                   {n: markers.get(n) for n in ("seq", "instance", "launch")})
                return self.decode(connection.execute("SELECT * FROM tasks WHERE id=?", (key,)).fetchone())
            if markers is not None:
                record_markers(connection, key, markers)
            raw = rollback_observation(current, {"state": state, "command_exit": code, "detail": detail},
                                       basis=basis)
            state, code, detail = str(raw["state"]), raw["command_exit"], str(raw["detail"])
            if current.state in COMPLETED:
                if state in COMPLETED and (current.state != state or current.command_exit != code):
                    raise ValueError("Conflicting original completion")
            else:
                connection.execute("UPDATE tasks SET state=?, command_exit=?, detail=? WHERE id=?",
                                   (state, code, detail, key))
            if state in ("SUCCEEDED", "FAILED", "CANCELLED") and markers is not None:
                record_measurements(connection, key, markers)
            connection.execute("UPDATE tasks SET observation_error=NULL, observed_at=? WHERE id=?",
                               (time.time(), key))
            if state not in ("LOCAL_PENDING", "DISCARDED"):
                connection.execute("UPDATE tasks SET receipt_received=1, delivery_error=NULL WHERE id=?",
                                   (key,))
        return self.get(key)

    def observation_failed(self, key: str, error: ObservationError, *, basis: str | None = None) -> Record:
        with self.transaction() as connection:
            row = connection.execute("SELECT * FROM tasks WHERE id=?", (task_id(key),)).fetchone()
            if row is None:
                raise ValueError("Unknown local task")
            current = self.decode(row)
            if current.state not in COMPLETED and (basis is None or current.state == basis):
                connection.execute("UPDATE tasks SET observation_error=? WHERE id=?",
                                   (json.dumps(error), key))
        return self.get(key)
