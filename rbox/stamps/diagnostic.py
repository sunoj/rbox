# Secret-free component comparison for local callers and frozen remote runtimes.
# Exports difference, mismatch and guard_script; runs standalone via streamed Python stdin.
import json
import re
import shlex
import sys
from pathlib import Path

NAMES = frozenset(("bootstrap", "packages", "tools", "user", "reclamation", "hiboss"))


def difference(raw: bytes, wanted: dict[str, str]) -> str:
    try:
        values = json.loads(raw)
        if not isinstance(values, dict) or not values:
            return ""
        if any(name not in NAMES or
               not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{12}", value)
               for name, value in values.items()):
            return ""
        changed = sorted(name for name in values.keys() | wanted.keys()
                         if values.get(name) != wanted.get(name))
        return f"; differs: {', '.join(changed)}" if changed else ""
    except (ValueError, UnicodeError):
        return ""


def mismatch(actual: str, expected: str, raw: bytes, wanted: dict[str, str]) -> str:
    return (f"expected stamp {expected[:12]}, actual {actual[:12] or 'missing'}" +
            difference(raw, wanted))


def check(expected: str, wanted: dict[str, str], home: Path, *, accepted: str | None = None) -> None:
    try:
        actual = (home / ".rbox/stamp").read_text().strip()
    except FileNotFoundError:
        actual = ""
    if actual == expected or actual == accepted:
        return
    try:
        raw = (home / ".rbox/stamp-components.json").read_bytes()
    except OSError:
        raw = b""
    raise ValueError(mismatch(actual, expected, raw, wanted))


def owner_guard(box: str, expected: str, installed: dict[str, str], accepted: str | None) -> str:
    if accepted is None:
        return ""
    return ("if ! " + guard_script(expected, installed, accepted=accepted) +
            "then echo " + shlex.quote(f"Stamp changed while waiting for the box lock; "
                                       f"run `rbox ensure {box}` explicitly") +
            " >&2; exit 1\nfi\n")


def guard_script(expected: str, wanted: dict[str, str], *, accepted: str | None = None) -> str:
    source = Path(__file__).read_text()
    arguments = shlex.join([expected, json.dumps(wanted, sort_keys=True)])
    if accepted is not None:
        arguments += " " + shlex.quote(accepted)
    return f"python3 - {arguments} <<'RBOX_STAMP_CHECK'\n{source}\nRBOX_STAMP_CHECK\n"


if __name__ == "__main__":
    try:
        check(sys.argv[1], json.loads(sys.argv[2]), Path.home(),
              accepted=sys.argv[3] if len(sys.argv) > 3 else None)
    except ValueError as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(1)
