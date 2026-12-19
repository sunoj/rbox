# Resume frozen submissions and observe original task outcomes with durable log collection.
# Uses authenticated Remote transport; transport timeouts never cause command replay or box migration.
import base64
import errno
import fcntl
import json
import math
import os
import shlex
import socket
import sys
import time
from pathlib import Path
from threading import Event
from typing import Literal

from rbox import ensure, reachability, runner
from rbox.config import load
from rbox.delivery.markers import missing_detail
from rbox.remote import Remote
from rbox.resolver import policy_denied
from rbox.task_inspection import inspect_and_remember, observation_lock
from rbox.task_observation import changed_identity, remote_for
from rbox.tasks.files import digest, flush_directory
from rbox.tasks.model import COMPLETED, ObservationError, Record, STATES, TERMINAL, object_json, wait_code
from rbox.tasks.snapshot import journal, task_directory

_Classification = Literal["timeout", "connection reset", "offline", "unreachable", "transport error",
                          "identity changed", "cooldown", "busy"]


def endpoint(operation: str, record: Record, *arguments: str) -> str:
    source = Path(__file__).with_name("receive.py").read_text()
    admission = "\n".join((Path(__file__).parent.parent / name).read_text() for name in
                          ("scheduling/space.py",
                           "idle_read.py", "launcher/environment.py", "store_identity.py",
                           "observation_state.py",
                           "delivery/markers.py", "delivery/delta.py", "delivery/bases.py",
                           "delivery/reconstruct.py", "delivery/admission.py", "delivery/fence.py",
                           "delivery/capacity.py"))
    if operation == 'cancel':
        from rbox.task_cancel import runtime_source
        admission += '\nCANCEL_RUNTIME = ' + repr(runtime_source()) + '\n'
        admission += (Path(__file__).parents[1] / 'delivery/cancellation.py').read_text()
    from rbox.delivery.capacity import capacity_source
    admission += "\nCAPACITY_SOURCE = " + repr(capacity_source()) + "\n"
    marker = '\nif __name__ != "__main__":'
    source = source.replace(marker, "\n" + admission + marker, 1)
    return shlex.join(["python3", "-c", source, operation, record.spec.id, record.digest, *arguments])


def validate(record: Record, raw: dict[str, object]) -> dict[str, object]:
    if raw.get("id") != record.spec.id or raw.get("state") not in (*STATES, "MISSING"):
        raise ValueError("Invalid remote task status")
    if raw["state"] == "MISSING":
        return raw
    if raw.get("payload_hash") != record.digest or raw.get("head") != record.spec.head:
        raise ValueError("Remote task source identity mismatch")
    if "spec_digest" in raw and raw["spec_digest"] != record.spec_digest:
        raise ValueError("Remote task specification identity mismatch")
    code = raw.get("command_exit")
    if code is not None and (type(code) is not int or not 0 <= code <= 255):
        raise ValueError("Invalid remote task exit code")
    if raw["state"] in ("SUCCEEDED", "FAILED") and code is None:
        raise ValueError("Missing terminal task exit code")
    if not isinstance(raw.get("detail"), str):
        raise ValueError("Invalid remote task detail")
    return raw


def query(remote: Remote, record: Record, offset: int = 0,
          timeout: float = runner.POLL_TIMEOUT) -> dict[str, object]:
    arguments = (str(offset), str(record.seq) if record.seq is not None else "", record.state,
                 "no-kick" if changed_identity(remote, record) else "kick")
    result = remote.execute(endpoint("inspect", record, *arguments), timeout=timeout).check()
    raw = validate(record, object_json(result.stdout))
    if (changed_identity(remote, record) and raw["state"] != "MISSING"
            and raw.get("spec_digest") != record.spec_digest):
        raise ValueError("Remote task specification identity mismatch")
    return raw


def observed_receipt(record: Record) -> dict[str, object]:
    receipt = record.receipt()
    receipt["observation_age_s"] = (None if record.observed_at is None else
                                    max(0.0, time.time() - record.observed_at))
    return receipt


def remember(record: Record, raw: dict[str, object]) -> dict[str, object]:
    if raw["state"] == "MISSING":
        state = "LOCAL_PENDING" if record.state == "LOCAL_PENDING" else "UNKNOWN"
        detail = "" if state == "LOCAL_PENDING" else missing_detail(record, raw)
        stored = journal().observed(record.spec.id, state, None, detail, basis=record.state)
    else:
        stored = journal().observed(record.spec.id, str(raw["state"]),
                                    raw["command_exit"], str(raw["detail"]), markers=raw, basis=record.state)
    receipt = observed_receipt(stored)
    for name in ("queue_position", "ahead", "missing_outputs"):
        if name in raw:
            receipt[name] = raw[name]
    if "coordinator_exit" in raw:
        receipt["coordinator_exit"] = raw["coordinator_exit"]
    receipt["observation"] = "reachable"
    return receipt


def resume(key: str, box: str | None = None, lock_timeout: float = 60) -> dict[str, object]:
    from rbox.jobs import validate_lock_timeout
    validate_lock_timeout(lock_timeout)
    if box is not None:
        from rbox.task_admin import rebind
        boxes = {item.name: item for item in load()}
        if box not in boxes:
            raise ValueError("resume --box requires a configured box name")
        rebind(journal(), key, boxes[box])
    journal().get(key)
    with (task_directory(key) / "delivery.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return deliver(key, lock_timeout)


def deliver(key: str, lock_timeout: float) -> dict[str, object]:
    from rbox.delivery.resume import deliver as perform
    from rbox.delivery.diagnostics import tracking
    with tracking(key):
        return perform(key, lock_timeout)


def require_frozen(remote: Remote, record: Record) -> None:
    actual = remote.execute('cat "$HOME/.rbox/stamp" 2>/dev/null || true').check().stdout.decode().strip()
    frozen = record.spec.stamp
    if actual == frozen:
        return
    current = ensure.stamp(remote.box)
    if current != frozen:
        raise RuntimeError(f"task {record.spec.id} was frozen under stamp {frozen}; "
                           f"this config computes {current}; box has {actual or 'missing'}")
    ensure.require(remote)


def transient(error: BaseException) -> bool:
    if isinstance(error, (runner.CommandTimeout, OSError)) or reachability.provider_step(error):
        return True
    message = str(error).lower()
    if "permission denied" in message or policy_denied(message):
        return False
    return any(word in message for word in ("offline", "timed out", "connection reset",
                                           "connection refused", "broken pipe", "no route",
                                           "network is unreachable", "command exited 255",
                                           "connection closed", "context deadline exceeded",
                                           "temporary failure in name resolution",
                                           "could not resolve hostname", "simular: stream truncated",
                                           "simular: transport unavailable", "simular mcp request failed"))


def observation_error(error: BaseException) -> ObservationError:
    kind: _Classification = "transport error"
    provider = reachability.provider_step(error)
    if provider is not None:
        detail = str(getattr(error, "detail", "") or getattr(error.__cause__, "detail", "")) or provider
        return {"classification": provider, "message": f"Provider refused the connection ({detail}); "
                "the box is unreachable until then; retry observation with the same task ID."}
    if isinstance(error, socket.gaierror):
        kind = "unreachable"
    elif isinstance(error, (runner.CommandTimeout, TimeoutError)):
        kind = "timeout"
    elif isinstance(error, OSError) and error.errno in (errno.ECONNRESET, errno.EPIPE):
        kind = "connection reset"
    elif isinstance(error, OSError) and error.errno in (errno.EHOSTUNREACH, errno.ENETUNREACH,
                                                      errno.ECONNREFUSED):
        kind = "unreachable"
    elif isinstance(error, OSError) and error.errno == errno.ETIMEDOUT:
        kind = "timeout"
    else:
        message = str(error).lower()
        if "box identity changed" in message:
            return {"classification": "identity changed",
                    "message": "box identity changed since binding (old/new identity unavailable); "
                               "the original instance cannot be fenced"}
        rules: tuple[tuple[_Classification, tuple[str, ...]], ...] = (
            ("timeout", ("timed out", "context deadline exceeded")),
            ("connection reset", ("connection reset", "connection closed", "broken pipe")),
            ("offline", ("offline",)),
            ("unreachable", ("connection refused", "no route", "network is unreachable",
                             "temporary failure in name resolution", "could not resolve hostname")),
        )
        for label, phrases in rules:
            if any(phrase in message for phrase in phrases):
                kind = label
                break
    messages = {
        "timeout": "Remote inspection timed out",
        "connection reset": "Inspection connection reset",
        "offline": "Remote inspection found the box offline",
        "unreachable": "Remote inspection could not reach the box",
        "transport error": "Remote inspection transport failed",
    }
    return {"classification": kind,
            "message": messages[kind] + "; retry observation with the same task ID."}


def provider_pause(error: BaseException, deadline: float) -> float | None:
    """A lockout allows one more provider call only at a named end that falls inside the window."""
    retry_at = reachability.provider_retry_at(error)
    pause = None if retry_at is None else retry_at - time.time()
    return pause if pause is not None and 0 < pause < deadline - time.monotonic() else None


def local_receipt(record: Record, wait: bool) -> tuple[dict[str, object], int]:
    receipt = observed_receipt(record)
    receipt["observation"] = "local"
    return receipt, wait_code(record.state, record.command_exit) if wait else 0


def failed(key: str, record: Record, error: BaseException) -> Record:
    if not transient(error):
        raise error
    with observation_lock(task_directory(key)):
        return journal().observation_failed(key, observation_error(error),
                                            basis=getattr(error, "observation_basis", record.state))


def observe(key: str, wait: bool, timeout: float) -> tuple[dict[str, object], int]:
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("Task observation timeout must be positive and finite")
    record = journal().get(key)
    if record.state in COMPLETED:
        return local_receipt(record, wait)
    if not record.binding:
        receipt = observed_receipt(record)
        receipt["observation"] = "local"
        return receipt, 75 if wait else 0
    remote = remote_for(record, observation=True)
    deadline = time.monotonic() + timeout
    receipt = observed_receipt(record)
    backoff = 1.0
    retried = False
    while True:
        record = journal().get(key)
        if record.state in COMPLETED:
            return local_receipt(record, wait)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            receipt["observation_age_s"] = observed_receipt(record)["observation_age_s"]
            return receipt, 124
        try:
            budget = min(runner.POLL_TIMEOUT, remaining / 2 if wait else remaining)
            _, receipt = inspect_and_remember(remote, key, timeout=budget)
            backoff = 1.0
            state = receipt["state"]
            if not wait or state in TERMINAL or state == "LOCAL_PENDING":
                return receipt, wait_code(str(state), receipt["command_exit"]) if wait else 0
        except (OSError, RuntimeError) as error:
            stored = failed(key, record, error)
            if stored.state in COMPLETED:
                return local_receipt(stored, wait)
            receipt.update(observed_receipt(stored))
            receipt["observation"] = "unreachable"
            if not wait:
                return receipt, 75
            if reachability.provider_step(error) is not None:
                # Polling a provider lockout can extend it: one retry at its named end, else stop.
                pause = None if retried else provider_pause(error, deadline)
                if pause is None:
                    return receipt, 75
                retried = True
                Event().wait(pause)
                continue
        Event().wait(min(backoff, max(0, deadline - time.monotonic())))
        if receipt.get("observation") == "unreachable":
            backoff = min(5.0, backoff * 2)


def collect(key: str) -> bytes:
    from rbox.task_logs import collect_log
    return collect_log(key)
