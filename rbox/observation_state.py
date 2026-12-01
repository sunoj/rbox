# Monotonic durable-task observation guards shared by journals and standalone inspection.
# Exports state_behind, rollback_observation and record_markers; stdlib-only and inlined into the receiver.
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import sqlite3
    from rbox.tasks.model import Record

# PREPARING shares QUEUED's rank: the worker requeues an unlaunched attempt (startup retry).
STATE_ORDER: dict[str, int] = {state: rank for rank, states in enumerate((
    ("LOCAL_PENDING",), ("QUEUED", "PREPARING"), ("STARTING",), ("RUNNING",),
    ("SUCCEEDED", "FAILED", "NOT_STARTED", "UNKNOWN", "DISCARDED", "CANCELLED"))) for state in states}


def state_behind(observed: str, actual: str) -> bool:
    return STATE_ORDER[actual] < STATE_ORDER[observed]


def rollback_observation(record: "Record", raw: dict[str, object], *,
                         basis: str | None = None) -> dict[str, object]:
    state = str(raw["state"])
    observed = record.state if basis is None else basis
    if state == "MISSING" or not state_behind(observed, state):
        return raw
    detail = (f"box state rolled back after observation (journal {observed}, box {state}); "
              "command was not rerun; re-verifying with a fresh submit is the operator's decision")
    return {**raw, "state": "UNKNOWN", "command_exit": None, "detail": detail}

def record_markers(connection: "sqlite3.Connection", key: str, markers: dict[str, object]) -> None:
    columns = {"seq": "receipt_seq", "instance": "receipt_instance", "launch": "receipt_launch",
               "token": "token", "attempts": "attempts"}
    old = connection.execute("SELECT token FROM tasks WHERE id=?", (key,)).fetchone()[0]
    token = markers.get("token")
    if old and isinstance(token, str) and token and old != token:
        warning = f"attempt changed: {old} → {token}; the command may have run more than once"
        connection.execute("UPDATE tasks SET attempt_change=? WHERE id=?", (warning, key))
    for name, column in columns.items():
        value = markers.get(name)
        valid = (type(value) is int and value >= (1 if name == "seq" else 0)
                 if name in ("seq", "attempts") else isinstance(value, str))
        if valid:
            connection.execute(f"UPDATE tasks SET {column}=? WHERE id=?", (value, key))


MEASUREMENTS = ("started_at", "finished_at", "cpu_user_s", "cpu_sys_s", "max_rss_kib")


def measurements(raw: dict[str, object]) -> dict[str, int | float]:
    import math
    values: dict[str, int | float] = {}
    for name in MEASUREMENTS:
        value = raw.get(name)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return {}
        try:
            if not math.isfinite(value) or value < 0:
                return {}
        except OverflowError:
            return {}
        values[name] = value
    if values["finished_at"] < values["started_at"] or type(values["max_rss_kib"]) is not int:
        return {}
    if values["max_rss_kib"] > 2 ** 63 - 1:
        return {}
    return values


def record_measurements(connection: "sqlite3.Connection", key: str, raw: dict[str, object]) -> None:
    values = measurements(raw)
    if values:
        assignments = ",".join(f"{name}=COALESCE({name},?)" for name in values)
        connection.execute(f"UPDATE tasks SET {assignments} WHERE id=?", (*values.values(), key))
