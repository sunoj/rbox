# Isolate unreadable journal rows without weakening single-task reads or changing stored data.
# Exports decode and scan; diagnostics for daemon scans are bounded per journal row per process.
import json
import sqlite3
import sys
from collections.abc import Callable, Iterator, Iterable
from pathlib import Path
from typing import cast

from rbox.tasks.model import Record, Spec, STATES, TaskState, ObservationError, object_json

_REPORTED: set[tuple[Path, str]] = set()


def stored_json(row: sqlite3.Row, field: str, *, object_only: bool = False) -> object:
    try:
        return object_json(row[field]) if object_only else json.loads(row[field])
    except (ValueError, TypeError) as error:
        raise ValueError(f"{field} {row[field]!r}: {error}") from error


def history(row: sqlite3.Row) -> tuple[str, ...]:
    value = stored_json(row, "previous_boxes")
    try:
        return tuple(cast(Iterable[str], value))
    except TypeError as error:
        raise ValueError(f"previous_boxes {row['previous_boxes']!r}: {error}") from error


def decode(row: sqlite3.Row) -> Record:
    try:
        return record(row)
    except (ValueError, TypeError) as error:
        raise ValueError(f"task {row['id']}: {error}") from error


def scan(rows: Iterable[sqlite3.Row], decoder: Callable[[sqlite3.Row], Record],
         *, once: Path | None = None) -> Iterator[Record]:
    for row in rows:
        try:
            yield decoder(row)
        except ValueError as error:
            key = (once.resolve(), row['id']) if once is not None else None
            if key is None or key not in _REPORTED:
                print(f"rbox: skipping undecodable {error}", file=sys.stderr, flush=True)
                if key is not None:
                    _REPORTED.add(key)


def record(row: sqlite3.Row) -> Record:
    state = row["state"]
    if state not in STATES:
        raise ValueError(f"Invalid stored task state: {state!r}")
    return Record(Spec.decode(row["spec"]), row["digest"], cast(TaskState, state),
                  row["token"], row["pid"], row["boot"], row["start"], row["command_exit"],
                  row["detail"], row["binding"], row["generation"], row["attempts"],
                  cast(ObservationError, stored_json(row, "observation_error", object_only=True))
                  if row["observation_error"] is not None else None, row["observed_at"],
                  row["submitted_at"], bool(row["delivery_attempted"]), bool(row["receipt_received"]),
                  history(row),
                  cast(dict[str, str], stored_json(row, "components")) if row["components"] is not None else None,
                  bool(row["fenced"]), row["receipt_seq"], row["receipt_instance"], row["receipt_launch"],
                  cast(dict[str, object], stored_json(row, "delivery_error", object_only=True)) if row["delivery_error"] else None,
                  None if row["accept_sent"] is None else bool(row["accept_sent"]),
                  row["attempt_change"] or "", row["started_at"], row["finished_at"],
                  row["cpu_user_s"], row["cpu_sys_s"], row["max_rss_kib"],
                  row["cancel_requested_at"] if "cancel_requested_at" in row.keys() else None)
