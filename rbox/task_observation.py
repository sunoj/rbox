# Observation-only reconciliation of durable tasks after ensured node replacement.
# Preserves acceptance bindings and validates original records without authorizing delivery.
import json

from rbox.config import load
from rbox.remote import Remote
from rbox.tasks.model import Record


def remote_for(record: Record, *, observation: bool = False) -> Remote:
    boxes = {box.name: box for box in load()}
    box = boxes.get(record.spec.box)
    if box is None or box.user != record.spec.user:
        raise ValueError("Task box or build user is no longer configured")
    remote = Remote(box, quiet=True, observation=observation)
    if record.binding:
        values: object = json.loads(record.binding)
        if not isinstance(values, list) or len(values) != 2 or not all(isinstance(v, str) for v in values):
            raise ValueError("Invalid task identity binding")
        remote.expected_identity = (str(values[0]), str(values[1]))
        state = remote.state.data
        current = state.get("identity")
        if (observation and state.get("ensure_stamp") and state.get("reset_pending") is False
                and isinstance(current, list) and len(current) == 2
                and all(isinstance(value, str) for value in current)):
            remote.expected_identity = (str(current[0]), str(current[1]))
    return remote


def changed_identity(remote: Remote, record: Record) -> bool:
    identity = getattr(remote, "expected_identity", None)
    return (isinstance(identity, tuple) and bool(record.binding)
            and list(identity) != json.loads(record.binding))


def reconciled(remote: Remote, record: Record, raw: dict[str, object]) -> dict[str, object]:
    if not changed_identity(remote, record):
        return raw
    assert remote.peer is not None
    old = json.loads(record.binding)[0]
    detail = (f"box identity changed after acceptance (was {old}, now {remote.peer.identity[0]}); ")
    if raw["state"] == "MISSING":
        return {**raw, "state": "UNKNOWN", "command_exit": None,
                "detail": detail + "original task is missing; command was not rerun; "
                "re-running with a fresh submit is the operator's decision"}
    return {**raw, "detail": detail + str(raw["detail"])}
