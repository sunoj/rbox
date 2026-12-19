# Shared ownership policy for automatic restoration and read-only readiness labels.
# Uses remote writer attribution; never ensures or changes box selection.
import json
import shlex
from pathlib import Path

from rbox.config import Box
from rbox import admin
from rbox.remote import Remote
from rbox.resolver import Peer
from rbox.runner import Result
from rbox.state import State
from rbox.stamps.ownership import decode, owned


def identity(box: Box) -> dict[str, object]:
    from rbox import ensure
    return {"host": ensure.socket.gethostname().split(".", 1)[0],
            "user": ensure.getpass.getuser(), "config_hash": ensure.config_hash(box),
            "revision": ensure.SOURCE_REVISION}


def writer_result(remote: Remote, timeout: float = 60) -> Result:
    home = (f'HOME=$({admin.getent()} passwd {shlex.quote(remote.box.user)} | cut -d: -f6)\n'
            if remote.automatic_ensure else "")
    return remote.execute(home + 'rbox_writer_status=0\n'
                          'if [ ! -e "$HOME/.rbox/stamp-writer.json" ] && '
                          '[ ! -L "$HOME/.rbox/stamp-writer.json" ]; then rbox_writer_status=3\n'
                          'else cat "$HOME/.rbox/stamp-writer.json" 2>/dev/null || true; fi\n'
                          'printf "\\n"\n'
                          'cat "$HOME/.rbox/stamp-components.json" 2>/dev/null || true\n'
                          'exit "$rbox_writer_status"',
                          admin=remote.automatic_ensure, timeout=timeout)


def writer(remote: Remote) -> dict[str, object] | None:
    result = writer_result(remote, timeout=10)
    return None if result.code == 3 else decode(result.stdout) if result.code == 0 else {}


def automatic(state: State, actual: str, expected: str, record: dict[str, object] | None,
              client: dict[str, object]) -> bool:
    if owned(record, client, actual):
        return True
    if state.data.get("reset_pending") is True:
        return record is None
    return actual == expected


def adopts(record: dict[str, object] | None, actual: str, expected: str) -> bool:
    """An attributed writer record naming exactly the expected stamp: that environment is this client's."""
    return (bool(actual) and actual == expected and isinstance(record, dict) and record.get("stamp") == actual
            and all(isinstance(record.get(key), str) and record[key] for key in ("host", "user", "config_hash")))


def adoptable(remote: Remote, actual: str, expected: str) -> bool:
    """A reset box another client brought to this client's exact stamp; never from a cached map."""
    peer = remote.peer
    if (remote.state.data.get("reset_pending") is not True or peer is None or peer.cache_age is not None
            or not actual or actual != expected):
        return False
    record = writer(remote)
    return adopts(record, actual, expected) and not owned(record, identity(remote.box), actual)


def readiness(remote: Remote, actual: str, expected: str) -> str:
    state = remote.state
    reset = state.data.get("reset_pending") is True
    record = writer(remote) if reset or (actual and actual != expected) else {}
    allowed = automatic(state, actual, expected, record, identity(remote.box))
    if reset and (allowed or adopts(record, actual, expected)):
        return "RESET: auto-ensure on next use"
    if actual == expected and not reset:
        return "ok"
    if allowed:
        return "STALE: auto-ensure on next use"
    return f"FOREIGN STAMP: run `rbox ensure {remote.box.name}` explicitly"


def reset_readiness(box: Box, peer: Peer) -> str:
    remote = Remote(box, quiet=True)
    remote.peer = peer
    remote.automatic_ensure = True
    remote.state.persist = False
    remote.state.data["reset_pending"] = True
    home = f'HOME=$({admin.getent()} passwd {shlex.quote(box.user)} | cut -d: -f6)\n'
    try:
        result = remote.execute(home + 'cat "$HOME/.rbox/stamp" 2>/dev/null || true',
                                admin=True, timeout=10).check()
        from rbox.ensure import stamp
        return readiness(remote, result.stdout.decode().strip(), stamp(box))
    except (OSError, ValueError, RuntimeError):
        return f"FOREIGN STAMP: run `rbox ensure {box.name}` explicitly"


def guard(remote: Remote, expected: str, accepted: str) -> str:
    source = Path(__file__).with_name("ownership.py").read_text()
    arguments = shlex.join([expected, accepted, json.dumps(identity(remote.box)),
                            str(int(remote.state.data.get("reset_pending") is True))])
    hint = shlex.quote(f"run `rbox ensure {remote.box.name}` explicitly")
    return (f"if ! python3 - {arguments} <<'RBOX_WRITER_CHECK'\n{source}\nRBOX_WRITER_CHECK\n"
            f"then echo {hint} >&2; exit 1\nfi\n")
