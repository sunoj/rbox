# Fixed tool registry and validation for per-box environments.
# Exports REGISTRY and parse; uses conservative versions and explicit dependencies.
import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Tool:
    script: str
    dependencies: tuple[str, ...] = ()


REGISTRY: dict[str, Tool] = {
    "rust": Tool("tools/rust.sh"),
    "foundry": Tool("tools/foundry.sh"),
    "node": Tool("tools/node.sh"),
    "playwright": Tool("tools/playwright.sh", ("node",)),
}


def parse(raw: object) -> dict[str, str]:
    if not isinstance(raw, dict):
        raise ValueError("box tools must be a table")
    versions: dict[str, str] = {}
    for name, version in raw.items():
        if not isinstance(name, str) or name not in REGISTRY:
            raise ValueError(f"Unknown tool: {name}")
        if not isinstance(version, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", version):
            raise ValueError(f"Invalid box tools.{name} version")
        if name == "node" and not re.fullmatch(r"[0-9]+(?:\.[0-9]+\.[0-9]+)?", version):
            raise ValueError("Invalid box tools.node version: expected major or exact version")
        # An exact version may be a prerelease (1.64.0-alpha-1790635538000), as a lockfile pins it.
        if name == "playwright" and not re.fullmatch(r"latest|[0-9]+\.[0-9]+\.[0-9]+(?:-[A-Za-z0-9.-]+)?", version):
            raise ValueError("Invalid box tools.playwright version: expected exact version or latest")
        for dependency in REGISTRY[name].dependencies:
            if dependency not in raw:
                raise ValueError(f"Tool {name} requires {dependency} in tools")
        versions[name] = version
    return {name: versions[name] for name in REGISTRY if name in versions}
