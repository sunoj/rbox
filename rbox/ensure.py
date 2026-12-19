# Environment hashing, idempotent bootstrap, and run preconditions.
# Exports stamp, ensure, require; depends on the shared remote transport.
import getpass
import hashlib
import json
import re
import shlex
import socket
import sys
from pathlib import Path
from rbox import __version__, admin, after_ensure, hiboss, reachability, runner, scheduling, toolchain, tools, shell
from rbox.runner import CommandTimeout, REMOTE_TIMEOUT, Result
from rbox.slots.scripts import capacity_write, ensure_probe
from rbox.config import Box, load_tailscale
from rbox.remote import Remote
from rbox import stamps, exec_result, peer_cache
from rbox.stamps.diagnostic import difference, owner_guard, mismatch
from rbox.stamps import policy
from rbox.state import State
from rbox.tailscale import prune as tailscale

BOOTSTRAP = Path(__file__).resolve().parents[1] / "bootstrap"
ENSURE_TIMEOUT = 1800.0
def script(box: Box) -> bytes:
    from rbox.clean import timer
    arguments = shlex.join([box.user, *box.packages])
    content = (f"\n(\nset -- {arguments}\n".encode() +
               toolchain.bootstrap_bytes(box.via, (BOOTSTRAP / box.base_script).read_bytes()) + b"\n)\n")
    for name, version in tools.parse(box.tools).items():
        arguments = shlex.join([box.user, version])
        content += (f"\n(\nset -- {arguments}\n".encode() +
                    toolchain.bootstrap_bytes(box.via, (BOOTSTRAP / tools.REGISTRY[name].script).read_bytes()) + b"\n)\n")
    return content + toolchain.bootstrap_bytes(box.via, toolchain.profile_script(
        box.user, (BOOTSTRAP / "profile-path.py").read_bytes())) + timer.install(box)

def components(box: Box, node: hiboss.Environment | None = None) -> dict[str, str]:
    node = node or hiboss.environment(box.hiboss, box.name)
    return stamps.components(box, BOOTSTRAP, node)

def stamp(box: Box, node: hiboss.Environment | None = None) -> str:
    return stamps.digest(components(box, node))

def config_hash(box: Box) -> str:
    entry = [box.name, box.user, box.jobs, tools.parse(box.tools), list(box.packages),
             box.admin, box.priority, list(box.after_ensure), box.free_floor_gib,
             box.slots, box.scheduling.cache_ttl, box.scheduling.wait_budget, box.scheduling.min_free_gib,
             box.scheduling.preferred, box.scheduling.target_cap_gib, box.scheduling.target_caps,
             [box.hiboss.server, str(box.hiboss.binary)] if box.hiboss else None]
    options = {"repo_slots": (box.repo_slots, 1), "distro": (box.distro, "debian"), "gpu": (box.gpu, "")}
    entry.extend({name: value} for name, (value, default) in options.items() if value != default)
    return hashlib.sha256(json.dumps(entry, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def source_revision() -> str | None:
    root = BOOTSTRAP.parent
    try:
        if (root / ".git").exists():
            result = runner.run(["git", "-C", str(root), "rev-parse", "--verify", "HEAD"])
            if result.code != 0:
                return None
            revision = result.stdout.decode(errors="replace").strip()
        else:
            revision = (root / "REVISION").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError, CommandTimeout):
        return None
    return revision if re.fullmatch(r"[0-9a-f]{40,64}", revision) else None

SOURCE_REVISION = source_revision()


def writer_script(box: Box, expected: str) -> str:
    record = {"stamp": expected, "host": socket.gethostname().split(".", 1)[0],
              "user": getpass.getuser(), "version": __version__,
              "revision": SOURCE_REVISION, "config_hash": config_hash(box)}
    prefix = json.dumps(record, separators=(",", ":"))[:-1] + ',"written_at":"'
    write = f"printf '%s%s%s\\n' {shlex.quote(prefix)} "
    return (write + f'''"$(date -u +%Y-%m-%dT%H:%M:%SZ)" '\"}}' > "$HOME/.rbox/stamp-writer.json.tmp"
chown {shlex.quote(box.user)} "$HOME/.rbox/stamp-writer.json.tmp"
mv "$HOME/.rbox/stamp-writer.json.tmp" "$HOME/.rbox/stamp-writer.json"
''')


def writer_detail(remote: Remote, actual: str, result: Result | None = None) -> str:
    unknown = "writer unknown (no record)"
    try:
        result = policy.writer_result(remote) if result is None else result
        if result.code not in (0, 3):
            return unknown
        writer, _, raw = result.stdout.partition(b"\n")
        detail = difference(raw, components(remote.box))
        unknown += detail
        record = json.loads(writer)
        if not isinstance(record, dict) or record.get("stamp") != actual:
            return unknown
        for key in ("user", "host", "version", "written_at"):
            if not isinstance(record.get(key), str) or not re.fullmatch(r"[A-Za-z0-9_.:+-]+", record[key]):
                return unknown
        if not re.fullmatch(r"[0-9a-f]{64}", record["config_hash"]):
            return unknown
        revision = record.get("revision")
        if revision is not None and not re.fullmatch(r"[0-9a-f]{40,64}", revision):
            return unknown
        return (f"stamp {actual[:12]} written by {record['user']}@{record['host']} "
                f"rbox {record['version']} ({revision or 'unknown'}) at {record['written_at']}, "
                f"config {record['config_hash'][:12]}{detail}")
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, UnicodeError):
        return unknown


def require(remote: Remote) -> str:
    expected = stamp(remote.box)
    actual = remote.execute('cat "$HOME/.rbox/stamp" 2>/dev/null || true').check()
    value = actual.stdout.decode().strip()
    remote.state = State(remote.box.name)
    if remote.state.data.get("reset_pending") is True or value != expected:
        with exec_result.reason_on_error("stamp_mismatch"):
            check_stamp_owner(remote, value, expected)
        print(f"rbox: {remote.box.name}: expected stamp {expected[:12]}, actual {value[:12] or 'missing'}; "
              "rbox/bootstrap changed since last ensure", file=sys.stderr)
        if value != expected:
            print(writer_detail(remote, value), file=sys.stderr)
        remote.heal()
        actual = remote.execute('cat "$HOME/.rbox/stamp" 2>/dev/null || true').check()
        value = actual.stdout.decode().strip()
        if value != expected:
            exec_result.mark("not_started", "stamp_mismatch")
            raise RuntimeError("Environment stamp does not match after ensure; " +
                               mismatch(value, expected, b"", {}) + "\n" + writer_detail(remote, value))
    return expected


def check_stamp_owner(remote: Remote, actual: str, expected: str) -> None:
    if actual == expected and remote.state.data.get("reset_pending") is not True:
        return
    result = policy.writer_result(remote)
    record = None if result.code == 3 else policy.decode(result.stdout) if result.code == 0 else {}
    if policy.automatic(remote.state, actual, expected, record, policy.identity(remote.box)):
        return
    raise RuntimeError(
        f"{remote.box.name}: expected stamp {expected[:12]}, actual {actual[:12] or 'missing'}; "
        "box was ensured by a different rbox/hiboss configuration; "
        f"run `rbox ensure {remote.box.name}` explicitly\n{writer_detail(remote, actual, result)}")


def check_completion(result: Result) -> None:
    output = (result.stdout + result.stderr).decode(errors="replace")
    if result.code or "ensure complete" not in result.stdout.decode(errors="replace").splitlines():
        tail = "\n".join(output.splitlines()[-20:])
        hint = ("\nLikely cause: apt lock contention (DPkg::Lock::Timeout)."
                if "apt" in tail.lower() else
                "\nPacman lock contention: wait for the active package manager, then retry ensure."
                if "db.lck" in tail else "")
        raise RuntimeError(f"ensure failed: exit code {result.code}; "
                           f"completion not confirmed\n{tail}{hint}")


def execute(remote: Remote, command: str, *, data: bytes | None = None,
            timeout: float = REMOTE_TIMEOUT) -> Result:
    try:
        return remote.execute(command, data=data, timeout=timeout, admin=True)
    except CommandTimeout as error:
        print(str(error), file=sys.stderr)
        return error.result


def raise_if_lock_timeout(result: Result, timeout: float) -> None:
    from rbox.jobs import LockTimeout, check_lock
    # Bootstrap runs with 2>&1, so the lock message may be on stdout.
    merged = Result(result.code, result.stdout, result.stderr + result.stdout)
    try:
        check_lock(merged, timeout)
    except LockTimeout:
        raise
    except RuntimeError:
        return


def ensure(remote: Remote, force: bool = False, lock_timeout: float | None = None) -> int:
    from rbox.jobs import LOCK_TIMEOUT, lock_script
    lock_timeout = LOCK_TIMEOUT if lock_timeout is None else lock_timeout
    lock_script(lock_timeout)
    node = hiboss.environment(remote.box.hiboss, remote.box.name)
    expected = stamp(remote.box, node)
    if remote.box.via == "colab":
        from rbox.colab import session
        with session.locked(remote.box.name) as home:
            session.invoke(home, ["sessions"])
            if not session.endpoint(home, remote.box.machine):
                session.allocate(home, remote.box)
    sample = reachability.probe(remote, ensure_probe(remote.box, expected, force),
                                timeout=REMOTE_TIMEOUT + lock_timeout, admin=True)
    raise_if_lock_timeout(sample.result, lock_timeout)
    value = sample.check().stdout.decode().strip()
    print(f"{remote.box.name}: reachability ok (probe age {sample.age_s:.1f}s)")
    if remote.automatic_ensure:
        remote.check_automatic()
    remote.state = State(remote.box.name)
    # Adopting another client's identical environment after a reset writes nothing to the box.
    adopted = remote.automatic_ensure and policy.adoptable(remote, value, expected)
    if remote.automatic_ensure and not adopted:
        check_stamp_owner(remote, value, expected)
    force = force or (remote.state.data.get("reset_pending") is True and not adopted)
    if peer_cache.ensure_noop(remote, not force and value == expected):
        return 0
    if not force and value == expected:
        print(f"{remote.box.name}: already ensured (no-op)")
    else:
        wrapper = bootstrap(remote.box, expected, force, node=node is not None,
                            lock_timeout=lock_timeout, installed=components(remote.box, node), accepted=value,
                            writer_guard=policy.guard(remote, expected, value) if remote.automatic_ensure else "")
        command, data = (shell.framed(wrapper) if node else ("bash -s", wrapper))
        if node:
            data += hiboss.payload(node)
        result = execute(remote, command + " 2>&1", data=data, timeout=ENSURE_TIMEOUT + lock_timeout)
        raise_if_lock_timeout(result, lock_timeout)
        print(result.stdout.decode(errors="replace"), end="")
        check_completion(result)
    remote.state.ensured(expected)
    prune_after_ensure(remote)
    run_after_ensure(remote)
    return 0


def run_after_ensure(remote: Remote) -> None:
    # The Tailscale node name, not the config prefix: a re-registered box becomes `<name>-1`.
    node = remote.peer.hostname if remote.peer is not None else remote.box.name
    after_ensure.run_hook(remote.box.name, remote.box.after_ensure, node)


def prune_after_ensure(remote: Remote) -> None:
    try:
        if remote.box.non_tailnet or load_tailscale() is None:
            return
        peers = [remote.peer] if remote.peer is not None else None
        result = (tailscale.prune([remote.box], automatic=True) if remote.automatic_ensure
                  else tailscale.prune([remote.box], peers=peers))
        if result:
            raise RuntimeError("Tailscale cleanup failed")
    except (OSError, ValueError, RuntimeError) as error:
        print(f"rbox: warning: {remote.box.name} prune failed: {error}", file=sys.stderr)


def bootstrap(box: Box, expected: str, force: bool, *, node: bool = False,
              lock_timeout: float | None = None, installed: dict[str, str] | None = None,
              accepted: str | None = None, writer_guard: str = "") -> bytes:
    from rbox.clean import timer
    from rbox.jobs import LOCK_TIMEOUT, lock_script
    lock_timeout = LOCK_TIMEOUT if lock_timeout is None else lock_timeout
    user = shlex.quote(box.user)
    installed = components(box) if installed is None else installed
    guard = owner_guard(box.name, expected, installed, accepted if not force else None)
    create_home = f"-d /home/{user} " if box.via in ("simular", "colab") else ""
    install_node = ('user=' + user + '\nbox_name=' + shlex.quote(box.name) +
                    '\n. "$HIBOSS_PAYLOAD/hiboss-install.sh"') if node else ''
    wrapper = f'''export PATH={admin.system_path()}
set -eu
test "$({admin.root_check()})" = 0 || {{ echo 'Bootstrap admin must be root' >&2; exit 1; }}
id -u {user} >/dev/null 2>&1 || useradd -m -s /bin/bash {create_home}{user}
test "$(id -u {user})" != 0 || {{ echo 'Build user must be non-root' >&2; exit 1; }}
export HOME=$({admin.getent()} passwd {user} | cut -d: -f6)
test -n "$HOME"
{admin.runuser()} -u {user} -- {toolchain.bootstrap_bytes(box.via, b"env -i ").decode()}HOME="$HOME" USER={user} LOGNAME={user} PATH=/usr/bin:/bin \
    /bin/bash --noprofile --norc -c \
    'cd -- "$HOME"; mkdir -p "$HOME/.rbox"; touch "$HOME/.rbox/lock"'
exec 9>"$HOME/.rbox/lock"
{scheduling.exclusive(lock_timeout, 'ensure', user=box.user)}
{guard}
{writer_guard}
chown {user} "$HOME/.rbox" "$HOME/.rbox/lock"
{capacity_write(box)}
if [ {'1' if force else '0'} = 0 ] && [ "$(cat "$HOME/.rbox/stamp" 2>/dev/null || true)" = {expected} ]; then
    {timer.probe(box)}
    rbox_release
    echo 'already ensured (no-op)'
    echo 'ensure complete'
    exit 0
fi
rm -f "$HOME/.rbox/stamp"
{node_setup() if node else ''}
'''.encode() + script(box) + f'''
{install_node}
{stamps.record_script(box.user, installed)}
printf '%s\\n' {expected} > "$HOME/.rbox/stamp.tmp"
chown {user} "$HOME/.rbox/stamp.tmp"
mv "$HOME/.rbox/stamp.tmp" "$HOME/.rbox/stamp"
{writer_script(box, expected)}
rbox_release
echo 'ensure complete'
'''.encode()
    # Parse the complete streamed script before locking; the subshell releases the lock before EOF.
    return wrapper if node else b"(\n" + wrapper + b"\n)\n"


def node_setup() -> str:
    return f'''umask 077
HIBOSS_PAYLOAD=$(mktemp -d)
trap 'rm -rf -- "$HIBOSS_PAYLOAD"; rbox_release 2>/dev/null || true' EXIT
command -v timeout >/dev/null || {{ echo 'Payload receive requires coreutils timeout' >&2; exit 1; }}
timeout {ENSURE_TIMEOUT:g}s tar -xzf - -C "$HIBOSS_PAYLOAD"
'''
