# Local durable-task inventory and safe undelivered-task mutations.
# Confirmed receiver fences authorize retirement after uncertain uploads.
import json
import shlex
import sys
from dataclasses import asdict, replace
from datetime import datetime, timezone
from typing import cast

from rbox import ensure, stamps
from rbox.config import Box
from rbox.tasks.model import Record, STATES
from rbox.tasks.store import Store


def undelivered(record: Record, retired: Record | None = None) -> None:
    if record.state != "LOCAL_PENDING" or record.receipt_received or \
            (record.delivery_attempted and record != retired) or \
            (record.binding and not record.fenced and record != retired):
        raise ValueError("Task is accepted, discarded or delivery outcome is unknown; mutation refused")


def rebind(database: Store, key: str, box: Box) -> Record:
    from rbox.task_admin.retirement import mutation
    record = database.get(key)
    unchanged = record.spec.box == box.name and record.spec.user == box.user
    if not unchanged:
        box.require_repo(record.spec.repo)
    with mutation(database, key, unchanged=unchanged) as basis:
        return _rebind(database, key, box, basis if basis.delivery_attempted and not unchanged else None)


def _rebind(database: Store, key: str, box: Box, retired: Record | None) -> Record:
    with database.transaction() as connection:
        row = connection.execute("SELECT * FROM tasks WHERE id=?", (key,)).fetchone()
        if row is None:
            raise ValueError("Unknown local task")
        record = database.decode(row)
        if record.spec.box == box.name and record.spec.user == box.user:
            return record
        undelivered(record, retired)
        components = ensure.components(box)
        spec = replace(record.spec, box=box.name, user=box.user, stamp=stamps.digest(components),
                       min_free_kib=box.free_floor_gib * 1024 ** 2,
                       target_cap_bytes=box.scheduling.target_cap_for(record.spec.repo) * 1024 ** 3)
        history = json.dumps([*record.previous_boxes, record.spec.box])
        connection.execute("UPDATE tasks SET spec=?, previous_boxes=?, components=?, binding='',"
                           "generation='', fenced=0, delivery_attempted=0, accept_sent=0,"
                           "delivery_error=NULL,"
                           "observation_error=NULL, observed_at=NULL WHERE id=?",
                           (spec.encode(), history, json.dumps(components), key))
    return database.get(key)


def discard(database: Store, key: str) -> Record:
    from rbox.task_admin.retirement import mutation
    with mutation(database, key) as basis:
        return _discard(database, key, basis if basis.delivery_attempted else None)


def _discard(database: Store, key: str, retired: Record | None) -> Record:
    with database.transaction() as connection:
        row = connection.execute("SELECT * FROM tasks WHERE id=?", (key,)).fetchone()
        if row is None:
            raise ValueError("Unknown local task")
        record = database.decode(row)
        if record.state == "DISCARDED":
            return record
        undelivered(record, retired)
        connection.execute("UPDATE tasks SET state='DISCARDED', detail='Discarded before delivery' "
                           "WHERE id=?", (key,))
    return database.get(key)


def inventory(database: Store, *, box: str | None = None, repo: str | None = None,
              state: str | None = None, limit: int = 20) -> list[dict[str, object]]:
    if limit <= 0 or (state is not None and state not in STATES):
        raise ValueError("Task limit must be positive and state must be valid")
    clauses: list[str] = []
    values: list[str | int] = []
    for name, value in (("box", box), ("repo", repo), ("state", state)):
        if value is not None:
            clauses.append("state=?" if name == "state" else
                           f"(CASE WHEN json_valid(spec) THEN json_extract(spec, '$.{name}')=? ELSE 1 END)")
            values.append(value)
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    with database.transaction() as connection:
        rows = connection.execute("SELECT * FROM tasks" + where + " ORDER BY seq DESC LIMIT ?",
                                  (*values, limit)).fetchall()
    result: list[dict[str, object]] = []
    for row in rows:
        try:
            result.append(full_record(database.decode(row)))
        except ValueError as error:
            print(f"rbox: undecodable {error}", file=sys.stderr)
            result.append({"id": row["id"], "state": row["state"], "error": str(error)})
    return result


def full_record(record: Record) -> dict[str, object]:
    result = asdict(record)
    result.update(asdict(record.spec))
    result.update(payload_hash=record.digest, spec_digest=record.spec_digest)
    return result


def print_inventory(records: list[dict[str, object]], json_output: bool) -> None:
    if json_output:
        print(json.dumps(records, sort_keys=True))
        return
    print("ID BOX REPO HEAD STATE SUBMITTED COMMAND")
    for record in records:
        if "error" in record:
            print(f"{record['id']} {record['state']} undecodable: {record['error']}")
            continue
        submitted = record["submitted_at"]
        timestamp = datetime.fromtimestamp(float(str(submitted)), timezone.utc).isoformat() \
            if submitted is not None else "unknown"
        command = shlex.join(cast(tuple[str, ...], record["command"]))
        command = " ".join(command.split())
        if len(command) > 80:
            command = command[:77] + "..."
        print(f"{record['id']} {record['box']} {record['repo']} {str(record['head'])[:12]} "
              f"{record['state']} {timestamp} {command}")
