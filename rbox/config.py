# Typed box configuration and XDG path resolution.
# Exports Box, load, load_tailscale, state_dir; uses stdlib and credential validation.
import os
import re
import tomllib
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import NewType, TypedDict

from rbox.after_ensure import parse as parse_after_ensure
from rbox.devin.settings import Session as DevinSession, parse as parse_devin, parse_box as parse_devin_box
from rbox.tools import parse as parse_tools
from rbox.hiboss import Settings as Hiboss, parse as parse_hiboss
from rbox.tailscale.credentials import Credentials, parse as parse_credentials
from rbox.wake import Wake, parse as parse_wake

BoxName = NewType("BoxName", str)
DEFAULT_TARGET_CAP_GIB = 60
DEFAULT_CACHE_TTL = 86400


def parse_cache_ttl(value: object) -> int:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]+[dh]", value):
        raise ValueError("cache TTL must be <N>d or <N>h with N >= 0")
    return int(value[:-1]) * (86400 if value[-1] == "d" else 3600)


@dataclass(frozen=True)
class Scheduling:
    wait_budget: int = 1200
    min_free_gib: int = 10
    preferred: dict[str, str] = field(default_factory=dict)
    target_cap_gib: int = DEFAULT_TARGET_CAP_GIB
    target_caps: dict[str, int] = field(default_factory=dict)
    cache_ttl: int = DEFAULT_CACHE_TTL

    def target_cap_for(self, repo: str) -> int:
        return self.target_caps.get(repo, self.target_cap_gib)


def repo_name(value: str) -> str:
    name = Path(value).expanduser().resolve().name if value in (".", "..") else Path(value).name
    if not name or name in (".", "..") or re.search(r"[\x00-\x1f\x7f]", name):
        raise ValueError("Invalid repository name")
    return name


def parse_scheduling(raw: object, names: set[str]) -> Scheduling:
    if not isinstance(raw, dict):
        raise ValueError("scheduling must be a table")
    wait, disk = raw.get("wait_budget", 1200), raw.get("min_free_gib", 10)
    if type(wait) is not int or wait < 0:
        raise ValueError("scheduling.wait_budget must be a nonnegative integer")
    if type(disk) is not int or disk < 0:
        raise ValueError("scheduling.min_free_gib must be a nonnegative integer")
    cap = raw.get("target_cap_gib", DEFAULT_TARGET_CAP_GIB)
    if type(cap) is not int or cap <= 0:
        raise ValueError("scheduling.target_cap_gib must be a positive integer")
    preferred = raw.get("preferred", {})
    if not isinstance(preferred, dict):
        raise ValueError("scheduling.preferred must map repositories to box names")
    for repo, box in preferred.items():
        if (not isinstance(repo, str) or repo_name(repo) != repo
                or not isinstance(box, str) or box not in names):
            raise ValueError("Invalid scheduling.preferred repository or box")
    overrides = raw.get("target_caps", {})
    if not isinstance(overrides, dict):
        raise ValueError("scheduling.target_caps must map repositories to positive integer GiB caps")
    for repo, value in overrides.items():
        if not isinstance(repo, str) or repo_name(repo) != repo or type(value) is not int or value <= 0:
            raise ValueError("Invalid scheduling.target_caps repository or cap")
    return Scheduling(wait, disk, dict(preferred), cap, dict(overrides),
                      parse_cache_ttl(raw.get("cache_ttl", "1d")))


@dataclass(frozen=True)
class Box:
    name: BoxName
    user: str = "builder"
    jobs: int = 4
    tools: dict[str, str] = field(default_factory=dict)
    packages: tuple[str, ...] = ()
    admin: str = "root"
    priority: int = 0
    scheduling: Scheduling = field(default_factory=Scheduling)
    hiboss: Hiboss | None = None
    after_ensure: tuple[str, ...] = ()
    min_free_gib: int | None = None
    slots: int = 1
    wake: Wake | None = None
    devin: DevinSession | None = None
    via: str = "tailscale"
    machine: str = ""
    trust: str = "full"
    repos: tuple[str, ...] = ()
    env_allow: tuple[str, ...] = ()
    distro: str = "debian"
    # "follow" accepts a live SSH host key that differs from the tailnet's advertisement (a box
    # whose provider regenerates host keys on upgrade); "pinned" refuses it.
    host_key: str = "pinned"
    repo_slots: int = 1
    exclude_repos: tuple[str, ...] = ()
    gpu: str = ""

    def require_repo(self, repo: str | None) -> None:
        if repo is not None and repo in self.exclude_repos:
            raise ValueError(f"{self.name} excludes repository {repo}")

    @property
    def accelerator(self) -> tuple[str, ...]:
        return ("--gpu", self.gpu) if self.gpu else ()

    @property
    def non_tailnet(self) -> bool:
        return self.via in ("instabox", "simular", "colab")

    @property
    def base_script(self) -> str:
        return "base-arch.sh" if self.distro == "arch" else "base.sh"

    @property
    def free_floor_gib(self) -> int:
        return self.scheduling.min_free_gib if self.min_free_gib is None else self.min_free_gib


def config_path() -> Path:
    base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return Path(os.environ.get("RBOX_CONFIG") or base / "rbox/boxes.toml")


def state_dir() -> Path:
    base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    return base / "rbox"


def parse_box(raw: object) -> Box:
    if not isinstance(raw, dict):
        raise ValueError("Each box must be a table")
    for key in ("role", "rust", "foundry"):
        if key in raw:
            raise ValueError(f"box {key} moved into tools; remove {key}")
    values: dict[str, str] = {}
    for key, default in (("name", ""), ("user", "builder"), ("admin", "root")):
        value = raw.get(key, default)
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", value):
            raise ValueError(f"Invalid box {key}")
        values[key] = value
    if values["user"] == "root":
        raise ValueError("user must be a dedicated non-root build user")
    jobs = raw.get("jobs", 4)
    slots = raw.get("slots", 1)
    if type(slots) is not int or slots < 1:
        raise ValueError("slots must be a positive integer")
    repo_slots = raw.get("repo_slots", 1)
    if type(repo_slots) is not int or not 1 <= repo_slots <= slots:
        raise ValueError("repo_slots must be a positive integer no greater than slots")
    priority = raw.get("priority", 0)
    if type(priority) is not int:
        raise ValueError("priority must be an integer")
    packages = raw.get("packages", [])
    if type(jobs) is not int or jobs < 1:
        raise ValueError("jobs must be a positive integer")
    if not isinstance(packages, list) or not all(
        isinstance(p, str) and re.fullmatch(r"[a-z0-9][a-z0-9+.:~-]*", p)
        for p in packages
    ):
        raise ValueError("packages must contain package names")
    distro = raw.get("distro", "debian")
    if not isinstance(distro, str) or distro not in ("debian", "arch"):
        raise ValueError("box distro must be debian or arch")
    tools = parse_tools(raw.get("tools", {}))
    if distro == "arch" and "playwright" in tools:
        raise ValueError("playwright is not supported with distro = arch")
    access = parse_access(raw)
    if "devin" in raw and "wake" in raw:
        raise ValueError("a box takes devin or wake, not both")
    devin = parse_devin_box(raw["devin"], access["via"]) if "devin" in raw else None
    hook = parse_after_ensure(raw["after_ensure"]) if "after_ensure" in raw else ()
    disk = raw.get("min_free_gib")
    if "min_free_gib" in raw and (type(disk) is not int or disk < 0):
        raise ValueError("box min_free_gib must be a nonnegative integer")
    return Box(name=BoxName(values["name"]), user=values["user"], jobs=jobs, repo_slots=repo_slots,
               tools=tools, packages=tuple(packages), distro=distro,
               host_key=parse_host_key(raw.get("host_key", "pinned"), access["via"]),
               admin=values["admin"], priority=priority, after_ensure=hook, min_free_gib=disk, slots=slots,
               wake=parse_wake(raw["wake"]) if "wake" in raw else None, devin=devin, **access)


def parse_host_key(value: object, via: str) -> str:
    if not isinstance(value, str) or value not in ("pinned", "follow"):
        raise ValueError("box host_key must be pinned or follow")
    if value == "follow" and via != "tailscale":
        raise ValueError("host_key = follow needs via = tailscale")
    return value


COLAB_GPUS = ("T4", "L4", "G4", "A100", "H100")


class Access(TypedDict):
    via: str
    machine: str
    gpu: str
    trust: str
    repos: tuple[str, ...]
    exclude_repos: tuple[str, ...]
    env_allow: tuple[str, ...]


def parse_access(raw: dict[str, object]) -> Access:
    via, trust = raw.get("via", "tailscale"), raw.get("trust", "full")
    machine, gpu = raw.get("machine", ""), raw.get("gpu", "")
    if gpu and (via != "colab" or gpu not in COLAB_GPUS):
        raise ValueError(f"gpu is a colab accelerator: {', '.join(COLAB_GPUS)}")
    if (not isinstance(via, str) or not isinstance(trust, str)
            or via not in ("tailscale", "instabox", "simular", "colab") or trust not in ("full", "low")):
        raise ValueError("Invalid box via or trust")
    if not isinstance(machine, str) or (via in ("instabox", "simular") and not machine):
        raise ValueError(f"{via} requires machine")
    if via in ("instabox", "simular") and trust != "low":
        raise ValueError(f"{via} requires trust = low")
    if via == "colab":
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", machine):
            raise ValueError("Invalid colab machine name")
        if "wake" in raw:
            raise ValueError("colab rejects wake")
    if via == "simular":
        if not re.fullmatch(r"cb-[0-9a-f]{12}", machine):
            raise ValueError("Invalid simular machine ID")
        if raw.get("user", "builder") in ("user", "root"):
            raise ValueError("simular requires a dedicated build user other than user or root")
    lists: dict[str, tuple[str, ...]] = {}
    for key in ("repos", "exclude_repos", "env_allow"):
        value = raw.get(key, [])
        if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
            raise ValueError(f"{key} must contain nonempty names")
        lists[key] = tuple(value)
    if any(repo_name(name) != name for name in lists["exclude_repos"]):
        raise ValueError("exclude_repos must contain repository names")
    if overlap := sorted(set(lists["repos"]).intersection(lists["exclude_repos"])):
        raise ValueError(f"repos and exclude_repos overlap: {', '.join(overlap)}")
    if trust == "low":
        if not lists["repos"]:
            raise ValueError("low-trust boxes require nonempty repos")
        if any(key in raw for key in ("hiboss", "after_ensure", "wake")):
            raise ValueError("low-trust boxes reject hiboss, after_ensure and wake")
    return {"via": via, "machine": machine, "gpu": gpu, "trust": trust,
            "repos": lists["repos"], "exclude_repos": lists["exclude_repos"],
            "env_allow": lists["env_allow"]}


def instabox_path(document: dict[str, object]) -> Path:
    raw = document.get("instabox")
    if not isinstance(raw, dict) or not isinstance(raw.get("api_key_file"), str) or not raw["api_key_file"]:
        raise ValueError("instabox.api_key_file is required")
    return Path(raw["api_key_file"]).expanduser()


def load_instabox() -> Path:
    with config_path().open("rb") as stream:
        return instabox_path(tomllib.load(stream))


def load() -> list[Box]:
    with config_path().open("rb") as stream:
        document = tomllib.load(stream)
    if "tailscale" in document:
        parse_credentials(document["tailscale"])
    if "instabox" in document:
        instabox_path(document)
    if "simular" in document:
        from rbox.simular.settings import parse
        parse(document)
    raw = document.get("box", [])
    if not isinstance(raw, list) or not raw:
        raise ValueError("Config must contain at least one [[box]]")
    boxes = [parse_box(item) for item in raw]
    if len({box.name for box in boxes}) != len(boxes):
        raise ValueError("Duplicate box names")
    scheduling = parse_scheduling(document.get("scheduling", {}), {box.name for box in boxes})
    hiboss = parse_hiboss(document["hiboss"]) if "hiboss" in document else None
    if any(box.via == "instabox" for box in boxes):
        instabox_path(document)
    if "devin" in document or any(box.devin for box in boxes):
        parse_devin(document)
    if any(box.via == "simular" for box in boxes):
        from rbox.simular.settings import parse
        parse(document)
    if "colab" in document or any(box.via == "colab" for box in boxes):
        from rbox.colab.settings import parse
        parse(document)
    return [replace(box, scheduling=scheduling, hiboss=hiboss if box.trust == "full" else None)
            for box in boxes]


def load_tailscale() -> Credentials | None:
    with config_path().open("rb") as stream:
        document = tomllib.load(stream)
    return parse_credentials(document["tailscale"]) if "tailscale" in document else None
