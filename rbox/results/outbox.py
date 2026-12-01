# Persistent per-task result delivery with bounded chunks and durable acknowledgement cursors.
# Network failure affects delivery only; this module never launches a task command.
import json
import os
import random
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from rbox.results.protocol import Callback, CHUNK, COMPLETED, encode
from rbox.results.https import Handler
from rbox.tasks.files import alive, digest, durable_write
from rbox.tasks.model import Record, integer, object_json


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req: Request, fp: object, code: int, msg: str,
                         headers: object, newurl: str) -> None:
        return None


def load(path: Path) -> dict[str, object]:
    return object_json(path.read_bytes()) if path.exists() else {}


def manifest(directory: Path, record: Record) -> dict[str, object] | None:
    path = directory / "result.json"
    if path.exists():
        return load(path)
    if record.state not in COMPLETED or alive(record.pid, record.boot, record.start):
        return None
    log = directory / "log"
    if not log.exists():
        return None
    with log.open("rb") as stream:
        os.fsync(stream.fileno())
    from rbox.delivery.markers import store_markers
    from rbox.tasks.store import Store
    database = directory.parent.parent / "tasks.sqlite"
    receipt = {**record.receipt(), "attempts": record.attempts}
    if database.is_file():
        with Store(database).transaction() as connection:
            row = connection.execute("SELECT seq FROM tasks WHERE id=?", (record.spec.id,)).fetchone()
        if row is not None:
            receipt.update(seq=row["seq"], **store_markers(database, read_only=True))
    result = {"receipt": receipt, "log_size": log.stat().st_size, "log_hash": digest(log)}
    durable_write(path, json.dumps(result).encode())
    return result


def request(callback: Callback, key: str, data: bytes) -> dict[str, object]:
    message = Request(callback.url + "/" + key, data=data, method="POST",
                      headers={"Authorization": "Bearer " + callback.secret,
                               "Content-Type": "application/json"})
    with build_opener(ProxyHandler({}), NoRedirect(), Handler()).open(message, timeout=10) as response:
        raw = response.read(4097)
        if len(raw) > 4096:
            raise ValueError("Result acknowledgement exceeds size limit")
    return object_json(raw)


def deliver(directory: Path, record: Record, now: float) -> None:
    callback = directory / "callback.json"
    if not callback.exists():
        return
    control_path = directory / "result-delivery.json"
    control = load(control_path)
    if control.get("acked") is True or float(control.get("next_attempt", 0)) > now:
        return
    body = manifest(directory, record)
    if body is None:
        return
    offset = integer(control, "offset") if "offset" in control else 0
    attempts = integer(control, "attempts") + 1 if "attempts" in control else 1
    updated: dict[str, object] = {"offset": offset, "attempts": attempts, "acked": False}
    try:
        with (directory / "log").open("rb") as stream:
            stream.seek(offset)
            data = stream.read(CHUNK)
        receipt = request(Callback.read(callback), record.spec.id, encode(body, offset, data))
        received = integer(receipt, "offset")
        size = integer(body, "log_size")
        if receipt.get("id") != record.spec.id or receipt.get("payload_hash") != record.digest:
            raise ValueError("Result acknowledgement identity mismatch")
        if received > size or type(receipt.get("complete")) is not bool:
            raise ValueError("Invalid result acknowledgement")
        if receipt["complete"] and received != size:
            raise ValueError("Premature result acknowledgement")
        updated.update(offset=received, acked=receipt["complete"], attempts=0, next_attempt=0, error="")
    except Exception as error:
        delay = min(60, 2 ** min(attempts - 1, 6)) * random.uniform(0.8, 1.2)
        category = f"HTTP {error.code}" if isinstance(error, HTTPError) else type(error).__name__
        updated.update(next_attempt=max(now, time.time()) + delay, error=category)
    durable_write(control_path, json.dumps(updated).encode())
