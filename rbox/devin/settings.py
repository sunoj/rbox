# Devin wake configuration: the [devin] table (key file, org) and a box's devin = {...} entry.
# Exports Session, Settings, parse_box, parse, load and load_key; reads the key at use time only.
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

from rbox.tailscale.credentials import secret_file


@dataclass(frozen=True)
class Session:
    session: str
    awake_hours: int = 2


@dataclass(frozen=True)
class Settings:
    key: Path
    org: str


def parse_box(raw: object, via: str) -> Session:
    if via != "tailscale":
        raise ValueError("devin requires via = tailscale")
    if not isinstance(raw, dict) or set(raw) - {"session", "awake_hours"}:
        raise ValueError("devin must be a table containing session and optional awake_hours")
    session = raw.get("session")
    if not isinstance(session, str) or not re.fullmatch(r"(devin-)?[0-9a-f]{32}", session):
        raise ValueError("devin.session must be a Devin session ID")
    hours = raw.get("awake_hours", 2)
    if type(hours) is not int or not 1 <= hours <= 12:
        raise ValueError("devin.awake_hours must be an integer from 1 to 12")
    return Session(session.removeprefix("devin-"), hours)


def parse(document: dict[str, object]) -> Settings:
    raw = document.get("devin")
    if not isinstance(raw, dict) or set(raw) - {"api_key_file", "org"}:
        raise ValueError("devin configuration must contain api_key_file and org")
    path, org = raw.get("api_key_file"), raw.get("org")
    if not isinstance(path, str) or not path.strip():
        raise ValueError("devin.api_key_file is required")
    if not isinstance(org, str) or not re.fullmatch(r"org-[0-9a-f]{32}", org):
        raise ValueError("devin.org must be an organization ID (org-...)")
    return Settings(Path(path).expanduser().absolute(), org)


def load() -> Settings:
    from rbox.config import config_path
    with config_path().open("rb") as stream:
        return parse(tomllib.load(stream))


def load_key(path: Path) -> str:
    key = secret_file(path, "devin", exact_mode=True)
    if not re.fullmatch(r"cog_[A-Za-z0-9_-]{8,256}", key):
        raise ValueError("devin API key file must contain one cog_ key")
    return key
