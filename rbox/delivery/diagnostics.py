# Track sanitized delivery failures and acknowledged progress without changing execution state.
# Exports tracking and step; journal writes take observe.lock after upload has stopped.
from contextlib import contextmanager
from contextvars import ContextVar
from collections.abc import Iterator
from typing import TYPE_CHECKING
from rbox.task_inspection import observation_lock
from rbox.tasks.model import COMPLETED
import json
import time

if TYPE_CHECKING:
    from rbox.remote import Remote

_current: ContextVar[dict[str, object] | None] = ContextVar('delivery', default=None)


def step(name: str, *, acknowledged: int | None = None, total: int | None = None,
         remote: "Remote | None" = None) -> None:
    current = _current.get()
    if current is None:
        return
    current['step'] = name
    if acknowledged is not None:
        current['acknowledged'] = acknowledged
        history = {key: current[key] for key in
                   ('acknowledged', 'wire_digest', 'wire_total')}
        history['observed_at'] = time.time()
        current['historical_ack'] = history
    if total is not None:
        current['wire_total'] = total
    peer = getattr(remote, 'peer', None)
    if peer is not None:
        current['transport'] = getattr(peer, 'path', '') or 'unknown'


def step_path(path: str) -> None:
    current = _current.get()
    if current is not None and path:
        current["transport"] = path


def selected(wire: str, total: int) -> None:
    current = _current.get()
    if current is not None:
        current.update(acknowledged=None, wire_digest=wire, wire_total=total)


def description(current: dict[str, object]) -> str:
    ack = current['acknowledged']
    status = 'current offset unknown' if ack is None else f'receiver-confirmed offset {ack}'
    wire = current['wire_total']
    text = (f"{status}; wire bytes {wire if wire is not None else 'unknown'}; "
            f"payload bytes {current['payload_total']}")
    if current['wire_digest']:
        text += f"; wire {current['wire_digest']}"
    history = current['historical_ack']
    if isinstance(history, dict):
        text += (f"; historical ack {history['acknowledged']} / {history['wire_total']}"
                 f" bytes, wire {history['wire_digest']} at {history['observed_at']}")
    return text


@contextmanager
def tracking(key: str) -> Iterator[None]:
    from rbox.tasks.client import observation_error, transient, journal, task_directory
    from rbox.tasks.files import payload_file
    basis = journal().get(key)
    current: dict[str, object] = {
        'step': 'transport/probe', 'acknowledged': None, 'wire_total': None,
        'wire_digest': None, 'historical_ack': (basis.delivery_error or {}).get('historical_ack'),
        'payload_total': (0 if basis.state in COMPLETED  # retention may have pruned the payload
                          else payload_file(task_directory(key)).stat().st_size),
        'transport': 'unknown'}
    token = _current.set(current)
    try:
        yield
    except (OSError, RuntimeError) as error:
        diagnostic = observation_error(error)
        if transient(error) or diagnostic['classification'] == 'identity changed':
            current['classification'] = diagnostic['classification']
            # Keep the historical sentence intact for callers that match it; details follow.
            message = ("rbox: delivery unconfirmed; original task retained; use resume with the same id "
                       f"(at {current['step']}: {description(current)}, "
                       f"via {current['transport']}: {current['classification']})")
            if diagnostic['classification'] == 'identity changed':
                message = 'rbox: delivery refused; ' + diagnostic['message']
            error.delivery_message = message
            try:
                with observation_lock(task_directory(key)):
                    database = journal()
                    with database.transaction() as connection:
                        row = database.decode(connection.execute(
                            "SELECT * FROM tasks WHERE id=?", (key,)).fetchone())
                        if row.spec == basis.spec and not row.receipt_received and row.state == basis.state:
                            connection.execute('UPDATE tasks SET delivery_error=? WHERE id=?',
                                               (json.dumps(current), key))
            except Exception:
                pass
        raise
    finally:
        _current.reset(token)


@contextmanager
def preparing() -> Iterator[None]:
    try:
        yield
    except (OSError, RuntimeError, ValueError):
        step("transport/probe")
        raise
