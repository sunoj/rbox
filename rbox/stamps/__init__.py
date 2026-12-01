# Installed environment components and stable, version-independent stamp identity.
# Exports components, digest and record_script; hashes shipped bytes and box configuration.
import hashlib
import json
import shlex
from pathlib import Path

from rbox import hiboss, toolchain, tools
from rbox.config import Box


def encoded(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def components(box: Box, bootstrap: Path, node: hiboss.Environment | None) -> dict[str, str]:
    from rbox.clean import timer
    scripts = [box.base_script, "profile-path.py", *(
        tools.REGISTRY[name].script for name in tools.parse(box.tools))]
    shipped = {name: hashlib.sha256(toolchain.bootstrap_bytes(
        box.via, (bootstrap / name).read_bytes())).hexdigest() for name in scripts}
    profile = toolchain.profile_script(box.user, (bootstrap / "profile-path.py").read_bytes())
    shipped["profile"] = hashlib.sha256(toolchain.bootstrap_bytes(box.via, profile)).hexdigest()
    values = {
        "bootstrap": encoded(shipped),
        "packages": encoded(list(box.packages)),
        "tools": encoded(tools.parse(box.tools)),
        "user": encoded(box.user),
        # Preserve the original uncompressed installation bytes as the stamp identity.
        "reclamation": timer.install(box, stamp_bytes=True),
    }
    if box.distro != "debian":
        values["distro"] = encoded(box.distro)
    if box.slots != 1:
        values["slots"] = encoded(box.slots)
    if box.repo_slots != 1:
        values["repo_slots"] = encoded(box.repo_slots)
    if node is not None:
        values["hiboss"] = node.fingerprint()
    return {name: hashlib.sha256(data).hexdigest()[:12] for name, data in values.items()}


def digest(values: dict[str, str]) -> str:
    return hashlib.sha256(encoded(values)).hexdigest()


def record_script(user: str, values: dict[str, str]) -> str:
    content = shlex.quote(encoded(values).decode())
    return f'''printf '%s\\n' {content} > "$HOME/.rbox/stamp-components.json.tmp"
chown {shlex.quote(user)} "$HOME/.rbox/stamp-components.json.tmp"
mv "$HOME/.rbox/stamp-components.json.tmp" "$HOME/.rbox/stamp-components.json"
'''
