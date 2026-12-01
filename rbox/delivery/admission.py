# Durable publication of verified, extracted task objects.
# Inlined by the client receiver; uses only primitives available in older frozen task runtimes.
import base64
import hashlib
import json
import sqlite3
import time
from contextlib import closing, contextmanager
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from rbox.tasks.model import Spec

if __name__ != "__main__":
    from rbox.delivery.markers import LAUNCH_PATH, store_markers
    from rbox.delivery.bases import retain_base
    from rbox.delivery.reconstruct import delta_request


def spec_digest(encoded: str) -> str:
    values = json.loads(encoded)
    values.setdefault("cache_ttl", 86400)
    canonical = json.dumps(values, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(canonical).hexdigest()


def effective_spec(staging: Path, overlay: str) -> "Spec":
    from rbox.tasks.files import durable_write
    from rbox.tasks.model import Spec, object_json
    original = Spec.decode((staging / "spec.json").read_bytes())
    if not overlay:
        return original
    raw = object_json(base64.b64decode(overlay, validate=True))
    encoded_spec = raw.get("spec")
    if not isinstance(encoded_spec, str):
        raise ValueError("Invalid rebound specification")
    spec = Spec.decode(encoded_spec)
    if hashlib.sha256(spec.encode().encode()).hexdigest() != raw.get("spec_digest"):
        raise ValueError("Task specification digest mismatch")
    before, after = json.loads(original.encode()), json.loads(spec.encode())
    for field in ("box", "user", "stamp", "min_free_kib", "target_cap_bytes"):
        before.pop(field)
        after.pop(field)
    if before != after:
        raise ValueError("Rebinding changed frozen task inputs")
    components = raw.get("components")
    if not isinstance(components, dict) or not all(isinstance(k, str) and isinstance(v, str)
                                                 for k, v in components.items()):
        raise ValueError("Invalid rebound environment components")
    encoded = json.dumps(components, sort_keys=True, separators=(",", ":")).encode()
    if hashlib.sha256(encoded).hexdigest() != spec.stamp:
        raise ValueError("Rebound environment stamp mismatch")
    durable_write(staging / "spec.json", spec.encode().encode())
    durable_write(staging / "runtime/stamp-components.json", encoded)
    return spec


def check_stamp(expected: str, wanted: dict[str, str], home: Path, box: str) -> None:
    try:
        from rbox.stamps.diagnostic import check
    except ImportError:
        try:
            actual = (home / ".rbox/stamp").read_text().strip()
        except FileNotFoundError:
            actual = ""
        if actual != expected:
            raise ValueError(f"expected stamp {expected[:12]}, actual {actual[:12] or 'missing'}; "
                             f"run `rbox ensure {box}` explicitly") from None
        return
    try:
        check(expected, wanted, home)
    except ValueError as error:
        raise ValueError(f"{error}; run `rbox ensure {box}` explicitly") from None


def publish(root: Path, staging: Path, spec: "Spec", expected: str, generation: str,
            launch_path: Path = LAUNCH_PATH) -> dict[str, object]:
    with acceptance_guard() as boundary:
        from rbox.tasks.files import durable_write, flush_directory
        from rbox.tasks.store import Store
        boundary[0] = True
        database = Store(root / "tasks.sqlite")
        destination = root / "objects" / spec.id
        with database.transaction() as connection:
            row = connection.execute("SELECT * FROM tasks WHERE id=?", (spec.id,)).fetchone()
            if row is not None:
                boundary[0] = True
                record = database.decode(row)
                if record.digest != expected or record.spec != spec:
                    raise ValueError("Task id conflicts with an existing submission")
                return {**record.receipt(), "seq": row["seq"], "attempts": getattr(record, "attempts", None),
                        "token": getattr(record, "token", None),
                        **store_markers(database.path, launch_path)}
            boundary[0] = destination.exists()
            if connection.execute("SELECT count(*) FROM tasks WHERE state IN "
                                  "('QUEUED','PREPARING','STARTING','RUNNING')").fetchone()[0] >= 100:
                raise ValueError("Remote task queue is full")
            if destination.exists():
                if (destination / "digest").read_text() != expected or \
                        (destination / "spec.json").read_text() != spec.encode():
                    raise ValueError("Uncommitted task object conflicts with submission")
            else:
                retain_base(root, staging / "payload.tar.gz", spec.repo, expected)
                (staging / "payload.tar.gz").unlink()
                durable_write(staging / "digest", expected.encode())
                boundary[0] = True
                staging.rename(destination)
                flush_directory(destination)
                flush_directory(destination.parent)
            connection.execute("INSERT INTO tasks(id,spec,digest,state,generation,submitted_at) "
                               "VALUES(?,?,?,?,?,?)",
                               (spec.id, spec.encode(), expected, "QUEUED", generation, time.time()))
            seq = connection.execute("SELECT seq FROM tasks WHERE id=?", (spec.id,)).fetchone()[0]
        record = database.get(spec.id)
        return {**record.receipt(), "seq": seq, "attempts": getattr(record, "attempts", None),
                "token": getattr(record, "token", None), **store_markers(database.path, launch_path)}


def inspection(root: Path, key: str, expected: str, seq: int | None,
               launch_path: Path) -> tuple[sqlite3.Row | None, dict[str, object]]:
    database = root / "tasks.sqlite"
    result = {"id": key, "seq": seq, "rollback_prone": launch_path.exists(),
              **store_markers(database, launch_path, read_only=True)}
    row = None
    if database.is_file():
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro",
                                     uri=True, timeout=30)) as connection:
            connection.row_factory = sqlite3.Row
            row = connection.execute("SELECT * FROM tasks WHERE id=?", (key,)).fetchone()
            owner = connection.execute("SELECT id FROM tasks WHERE seq=?", (seq,)).fetchone()
            result["seq_owner"] = owner["id"] if owner is not None else ""
            if row is not None and row["state"] == "QUEUED":
                result.update(queue_detail(connection, row))
    if row is not None and row["digest"] != expected:
        raise ValueError("Task id conflicts with an existing submission")
    if row is None or not (root / "objects" / key / "runtime").is_dir():
        result["state"] = "MISSING"
        result.setdefault("seq_owner", "")
        return None, result
    result["seq"] = row["seq"]
    result.update({name: row[name] for name in ("token", "attempts") if name in row.keys()})
    result.update(output_detail(root, row, result))
    return row, result


def output_detail(root: Path, row: "sqlite3.Row", receipt: dict[str, object]) -> dict[str, object]:
    declarations = json.loads(row["spec"]).get("outputs", [])
    if not declarations or row["state"] not in ("SUCCEEDED", "FAILED"):
        return {}
    try:
        with (root / "objects" / row["id"] / "outputs/manifest.json").open("rb") as stream:
            data = stream.read(128 * 1024 + 1)
        if len(data) > 128 * 1024:
            return {}
        raw = json.loads(data)
        expected = {"version": 1, "id": row["id"], "payload_hash": row["digest"],
                    "spec_digest": spec_digest(row["spec"]),
                    **{key: receipt.get(key) for key in ("token", "instance", "launch")}}
        if not isinstance(raw, dict) or any(raw.get(k) != v for k, v in expected.items()):
            return {}
        entries = raw.get("outputs")
        if (not isinstance(entries, list) or len(entries) != len(declarations)
                or any(not isinstance(entry, dict) or entry.get("declaration") != declaration
                       for entry, declaration in zip(entries, declarations))):
            return {}
        return {"missing_outputs": [entry["declaration"] for entry in entries
                                    if entry.get("type") == "missing"]}
    except (OSError, ValueError):
        return {}


def queue_detail(connection: "sqlite3.Connection", row: "sqlite3.Row") -> dict[str, object]:
    ahead = []
    for other in connection.execute("SELECT * FROM tasks WHERE state IN ('PREPARING','STARTING','RUNNING') "
                                    "OR (state='QUEUED' AND seq < ?) ORDER BY seq", (row["seq"],)):
        spec = json.loads(other["spec"])
        started = other["submitted_at"] if "submitted_at" in other.keys() else None
        ahead.append({"id": other["id"], "repo": spec["repo"], "state": other["state"],
                      "age_s": int(max(0, time.time() - started)) if started is not None else None})
    return {"queue_position": 1 + len(ahead), "ahead": ahead}


@contextmanager
def acceptance_guard() -> Iterator[list[bool]]:
    boundary = [False]
    try:
        yield boundary
    except sqlite3.OperationalError as error:
        raise RuntimeError(f"Task journal unavailable: {error}") from None
    except (ValueError, OSError, RuntimeError) as error:
        if not boundary[0]:
            error.accept_refused = True
        raise


def log_chunk(root: Path, key: str, state: str, offset: int) -> dict[str, object]:
    terminal = state in ("SUCCEEDED", "FAILED", "NOT_STARTED", "UNKNOWN", "CANCELLED")
    path = root / "objects" / key / "log"
    try:
        with path.open("rb") as stream:
            size = path.stat().st_size
            stream.seek(offset)
            data = stream.read(65536)
        if size < offset or (terminal and offset + len(data) != min(size, offset + 65536)):
            return {"log_error": "terminal log is truncated"}
        manifest = path.with_name("result.json")
        if terminal and manifest.is_file():
            expected = json.loads(manifest.read_bytes())
            if expected.get("log_size") != size:
                return {"log_error": "terminal log is truncated"}
        return {"log": base64.b64encode(data).decode(), "offset": offset,
                "next_offset": offset + len(data), "log_size": size}
    except OSError:
        if terminal:
            return {"log_error": "terminal log is missing or unreadable"}
        return {"log": "", "offset": offset, "next_offset": offset}
