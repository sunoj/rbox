# Validated immutable task requests and mutable execution records.
# Shared by local submission and remote workers; depends only on the standard library.
import json
import hashlib
import re
from dataclasses import asdict, dataclass
from typing import Literal, TypedDict, cast

TaskState = Literal["LOCAL_PENDING", "QUEUED", "PREPARING", "STARTING", "RUNNING",
                    "SUCCEEDED", "FAILED", "NOT_STARTED", "UNKNOWN", "DISCARDED", "CANCELLED"]
STATES = ("LOCAL_PENDING", "QUEUED", "PREPARING", "STARTING", "RUNNING",
          "SUCCEEDED", "FAILED", "NOT_STARTED", "UNKNOWN", "DISCARDED", "CANCELLED")
TERMINAL = ("SUCCEEDED", "FAILED", "NOT_STARTED", "UNKNOWN", "DISCARDED", "CANCELLED")
COMPLETED = ("SUCCEEDED", "FAILED", "NOT_STARTED", "DISCARDED", "CANCELLED")
MAX_PAYLOAD = 512 * 1024 ** 2
MAX_QUEUED = 100


def wait_code(state: str, code: object) -> int:
    if state == "LOCAL_PENDING":
        return 75
    if state == "CANCELLED":
        return 79
    if state == "UNKNOWN":
        return 76
    if state == "NOT_STARTED" and code is None:
        return 125
    return int(str(code or 0))


class ObservationError(TypedDict):
    classification: Literal["timeout", "connection reset", "offline", "unreachable", "transport error",
                            "identity changed", "cooldown", "busy"]
    message: str


def task_id(value: str) -> str:
    if not re.fullmatch(r"[a-f0-9]{32}", value):
        raise ValueError("Invalid task id")
    return value


def object_json(value: str | bytes) -> dict[str, object]:
    raw: object = json.loads(value)
    if not isinstance(raw, dict) or not all(isinstance(key, str) for key in raw):
        raise ValueError("Expected a JSON object")
    return cast(dict[str, object], raw)


def text(raw: dict[str, object], key: str) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or "\0" in value:
        raise ValueError(f"Invalid task field: {key}={value!r}")
    return value


def integer(raw: dict[str, object], key: str) -> int:
    value = raw.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"Invalid task field: {key}={value!r}")
    return value


def strings(raw: dict[str, object], key: str) -> tuple[str, ...]:
    value = raw.get(key)
    if not isinstance(value, list) or not all(isinstance(item, str) and "\0" not in item for item in value):
        raise ValueError(f"Invalid task field: {key}={value!r}")
    return tuple(cast(list[str], value))


@dataclass(frozen=True)
class Spec:
    id: str
    box: str
    user: str
    repo: str
    head: str
    command: tuple[str, ...]
    env: tuple[str, ...]
    jobs: int
    stamp: str
    min_free_kib: int
    target_cap_bytes: int
    version: int = 1
    cache_ttl: int = 86400

    outputs: tuple[str, ...] = ()

    def encode(self) -> str:
        raw = asdict(self)
        if not self.outputs:
            del raw["outputs"]
        return json.dumps(raw, sort_keys=True, separators=(",", ":"))

    @classmethod
    def decode(cls, encoded: str | bytes) -> "Spec":
        try:
            raw = object_json(encoded)
        except (ValueError, TypeError) as error:
            raise ValueError(f"Invalid spec JSON {encoded!r}: {error}") from error
        spec = cls(id=text(raw, "id"), box=text(raw, "box"), user=text(raw, "user"),
                   repo=text(raw, "repo"), head=text(raw, "head"), command=strings(raw, "command"),
                   env=strings(raw, "env"), jobs=integer(raw, "jobs"), stamp=text(raw, "stamp"),
                   min_free_kib=integer(raw, "min_free_kib"),
                   target_cap_bytes=integer(raw, "target_cap_bytes"), version=integer(raw, "version"),
                   cache_ttl=integer(raw, "cache_ttl") if "cache_ttl" in raw else 86400,
                   outputs=strings(raw, "outputs") if "outputs" in raw else ())
        spec.validate()
        return spec

    def validate(self) -> None:
        spec = self
        from rbox.jobs import validate_run
        from rbox.config import repo_name
        try:
            task_id(spec.id)
        except ValueError as error:
            raise ValueError(f"Invalid task id: {spec.id!r}") from error
        try:
            validate_run(list(spec.command), spec.jobs, list(spec.env), 0)
        except ValueError as error:
            raise ValueError(f"command={list(spec.command)!r}, jobs={spec.jobs!r}, "
                             f"env={list(spec.env)!r}: {error}") from error
        if spec.outputs:
            from rbox.task_outputs import declarations
            try:
                declarations(spec.outputs)
            except ValueError as error:
                raise ValueError(f"outputs={spec.outputs!r}: {error}") from error
        if spec.version != 1:
            raise ValueError(f"spec version {spec.version} is not supported (this release reads version 1)")
        try:
            valid_repo = repo_name(spec.repo) == spec.repo and "/" not in spec.repo
        except ValueError:
            valid_repo = False
        if not valid_repo:
            raise ValueError(f"Invalid task repository: {spec.repo!r}")
        if not all(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", value)
                   for value in (spec.box, spec.user)) or spec.user == "root":
            raise ValueError(f"Invalid task box={spec.box!r} or user={spec.user!r}")
        if not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", spec.head):
            raise ValueError(f"Invalid task head: {spec.head!r}")
        if not re.fullmatch(r"[a-f0-9]{64}", spec.stamp):
            raise ValueError(f"Invalid task stamp: {spec.stamp!r}")


@dataclass(frozen=True)
class Record:
    spec: Spec
    digest: str
    state: TaskState
    token: str = ""
    pid: int = 0
    boot: str = ""
    start: str = ""
    command_exit: int | None = None
    detail: str = ""
    binding: str = ""
    generation: str = ""
    attempts: int = 0
    observation_error: ObservationError | None = None
    observed_at: float | None = None
    submitted_at: float | None = None
    delivery_attempted: bool = False
    receipt_received: bool = False
    previous_boxes: tuple[str, ...] = ()
    components: dict[str, str] | None = None
    fenced: bool = False
    seq: int | None = None
    instance: str = ""
    launch: str = ""
    delivery_error: dict[str, object] | None = None
    accept_sent: bool | None = None
    attempt_change: str = ""
    started_at: float | None = None
    finished_at: float | None = None
    cpu_user_s: float | None = None
    cpu_sys_s: float | None = None
    max_rss_kib: int | None = None
    cancel_requested_at: float | None = None

    @property
    def spec_digest(self) -> str:
        return hashlib.sha256(self.spec.encode().encode()).hexdigest()

    def receipt(self) -> dict[str, object]:
        return {"id": self.spec.id, "box": self.spec.box, "repo": self.spec.repo,
                "head": self.spec.head, "payload_hash": self.digest, "state": self.state,
                "command_exit": self.command_exit, "detail": self.detail,
                "delivery_error": self.delivery_error, "observation_error": self.observation_error,
                "observed_at": self.observed_at,
                "started_at": self.started_at, "finished_at": self.finished_at,
                "cpu_user_s": self.cpu_user_s, "cpu_sys_s": self.cpu_sys_s,
                "max_rss_kib": self.max_rss_kib,
                "spec_digest": self.spec_digest, "seq": self.seq,
                "instance": self.instance, "launch": self.launch,
                "token": self.token or None, "attempt_change": self.attempt_change,
                "attempts": self.attempts if self.token or self.attempts else None}
