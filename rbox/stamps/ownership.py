# Writer identity checks and lock-time fencing for automatic stamp restoration.
# Runs standalone on a box with stdlib only; client identity is supplied by the caller.
import json
import sys
from pathlib import Path

FIELDS = ("host", "user", "config_hash", "revision")


def decode(raw: bytes) -> dict[str, object]:
    try:
        value = json.loads(raw.split(b"\n", 1)[0])
        return value if isinstance(value, dict) else {}
    except (ValueError, UnicodeError):
        return {}


def owned(writer: dict[str, object] | None, client: dict[str, object], actual: str) -> bool:
    return bool(writer is not None and actual and writer.get("stamp") == actual and all(
        isinstance(client.get(field), str) and bool(client[field])
        and writer.get(field) == client[field] for field in FIELDS))


def check(home: Path, expected: str, accepted: str, client: dict[str, object],
          reset: bool) -> None:
    root = home / ".rbox"
    actual = (root / "stamp").read_text().strip() if (root / "stamp").exists() else ""
    path = root / "stamp-writer.json"
    writer = decode(path.read_bytes()) if path.exists() or path.is_symlink() else None
    if reset:
        if writer is None or owned(writer, client, actual):
            return
    elif actual == expected or (actual == accepted and owned(writer, client, actual)):
        return
    raise ValueError("Foreign stamp writer changed while waiting for the box lock")


if __name__ == "__main__":
    try:
        check(Path.home(), sys.argv[1], sys.argv[2], json.loads(sys.argv[3]),
              sys.argv[4] == "1")
    except (OSError, ValueError) as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(1)
