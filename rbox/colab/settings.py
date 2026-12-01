# Colab CLI configuration; authentication remains entirely vendor-owned.
# Exports parse, load and check_cli using stdlib filesystem checks.
import os
import tomllib
from pathlib import Path

from rbox.config import config_path


def parse(document: dict[str, object]) -> Path:
    raw = document.get("colab")
    value = raw.get("cli") if isinstance(raw, dict) else None
    if not isinstance(value, str) or not value.strip():
        raise ValueError("colab.cli is required")
    return Path(value).expanduser().absolute()


def load() -> Path:
    with config_path().open("rb") as stream:
        return parse(tomllib.load(stream))


def check_cli(path: Path) -> Path:
    if not path.is_file() or not os.access(path, os.X_OK):
        raise ValueError(f"Colab CLI is missing or not executable: {path}")
    return path
