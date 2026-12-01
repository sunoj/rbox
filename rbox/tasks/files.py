# Private durable files, archive hashing and Linux process identities.
# Used by the journal, receiver and worker; all filesystem operations stay under caller-owned roots.
import hashlib
import json
import os
import tempfile
from pathlib import Path

from rbox.tasks.model import object_json, text


def startup_detail(error: Exception) -> str:
    number = error.errno if isinstance(error, OSError) else None
    message = os.strerror(number) if number is not None else "startup failed"
    return f"{type(error).__name__}: errno={number}: {message}"


def startup_path(directory: Path, token: str) -> Path:
    return directory / ("startup-" + hashlib.sha256(token.encode()).hexdigest() + ".json")


def pending_startup(directory: Path, token: str) -> tuple[str, bool]:
    path = startup_path(directory, token)
    if not path.exists():
        return "", False
    with path.open("rb") as stream:
        raw = object_json(stream.read(4096))
    detail = text(raw, "detail")
    if raw.get("token") != token or not detail or len(detail) > 300 or \
            any(ord(character) < 32 or ord(character) == 127 for character in detail) or \
            type(raw.get("logged")) is not bool:
        raise ValueError("Invalid pending startup detail")
    return detail, raw["logged"] is True


def record_startup(directory: Path, token: str, detail: str) -> str:
    previous, _ = pending_startup(directory, token)
    if previous:
        return previous
    clean = "".join(character if character.isprintable() else " " for character in detail)[:300]
    durable_write(startup_path(directory, token), json.dumps(
        {"token": token, "detail": clean, "logged": False}).encode())
    return clean


def log_startup(directory: Path, token: str) -> None:
    detail, logged = pending_startup(directory, token)
    if not detail or logged:
        return
    with (directory / "log").open("ab") as log:
        log.write((detail + "\n").encode())
        log.flush()
        os.fsync(log.fileno())
    flush_directory(directory)
    durable_write(startup_path(directory, token), json.dumps(
        {"token": token, "detail": detail, "logged": True}).encode())


def private_directory(path: Path) -> Path:
    if path.is_symlink():
        raise ValueError("Task storage must not be a symlink")
    missing: list[Path] = []
    ancestor = path
    while not ancestor.exists():
        if ancestor.is_symlink():
            raise ValueError("Task storage must not be a symlink")
        missing.append(ancestor)
        ancestor = ancestor.parent
    for directory in reversed(missing):
        directory.mkdir(exist_ok=True, mode=0o700)
        flush_directory(directory.parent)
    return path


def flush_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def durable_write(path: Path, data: bytes) -> None:
    private_directory(path.parent)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        flush_directory(path.parent)
    finally:
        Path(temporary).unlink(missing_ok=True)


def payload_file(directory: Path) -> Path:
    plain = directory / "payload.tar"
    return plain if plain.exists() else directory / "payload.tar.gz"


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def boot_id() -> str:
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def process_start(pid: int) -> str:
    if pid <= 0:
        return ""
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return "" if fields[0] == "Z" else fields[19]
    except (OSError, IndexError):
        return ""


def alive(pid: int, boot: str, start: str) -> bool:
    return bool(start) and boot == boot_id() and process_start(pid) == start
