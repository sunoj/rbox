# Private atomic launch identity records for detached jobs.
# Exports Plan, load/save and remember_job; depends on State and validated jobs.
from dataclasses import asdict, dataclass

from rbox.config import BoxName
from rbox.remote import Remote
from rbox.state import State


@dataclass
class Plan:
    box: str
    identity: tuple[str, str]


def string(raw: dict[str, object], key: str) -> str:
    value = raw[key]
    if not isinstance(value, str):
        raise ValueError(f"Invalid recovery field: {key}")
    return value


def strings(raw: dict[str, object], key: str) -> list[str]:
    value = raw[key]
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"Invalid recovery field: {key}")
    return [str(item) for item in value]


def job_state(job: str) -> State:
    from rbox.jobs import job_path
    job_path(job)
    return State(BoxName("job-" + job))


def save(job: str, plan: Plan) -> None:
    record = job_state(job)
    record.data = asdict(plan)
    record.save()


def remember_job(remote: Remote, job: str) -> None:
    if remote.peer is not None:
        save(job, Plan(remote.box.name, remote.peer.identity))


def decode(raw: dict[str, object]) -> Plan:
    identity = strings(raw, "identity")
    if len(identity) != 2:
        raise ValueError("Invalid recovery identity")
    return Plan(string(raw, "box"), (identity[0], identity[1]))


def load(job: str, remote: Remote) -> Plan | None:
    raw = job_state(job).data
    if not raw:
        return None
    try:
        plan = decode(raw)
        if plan.box != remote.box.name:
            raise ValueError("job belongs to another box")
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError("Invalid local job recovery record") from error
    return plan
