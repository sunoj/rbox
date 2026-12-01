# Standalone chunk receiver, verified acceptance and bounded query endpoints for private task inboxes.
# The client inlines admission helpers; older verified runtimes supply the original task primitives.
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

if __name__ != "__main__":
    from rbox.delivery.capacity import capacity_source, result_capacity, imports
    from rbox.delivery.cancellation import cancel_receipt
    from rbox.idle_read import read_chunk
    from rbox.launcher.environment import proxy_environment
    from rbox.delivery.fence import fence, refusal
    from rbox.delivery.markers import LAUNCH_PATH
    from rbox.observation_state import MEASUREMENTS, state_behind
    from rbox.delivery.admission import (check_stamp, effective_spec, inspection, publish,
                                         spec_digest, delta_request, acceptance_guard, log_chunk)
elif "__file__" in globals() and "inspection" not in globals():
    for helper in ("idle_read", "launcher/environment", "store_identity", "observation_state",
                   "delivery/markers", "delivery/delta",
                   "delivery/bases", "delivery/reconstruct", "delivery/admission", "delivery/fence",
                   "delivery/capacity", "delivery/cancellation"):
        exec((Path(__file__).resolve().parents[1] / f"{helper}.py").read_text())
    CAPACITY_SOURCE = capacity_source()
MAX_PAYLOAD = 512 * 1024 ** 2
MAX_EXPANDED = 2 * 1024 ** 3
CHUNK_SIZE = 4 * 1024 ** 2


def flush_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def receive(path: Path, size: int, expected: str) -> None:
    with path.open("rb") as stream:
        if path.stat().st_size < size:
            raise ValueError("Incomplete task upload")
        digest = hashlib.sha256()
        while chunk := stream.read(CHUNK_SIZE):
            digest.update(chunk)
        if path.stat().st_size != size or digest.hexdigest() != expected:
            path.unlink()
            flush_directory(path.parent)
            raise ValueError("Task upload digest or size mismatch")


@contextmanager
def partial(root: Path, key: str, expected: str, size: int, *,
            retiring: bool = False, boundary: list[bool] | None = None) -> Iterator[Path | dict[str, object]]:
    if size <= 0 or size > MAX_PAYLOAD:
        raise ValueError("Task payload exceeds storage limit")
    validate_root(root, key)
    root.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(root.parent, os.O_RDONLY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_SH)
        existing = inspect(root, key, expected, 0, no_kick=retiring, boundary=boundary)
        if existing["state"] != "MISSING":
            yield existing
            return
        staging = root.parent / f"sync.task-{key}-{expected}"
        if any(path.is_symlink() for path in (staging, staging / "lock", staging / "payload.tar.gz")):
            raise ValueError("Task staging must not be a symlink")
        staging.mkdir(exist_ok=True, mode=0o700)
        with (staging / "lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if not retiring:
                refusal(root, key)
            existing = inspect(root, key, expected, 0, no_kick=retiring, boundary=boundary)
            if existing["state"] != "MISSING":
                yield existing
                return
            package = staging / "payload.tar.gz"
            package.touch(exist_ok=True, mode=0o600)
            if package.stat().st_size > size:
                raise ValueError("Task partial exceeds storage limit")
            os.utime(staging, None)
            flush_directory(staging)
            flush_directory(root.parent)
            yield package
    except FileNotFoundError:
        raise ValueError("Task staging disappeared; retry the original task") from None
    finally:
        os.close(descriptor)


def upload_offset(root: Path, key: str, expected: str, size: int) -> dict[str, object]:
    with partial(root, key, expected, size) as package:
        if isinstance(package, dict):
            return package
        return {"offset": package.stat().st_size}


def append_chunk(root: Path, key: str, expected: str, size: int,
                 offset: int, length: int) -> dict[str, object]:
    if offset < 0 or not 0 < length <= CHUNK_SIZE or offset + length > size:
        raise ValueError("Task chunk exceeds storage limit")
    with partial(root, key, expected, size) as package:
        if isinstance(package, dict):
            return package
        if offset != package.stat().st_size:
            raise ValueError("Task upload offset mismatch")
        data = read_chunk(sys.stdin.fileno(), length)
        with package.open("ab") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.utime(package.parent, None)
        flush_directory(package.parent)
        return {"offset": offset + length}


def unpack(package: Path, destination: Path) -> None:
    total = 0
    with tarfile.open(package, "r:*") as archive:
        for member in archive:
            parts = Path(member.name).parts
            if not member.isfile() or not parts or Path(member.name).is_absolute() or ".." in parts:
                raise ValueError("Unsafe task archive member")
            if parts[0] not in ("runtime", "input", "spec.json", "callback.json"):
                raise ValueError("Unknown task archive member")
            total += member.size
            if total > MAX_EXPANDED:
                raise ValueError("Expanded task exceeds storage limit")
            target = destination / member.name
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            source = archive.extractfile(member)
            if source is None:
                raise ValueError("Missing task archive member")
            with source, target.open("xb") as output:
                shutil.copyfileobj(source, output)
                output.flush()
                os.fsync(output.fileno())
            target.chmod(0o600)
    for directory in sorted(destination.rglob("*"), reverse=True):
        if directory.is_dir():
            flush_directory(directory)


def newest_runtime(root: Path) -> Path | None:
    # Acceptance commits seq only after the immutable runtime has been flushed into place.
    with closing(sqlite3.connect(root / "tasks.sqlite", timeout=30)) as connection:
        for (key,) in connection.execute("SELECT id FROM tasks ORDER BY seq DESC"):
            runtime = root / "objects" / key / "runtime"
            if runtime.is_dir():
                return runtime.resolve()
    return None


def kick(root: Path, runtime: Path) -> None:
    selected = newest_runtime(root)
    if selected is not None:
        launcher = "rbox/launcher/supervisor.py"
        entry = launcher if (selected / launcher).is_file() else "rbox.tasks.worker"
        spawn_service(root / "worker.log", selected, entry)
    if (runtime.parent / "callback.json").is_file():
        spawn_service(root / "result-worker.log", runtime, "rbox.results.sender")


def spawn_service(log: Path, runtime: Path, module: str) -> None:
    environment = {"HOME": str(Path.home()), "PATH": "/usr/local/bin:/usr/bin:/bin",
                   "PYTHONPATH": str(runtime), **proxy_environment()}
    entry = ["-I", str(runtime / module)] if module.endswith(".py") else ["-P", "-m", module, "supervise"]
    with log.open("ab") as stream:
        subprocess.Popen(["nohup", sys.executable, *entry],
                         stdin=subprocess.DEVNULL, stdout=stream, stderr=stream,
                         env=environment, start_new_session=True, close_fds=True)


def accept(root: Path, key: str, expected: str, size: int, generation: str,
           overlay: str = "") -> dict[str, object]:
    with acceptance_guard() as boundary:
        if size <= 0 or size > MAX_PAYLOAD:
            raise ValueError("Task payload exceeds storage limit")
        validate_root(root, key)
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        flush_directory(root.parent)
        objects = root / "objects"
        objects.mkdir(exist_ok=True, mode=0o700)
        flush_directory(root)
        if shutil.disk_usage(root).free < size * 4 + 8 * 1024 ** 2:
            raise ValueError("Insufficient task staging capacity")
        with partial(root, key, expected, size, boundary=boundary) as uploaded, \
                tempfile.TemporaryDirectory(prefix="upload-", dir=root) as temporary:
            if isinstance(uploaded, dict):
                return uploaded
            receive(uploaded, size, expected)
            staging = Path(temporary)
            package = staging / "payload.tar.gz"
            shutil.copyfile(uploaded, package)
            unpack(package, staging)
            imports(staging / "runtime")
            from rbox.tasks.files import boot_id
            spec = effective_spec(staging, overlay)
            if (staging / "callback.json").exists():
                from rbox.results.protocol import Callback
                Callback.read(staging / "callback.json")
            if spec.id != key or generation != boot_id():
                raise ValueError("Task id or box generation mismatch")
            result_capacity(root, spec.min_free_kib * 1024 + 8 * 1024 ** 2,
                            CAPACITY_SOURCE if __name__ == "__main__" else capacity_source())
            components = staging / "runtime/stamp-components.json"
            wanted = json.loads(components.read_bytes()) if components.exists() else {}
            check_stamp(spec.stamp, wanted, root.parent.parent, spec.box)
            boundary[0] = True
            result = publish(root, staging, spec, expected, generation)
            result["spec_digest"] = spec_digest(spec.encode())
            try:
                shutil.rmtree(uploaded.parent)
            except FileNotFoundError:
                pass
            flush_directory(root.parent)
        kick(root, objects / key / "runtime")
        return result


def inspect(root: Path, key: str, expected: str, offset: int, seq: int | None = None,
            launch_path: Path = LAUNCH_PATH, *, observed: str = "LOCAL_PENDING",
            no_kick: bool = False, boundary: list[bool] | None = None) -> dict[str, object]:
    validate_root(root, key)
    runtime = root / "objects" / key / "runtime"
    row, result = inspection(root, key, expected, seq, launch_path)
    if row is None:
        return result
    if boundary is not None:
        boundary[0] = True
    if (not no_kick and not state_behind(observed, row["state"])
            and row["state"] not in ("SUCCEEDED", "FAILED", "NOT_STARTED", "UNKNOWN", "CANCELLED")):
        kick(root, runtime)
    spec = json.loads(row["spec"])
    result.update({name: spec[name] for name in ("id", "box", "repo", "head")})
    result.update(payload_hash=row["digest"], state=row["state"],
                  command_exit=row["command_exit"], detail=row["detail"],
                  spec_digest=spec_digest(row["spec"]))
    result.update({name: row[name] if name in row.keys() else None for name in MEASUREMENTS})
    failure = root / "coordinator-exit.json"
    if failure.exists():
        result["coordinator_exit"] = json.loads(failure.read_bytes())
    result.update(log_chunk(root, key, str(row["state"]), offset))
    return result

def validate_root(root: Path, key: str) -> None:
    paths = (root.parent, root, root / "objects", root / "objects" / key)
    if any(path.is_symlink() for path in paths):
        raise ValueError("Task inbox must not be a symlink")


def main(arguments: list[str]) -> None:
    os.umask(0o077)
    signal.alarm(5400)
    operation, key, expected, *rest = arguments
    if not re.fullmatch(r"[a-f0-9]{32}", key) or not re.fullmatch(r"[a-f0-9]{64}", expected):
        raise ValueError("Invalid task request")
    root = Path.home() / ".rbox/inbox"
    if operation == "accept":
        result = accept(root, key, expected, int(rest[0]), rest[1], rest[2] if len(rest) > 2 else "")
    elif operation == "cancel":
        result = cancel_receipt(root, key, expected, inspect)
    elif operation == "fence":
        result = fence(root, key, expected, int(rest[0]), rest[1])
    elif operation == "offset":
        result = upload_offset(root, key, expected, int(rest[0]))
    elif operation == "chunk":
        result = append_chunk(root, key, expected, *map(int, rest))
    elif operation == "inspect":
        offset = int(rest[0])
        if offset < 0:
            raise ValueError("Invalid task log offset")
        result = inspect(root, key, expected, offset, int(rest[1]) if rest[1] else None,
                         observed=rest[2], no_kick=rest[3] == "no-kick")
    else:
        result = delta_request(operation, root, key, expected, rest)
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (ValueError, OSError, RuntimeError) as error:
        refused = sys.argv[1] in ("accept", "delta-accept") and getattr(error, "accept_refused", False)
        print(json.dumps({"error": str(error), **({"accept_refused": True} if refused else {})}))
        print(str(error), file=sys.stderr)
        raise SystemExit(1)
