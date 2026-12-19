# Before `rbox stop` destroys a Colab runtime's disk, copy what its tasks left there to the local store.
# Exports collect; uses the task client's observation and log pull, which leave state, exit code and a
# complete log that later queries answer locally. Task outputs are not copied.
import json
import sys

from rbox.config import Box
from rbox.journal_rows import scan


def current(record_binding: str, endpoint: str) -> bool:
    try:
        return json.loads(record_binding)[0] == endpoint
    except (ValueError, TypeError, IndexError, KeyError):
        return False


def collect(box: Box, endpoint: str) -> list[str]:
    """Observes this runtime's unfinished tasks, pulls finished ones' logs; returns ids still unfinished."""
    from rbox.tasks import client
    from rbox.task_logs import complete
    database = client.journal()
    # A delivery whose acceptance reply was lost stays LOCAL_PENDING or UNKNOWN; ask the box too.
    with database.transaction() as connection:
        rows = connection.execute("SELECT * FROM tasks WHERE state IN ('LOCAL_PENDING', 'UNKNOWN')"
                                  " ORDER BY seq").fetchall()
    mine = [record for record in [*database.active(), *scan(rows, database.decode)]
            if record.spec.box == box.name and current(record.binding, endpoint)]
    for record in mine:
        try:
            client.observe(record.spec.id, False, 30)
        except (OSError, RuntimeError, ValueError) as error:
            print(f"rbox: {box.name}: task {record.spec.id} not observed before stop: {error}",
                  file=sys.stderr)
    for record in database.completed():
        directory = client.task_directory(record.spec.id)
        if (record.spec.box != box.name or not current(record.binding, endpoint)
                or (directory / "result-receipt.json").exists() or complete(directory / "collected.log")):
            continue
        try:
            client.collect(record.spec.id)
        except (OSError, RuntimeError, ValueError) as error:
            print(f"rbox: {box.name}: log of task {record.spec.id} not collected before stop: {error}",
                  file=sys.stderr)
    return [record.spec.id for record in database.active()
            if record.spec.box == box.name and current(record.binding, endpoint)]
