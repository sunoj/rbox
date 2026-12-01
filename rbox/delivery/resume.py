# Deliver a frozen task without replay or automatic migration.
# Exports deliver; uses client inspection seams and delivery diagnostics.
import base64
import json
from pathlib import Path
from rbox.remote import Remote
from rbox import low_trust_delivery
from rbox.delivery.diagnostics import step
from rbox.tasks.model import Record, object_json


def deliver(key: str, lock_timeout: float) -> dict[str, object]:
    from rbox.delivery.selection import payload_file
    from rbox.tasks.client import require_frozen, remote_for
    from rbox.tasks.client import journal, task_directory, digest, inspect_and_remember, observation_lock
    record = journal().get(key)
    if record.state == "DISCARDED":
        raise ValueError("Discarded task cannot be delivered")
    if record.state in ("SUCCEEDED", "FAILED", "NOT_STARTED", "CANCELLED"):
        return record.receipt()
    step("transport/probe")
    remote = remote_for(record)
    remote.box.require_repo(record.spec.repo)
    remote.lock_timeout = lock_timeout
    heal_pending_reset(remote, record)
    step("boot-id", remote=remote)
    generation = remote.execute("cat /proc/sys/kernel/random/boot_id").check().stdout.decode().strip()
    if remote.peer is None:
        raise RuntimeError("Task transport identity unavailable")
    step("bind", remote=remote)
    with observation_lock(task_directory(key)):
        record = journal().bind(key, json.dumps(remote.peer.identity),
                            record.generation or generation, record.spec)
    remote.expected_identity = remote.peer.identity
    step("inspection")
    existing, receipt = inspect_and_remember(remote, key)
    if existing["state"] != "MISSING":
        return receipt
    if (record.state == "LOCAL_PENDING" and record.delivery_attempted
            and record.accept_sent is not False and existing.get("rollback_prone") is not False):
        detail = ("Acceptance uncertain: original task is missing on a rollback-prone or unknown box; "
                  "the command may already have run; command was not rerun")
        with observation_lock(task_directory(key)):
            current = journal().get(key)
            if current.state != "LOCAL_PENDING":
                return current.receipt()
            return journal().observed(key, "UNKNOWN", None, detail, basis=current.state).receipt()
    if record.state != "LOCAL_PENDING" or record.generation != generation:
        raise RuntimeError("Original task or box generation is lost; command was not rerun")
    package = payload_file(task_directory(key))
    if digest(package) != record.digest:
        raise ValueError("Frozen task payload has changed")
    step("stamp check")
    require_frozen(remote, record)
    return upload_task(remote, record, package)


def heal_pending_reset(remote: Remote, record: Record) -> None:
    if (record.state != "LOCAL_PENDING" or record.binding or record.delivery_attempted
            or record.accept_sent is True):
        return
    remote.command_argv("", admin=True)
    if remote.state.data.get("reset_pending") is True:
        remote.heal()


def upload_task(remote: Remote, record: Record, package: Path) -> dict[str, object]:
    from rbox.delivery.selection import deliver_payload
    from rbox.tasks.client import endpoint, journal, observation_lock, task_directory, remember, validate
    key = record.spec.id
    overlay: list[str] = []
    if record.previous_boxes:
        encoded = json.dumps({"spec": record.spec.encode(), "components": record.components,
                              "spec_digest": record.spec_digest}).encode()
        overlay.append(base64.b64encode(encoded).decode())
    low_trust_delivery.scan_package(remote.box, record, package)  # Scan before begin_delivery.
    if not journal().begin_delivery(record):
        return journal().get(key).receipt()
    accepted = deliver_payload(remote, record, package, overlay)
    if accepted is None:
        step("accept")
        accepted = send_accept(remote, record, endpoint("accept", record, str(package.stat().st_size),
                                                       record.generation, *overlay))
    with observation_lock(task_directory(key)):
        return remember(record, validate(record, accepted))


def mark_accept_sent(record: Record, sent: bool = True) -> None:
    from rbox.tasks.client import journal
    database = journal()
    with database.transaction() as connection:
        current = database.decode(connection.execute(
            "SELECT * FROM tasks WHERE id=?", (record.spec.id,)).fetchone())
        if (current.spec != record.spec or current.binding != record.binding
                or current.generation != record.generation or current.state == "DISCARDED"):
            raise ValueError("Task changed before acceptance; delivery refused")
        connection.execute("UPDATE tasks SET accept_sent=? WHERE id=?", (int(sent), record.spec.id))


def send_accept(remote: Remote, record: Record, command: str) -> dict[str, object]:
    mark_accept_sent(record)
    try:
        response = remote.execute(command, timeout=5400)
    except (OSError, ValueError, RuntimeError) as error:
        if getattr(error, "request_sent", None) is False:
            mark_accept_sent(record, False)
        raise
    try:
        raw = object_json(response.stdout)
    except ValueError:
        response.check()
        raise
    if raw.get("accept_refused") is True or raw.get("error") == "DELTA_BASE_UNAVAILABLE":
        mark_accept_sent(record, False)
        if raw.get("error") != "DELTA_BASE_UNAVAILABLE":
            raise ValueError(str(raw.get("error", "Task acceptance refused")))
    response.check()
    return raw
