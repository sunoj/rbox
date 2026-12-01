# Bounded delivery of frozen payloads from the receiver's durable byte offset.
# Exports upload; uses authenticated Remote endpoints and optional Tailscale path diagnostics.
import sys
import time
from rbox.delivery import rates
from rbox.delivery.diagnostics import selected, step, step_path
from pathlib import Path

from rbox.remote import Remote
from rbox.tasks.model import Record, object_json
from rbox.tasks.receive import CHUNK_SIZE
from rbox.tailscale.path import transport

CHUNK_TIMEOUT = 600.0


def offset(raw: bytes, total: int) -> int:
    value = object_json(raw).get("offset")
    if type(value) is not int or not 0 <= value <= total:
        raise ValueError("Invalid task upload offset")
    return value


def progress(remote: Remote, sent: int | None, total: int, rate: float | None = None) -> None:
    path = transport(remote.peer.identity) if remote.peer is not None else ""
    step_path(path)
    suffix = f" via {path}" if path else ""
    speed = f"{rate:.0f} bytes/s" if rate else "unknown rate"
    eta = rates.estimate(total - (sent or 0), rate)
    if sent is None:
        label = "unknown (querying receiver offset)"
    else:
        label = str(sent)
    print(f"resume: {label} / {total} bytes{suffix}; {speed}; ETA {eta}", file=sys.stderr, flush=True)


def upload(remote: Remote, record: Record, package: Path, *, wire: str = "") -> dict[str, object] | None:
    from rbox.tasks.client import endpoint
    total = package.stat().st_size
    selected(wire or record.digest, total)
    step("upload offset", total=total, remote=remote)
    progress(remote, None, total, rates.rate(record.spec.box))
    operation = "delta-" if wire else ""
    metadata = [wire] if wire else []
    response = remote.execute(endpoint(operation + "offset", record, str(total), *metadata)).check()
    raw = object_json(response.stdout)
    if "state" in raw:
        return raw
    sent = offset(response.stdout, total)
    step("upload offset", acknowledged=sent)
    print(f"resume: receiver-confirmed offset {sent}", file=sys.stderr, flush=True)
    progress(remote, sent, total, rates.rate(record.spec.box))
    with package.open("rb") as stream:
        stream.seek(sent)
        while sent < total:
            data = stream.read(min(CHUNK_SIZE, total - sent))
            if not data:
                raise ValueError("Frozen task payload was truncated")
            command = endpoint(operation + "chunk", record, str(total), *metadata, str(sent),
                               str(len(data)))
            step(f"chunk {sent // CHUNK_SIZE + 1}")
            started = time.monotonic()
            response = remote.execute(command, data=data, timeout=CHUNK_TIMEOUT).check()
            raw = object_json(response.stdout)
            if "state" in raw:
                return raw
            confirmed = offset(response.stdout, total)
            if confirmed != sent + len(data):
                raise ValueError("Invalid task chunk acknowledgement")
            rate = rates.measured(record.spec.box, len(data), time.monotonic() - started)
            sent = confirmed
            step("chunk", acknowledged=sent)
            progress(remote, sent, total, rate)
    return None
