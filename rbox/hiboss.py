# Optional box-node configuration, private transport payload and environment hashes.
# Exports Settings, parse, environment, payload; uses stdlib and the shared secret reader.
import hashlib
import hmac
import io
import json
import tarfile
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from rbox.tailscale.credentials import secret_file

BOOTSTRAP = Path(__file__).resolve().parents[1] / "bootstrap"


@dataclass(frozen=True)
class Settings:
    server: str
    binary: Path


@dataclass(frozen=True)
class Environment:
    files: dict[str, bytes] = field(repr=False)

    def fingerprint(self) -> bytes:
        hashes = {name: hashlib.sha256(data).hexdigest()
                  for name, data in self.files.items() if name != "config.json"}
        if "config.json" in self.files:
            config = json.loads(self.files["config.json"])
            key = config.pop("key").encode()
            key = hashlib.sha256(len(key).to_bytes(8, "big") + key).digest()
            content = json.dumps(config, sort_keys=True, separators=(",", ":")).encode()
            hashes["config.json"] = hmac.new(key, content, hashlib.sha256).hexdigest()
        return json.dumps(hashes, sort_keys=True).encode()


def parse(raw: object) -> Settings:
    if not isinstance(raw, dict):
        raise ValueError("hiboss must be a table")
    server, binary = raw.get("server"), raw.get("binary")
    if not isinstance(server, str) or not isinstance(binary, str) or not binary.strip():
        raise ValueError("hiboss.server and hiboss.binary must be nonempty strings")
    url = urlsplit(server)
    if url.scheme not in ("http", "https") or not url.hostname or url.username or url.password:
        raise ValueError("hiboss.server must be an HTTP(S) URL without credentials")
    return Settings(server, Path(binary).expanduser())


def environment(settings: Settings | None, name: str) -> Environment | None:
    key_path = Path.home() / ".config/rbox/hiboss" / f"{name}.key"
    if settings is None:
        return None
    files = {
        "hiboss": settings.binary.read_bytes(),
        "hiboss-node.py": (BOOTSTRAP / "hiboss-node.py").read_bytes(),
        "hiboss_work.py": (BOOTSTRAP / "hiboss_work.py").read_bytes(),
        "hiboss_definition.py": (BOOTSTRAP / "hiboss_definition.py").read_bytes(),
        "hiboss-install.sh": (BOOTSTRAP / "hiboss-install.sh").read_bytes()}
    if key_path.exists():
        key = secret_file(key_path, "hiboss", exact_mode=True, control_free=True)
        files["config.json"] = json.dumps({"server": settings.server, "key": key}).encode()
    return Environment(files)


def payload(environment: Environment) -> bytes:
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as archive:
        for name, data in environment.files.items():
            entry = tarfile.TarInfo(name)
            entry.size, entry.mode = len(data), 0o600
            archive.addfile(entry, io.BytesIO(data))
    return output.getvalue()
