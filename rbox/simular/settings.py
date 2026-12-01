# Local Simular paths and exact-mode API key validation.
# Exports Settings, parse, load, load_key, check_cli; stdlib plus shared secret_file.
import re
import shutil
import tomllib
from dataclasses import dataclass
from pathlib import Path

from rbox.config import config_path
from rbox.tailscale.credentials import secret_file


@dataclass(frozen=True)
class Settings:
    key: Path
    cli: Path


def parse(document: dict[str, object]) -> Settings:
    raw = document.get("simular")
    if not isinstance(raw, dict):
        raise ValueError("simular configuration is required")
    paths: list[Path] = []
    for field in ("api_key_file", "cli"):
        value = raw.get(field)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"simular.{field} is required")
        paths.append(Path(value).expanduser().absolute())
    return Settings(*paths)


def load() -> Settings:
    with config_path().open("rb") as stream:
        return parse(tomllib.load(stream))


def load_key(path: Path) -> str:
    key = secret_file(path.expanduser(), "simular", exact_mode=True)
    if not re.fullmatch(r"cb_[A-Za-z0-9_-]{8,256}", key):
        raise ValueError("simular API key file must contain one cb_ key")
    return key


def check_cli(settings: Settings) -> str:
    if not settings.cli.is_file():
        raise ValueError(f"Simular CLI is missing: {settings.cli}")
    node = shutil.which("node")
    if node is None:
        raise ValueError(f"node is required for Simular CLI: {settings.cli}")
    return node
