# Validate OAuth configuration and read private secrets, including control-free HiBoss keys.
# Exports Credentials, parse and secret_file; depends only on the standard library.
import os
import stat
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class Credentials:
    tailnet: str
    client_id: str
    secret: str = field(repr=False)


def parse(raw: object) -> Credentials:
    if not isinstance(raw, dict):
        raise ValueError("tailscale must be a table")
    values: list[str] = []
    for key in ("tailnet", "oauth_client_id", "oauth_secret_file"):
        value = raw.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"tailscale.{key} must be a nonempty string")
        values.append(value)
    return Credentials(values[0], values[1], secret_file(Path(values[2]).expanduser()))


def secret_file(path: Path, label: str = "tailscale", *, exact_mode: bool = False,
                control_free: bool = False) -> str:
    try:
        with path.open("r", encoding="utf-8", newline="") as stream:
            mode = os.fstat(stream.fileno()).st_mode
            if mode & (stat.S_IRGRP | stat.S_IROTH):
                raise ValueError(f"{label} secret file is group- or world-readable; use chmod 600")
            if exact_mode and stat.S_IMODE(mode) != 0o600:
                raise ValueError(f"{label} secret file must have mode 0600; use chmod 600")
            if not stat.S_ISREG(mode):
                raise ValueError(f"{label} secret file must be a regular file")
            content = stream.read()
    except (OSError, UnicodeError):
        raise ValueError(f"Cannot read {label} secret file") from None
    if control_free:
        key = content.removesuffix("\n")
        if any(unicodedata.category(char) == "Cc" for char in key):
            raise ValueError(f"{label} secret file must not contain NUL or other control characters")
        if not key:
            raise ValueError(f"{label} secret file must contain a nonempty key")
        return key
    lines = content.splitlines()
    if len(lines) != 1 or not lines[0].strip():
        raise ValueError(f"{label} secret file must contain one nonempty line")
    return lines[0].strip()
