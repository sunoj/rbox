# Stream Git checkouts with edits and optional untracked files; retrieve archives.
# Exports sync, fetch and ArchiveError; depends on runner, Remote and stdlib archives.
import gzip
import hashlib
import shlex
import re
import sys
import tarfile
import tempfile
import os
import shutil
import zlib
from pathlib import Path

from rbox import trust, archives, fetching, runner, submodules, scheduling, shell, sync_receive
from rbox.config import Box, repo_name
from rbox.jobs import LOCK_TIMEOUT, LockTimeout, DiskRefused, check_lock, lock_script, remote_path
from rbox.remote import Remote
from rbox.ensure import require
from rbox.stamps.diagnostic import guard_script

SYNC_TIMEOUT = 5400.0


def sync(remote: Remote, local: str, destination: str | None = None, *, full: bool = False,
         untracked: bool = False, lock_timeout: float = LOCK_TIMEOUT,
         command: list[str] | None = None, env: list[str] | None = None) -> str:
    lock_script(lock_timeout)
    remote.lock_timeout = lock_timeout
    directory = Path(local).resolve()
    root = runner.run(["git", "rev-parse", "--show-toplevel"], cwd=directory).check()
    if Path(root.stdout.decode().strip()).resolve() != directory:
        raise ValueError("sync local-dir must be the Git repository root")
    submodules.warn_uninitialized(directory)
    head = runner.run(["git", "rev-parse", "HEAD"], cwd=directory).check().stdout.decode().strip()
    repo = repo_name(str(scheduling.path_repo(directory)))
    trust.admit(remote.box, repo, env or [], untracked)
    destination = destination or default_destination(repo, head, directory)
    targets = runner.run(["git", "ls-files", "--", ":(glob)**/target/**"], cwd=directory).check()
    if targets.stdout:
        raise ValueError("sync does not support tracked target/ files")
    expected = require(remote)
    with tempfile.TemporaryDirectory() as temporary:
        payload = Path(temporary)
        submodules.prepare(remote, directory, destination, payload, full=full)
        prepare_bundle(remote, directory, destination, head, payload, full=full)
        for name, options in (("index.patch", ["--cached"]), ("work.patch", [])):
            runner.pipeline([["git", "diff", "--binary", "--full-index", "--no-ext-diff",
                              "--no-textconv", "--ignore-submodules=all", *options]], cwd=directory,
                            output=payload / name).check()
        runner.pipeline([["git", "diff", "--ignore-submodules=all", "--name-only", "-z", "--diff-filter=A"]],
                        cwd=directory, output=payload / "intent").check()
        runner.pipeline([["git", "diff", "--ignore-submodules=all", "--name-only", "-z", "--diff-filter=D"]],
                        cwd=directory, output=payload / "deleted").check()
        if untracked:
            prepare_untracked(directory, payload)
        send_with_retry(remote, directory, destination, head, payload, lock_timeout, repo=repo, full=full,
                        command=command, env=env, expected=expected)
    return destination


def default_destination(repo: str, head: str, directory: Path) -> str:
    # One checkout per commit and local worktree: two worktrees at one HEAD must not share edits.
    origin = hashlib.sha256(os.fsencode(directory)).hexdigest()[:12]
    return f"~/.rbox/work/{repo}/{head}-{origin}"


def prepare_untracked(directory: Path, payload: Path) -> None:
    result = runner.run(["git", "ls-files", "--others", "--exclude-standard", "-z"],
                        cwd=directory).check()
    names = [os.fsdecode(name) for name in result.stdout.split(b"\0") if name]
    names = [name for name in names if "target" not in Path(name).parts]
    with tarfile.open(payload / "untracked.tar", "w") as archive:
        for name in names:
            path = directory / name
            if not path.is_file() and not path.is_symlink():
                raise ValueError(f"Unsupported untracked file: {name}")
            archive.add(path, arcname=name, recursive=False)
    (payload / "untracked").write_bytes(b"".join(os.fsencode(name) + b"\0" for name in names))


def prepare_bundle(remote: Remote, directory: Path, destination: str, head: str,
                   payload: Path, *, full: bool = False) -> None:
    if remote.box.trust == "low":
        from rbox.tasks.snapshot import bundle
        bundle(directory, payload, head)
        return
    result = remote.execute(
        f"git -C {remote_path(destination)} rev-parse --verify HEAD 2>/dev/null || true").check()
    previous = result.stdout.decode().strip()
    if previous and not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", previous):
        raise RuntimeError("Invalid remote Git HEAD")
    if not full and previous == head:
        return
    if not full and previous and runner.run(
        ["git", "cat-file", "-e", f"{previous}^{{commit}}"], cwd=directory
    ).code == 0:
        if runner.run(["git", "merge-base", "--is-ancestor", "HEAD", previous],
                      cwd=directory).code == 0:
            return
        runner.pipeline([["git", "bundle", "create", "-", f"{previous}..HEAD"]],
                        cwd=directory, output=payload / "checkout.bundle").check()
        return
    if full:
        initial_bundle(directory, payload)
        return
    with tempfile.TemporaryDirectory() as temporary:
        shallow = Path(temporary) / "source"
        runner.run(["git", "clone", "--depth", "1", "--no-checkout", directory.as_uri(),
                    str(shallow)], timeout=SYNC_TIMEOUT).check()
        initial_bundle(shallow, payload)


def initial_bundle(directory: Path, payload: Path) -> None:
    runner.pipeline([["git", "bundle", "create", "-", "HEAD"]], cwd=directory,
                    output=payload / "checkout.bundle").check()
    shallow = runner.run(["git", "rev-parse", "--git-path", "shallow"], cwd=directory).check()
    boundary = directory / shallow.stdout.decode().strip()
    (payload / "shallow").write_bytes(boundary.read_bytes() if boundary.is_file() else b"")


def send_with_retry(remote: Remote, directory: Path, destination: str, head: str, payload: Path,
                    lock_timeout: float, *, repo: str, full: bool,
                    command: list[str] | None = None, env: list[str] | None = None,
                    expected: str | None = None) -> None:
    trust.scan(remote.box, directory, payload, command or [], env or [])
    try:
        send_payload(remote, destination, head, payload, lock_timeout, repo=repo, expected=expected)
        return
    except (LockTimeout, DiskRefused):
        raise
    except RuntimeError as error:
        message = str(error)
        if full:
            raise
        if "Repository lacks these prerequisite commits:" in message:
            reason = "prerequisite commits"
        elif re.search(r"fatal: (?:reference is not a tree: (?:[0-9a-f]{40}|[0-9a-f]{64})|"
                       r"unable to read tree \((?:[0-9a-f]{40}|[0-9a-f]{64})\))(?:\n|$)", message):
            reason = "target commit"
        else:
            raise
    print(f"sync: remote checkout lacks {reason}; retrying once with full bundle", file=sys.stderr)
    if (payload / "sub").exists():
        shutil.rmtree(payload / "sub")
    submodules.prepare(remote, directory, destination, payload, full=True)
    prepare_bundle(remote, directory, destination, head, payload, full=True)
    trust.scan(remote.box, directory, payload, command or [], env or [])
    send_payload(remote, destination, head, payload, lock_timeout, repo=repo, expected=expected)


def send_payload(remote: Remote, destination: str, head: str, payload: Path,
                 lock_timeout: float = LOCK_TIMEOUT, *, repo: str | None = None,
                 expected: str | None = None) -> None:
    bundle = payload / "checkout.bundle"
    size = bundle.stat().st_size if bundle.exists() else 0
    print(f"sync: bundle {size} bytes{' (no bundle)' if not size else ''} -> {destination}",
          file=sys.stderr)
    files = sorted(path.name for path in payload.iterdir())
    try:
        command, data = shell.framed(checkout(destination, head, lock_timeout,
                                              box=remote.box, repo=repo, expected=expected).encode())
        result = remote.transfer(command, data=data,
                        producers=[shell.producer([sys.executable, "-c", archives.STREAM,
                                                   str(payload), *files])],
                        timeout=SYNC_TIMEOUT + lock_timeout)
        check_lock(result, lock_timeout)
        sys.stderr.write(result.stderr.decode(errors="replace"))
    except (LockTimeout, DiskRefused):
        raise
    except RuntimeError as error:
        raise RuntimeError(f"sync to {destination} (bundle {size} bytes): {error}") from error


def checkout(destination: str, head: str, lock_timeout: float = LOCK_TIMEOUT, *,
             box: Box | None = None, repo: str | None = None, expected: str | None = None) -> str:
    import uuid
    repo = repo_name(repo) if repo else scheduling.directory_repo(destination)
    key = "sync-" + uuid.uuid4().hex
    release = scheduling.record_command("remove", key)
    guard = guard_script(expected, {}) if expected is not None else ''
    cleanup = ('code=$?; rm -rf -- "$payload"; ' + release +
               '; exec 7>&- 8>&- 9>&-; eval "exec $((10 + rbox_lease_slot))>&-"; '
               'if [ "$code" = 124 ]; then '
               'echo "sync stream idle for $sync_idle_seconds s; slot released" >&2; fi')
    return f'''set -eu
mkdir -p "$HOME/.rbox"
{scheduling.maintenance(box, repo) if box else ''}
exec 9>"$HOME/.rbox/lock"
{scheduling.acquire(lock_timeout, key, repo, repo_slots=box.repo_slots if box else 1)}
{guard}{scheduling.admission(box, repo, destination) if box else ''}
payload=$(mktemp -d "$HOME/.rbox/sync.XXXXXXXX")
trap {shlex.quote(cleanup)} EXIT
{sync_receive.script(key, idle=sync_receive.SYNC_IDLE, overall=SYNC_TIMEOUT)}
{apply_payload(destination, head)}
'''


def apply_payload(destination: str, head: str) -> str:
    """Apply an already received payload under the caller's box lock."""
    return f'''
mkdir -p -- {remote_path(destination)}
cd -- {remote_path(destination)}
if [ ! -e .git ]; then git init -q; fi
boundary=$(git rev-parse --git-path shallow)
if [ -f "$payload/shallow" ]; then
    if [ -s "$payload/shallow" ]; then cp "$payload/shallow" "$boundary"; else rm -f "$boundary"; fi
fi
if [ -f "$payload/checkout.bundle" ]; then
    # Import the pack even when HEAD exists; fetch can skip missing shallow ancestors.
    git bundle unbundle --no-progress "$payload/checkout.bundle" >/dev/null
fi
git -c advice.detachedHead=false checkout -q --detach --force {shlex.quote(head)}
git clean -qfdx -e target/
{submodules.checkout()}
if [ -s "$payload/index.patch" ]; then git apply --whitespace=nowarn --index "$payload/index.patch"; fi
while IFS= read -r -d '' path; do
    if ! git --literal-pathspecs ls-files --error-unmatch -- "$path" >/dev/null 2>&1; then
        mkdir -p -- "$(dirname -- "$path")"
        touch -- "$path"
        git --literal-pathspecs add --intent-to-add -- "$path"
    fi
done < "$payload/deleted"
if [ -s "$payload/work.patch" ]; then git apply --whitespace=nowarn "$payload/work.patch"; fi
if [ -s "$payload/intent" ]; then xargs -0 -r git add --intent-to-add -- < "$payload/intent"; fi
if [ -f "$payload/untracked.tar" ]; then
    tar -xf "$payload/untracked.tar"
    xargs -0 -r git --literal-pathspecs add --intent-to-add -- < "$payload/untracked"
fi
test "$(git rev-parse HEAD)" = {shlex.quote(head)}
git ls-files -z | xargs -0 -r touch -c --
'''


class ArchiveError(ValueError):
    """The received fetch archive could not be decoded or validated."""


def extract(archive: Path, destination: Path, *, force: bool = False,
            into_directory: bool = False, basename: str | None = None) -> None:
    try:
        with gzip.open(archive, "rb") as payload, tarfile.open(
                fileobj=payload, mode="r:", errorlevel=2) as source:
            members = source.getmembers()
            if not members:
                raise ValueError("Remote archive is empty")
            root = members[0].name.rstrip("/")
            if basename is not None and root != basename:
                raise ValueError("Remote archive root does not match requested basename")
            for member in members:
                parts = Path(member.name).parts
                if not parts or parts[0] != root or ".." in parts or Path(member.name).is_absolute():
                    raise ValueError("Unsafe archive path")
                if not (member.isfile() or member.isdir()):
                    raise ValueError("fetch supports regular files and directories only")
                member.mode &= 0o777
            # Recheck the block tarfile consumed at EOF, then validate padding and gzip's trailer.
            payload.seek(source.offset)
            while chunk := payload.read(64 * 1024):
                if any(chunk):
                    raise tarfile.ReadError("Nonzero data after the tar archive")
            if into_directory:
                destination = fetching.child(destination, root, force=force)
            with tempfile.TemporaryDirectory(dir=destination.parent) as temporary:
                if hasattr(tarfile, "data_filter"):
                    source.extractall(temporary, members=members, filter="data")
                else:
                    source.extractall(temporary, members=members)
                fetching.publish(Path(temporary, root), destination, force=force)
    except tarfile.ExtractError as error:
        cause = error.__cause__ or error.__context__
        if isinstance(cause, OSError):
            raise cause from error
        raise
    except (EOFError, zlib.error, gzip.BadGzipFile, tarfile.TarError) as error:
        raise ArchiveError("Received archive was incomplete or corrupt; retry the fetch") from error


# A release binary is tens of MB over Tailscale from a loaded box: the 300 s pipeline default
# timed out a morpho-liquidator fetch on 2026-09-17 after the build had already succeeded.
FETCH_TIMEOUT = 1800.0


def fetch(remote: Remote, source: str, local: str, *, timeout: float = FETCH_TIMEOUT,
          force: bool = False) -> int:
    destination, into_directory = fetching.destination(source, local, force=force)
    path = remote_path(source.rstrip("/") or ("/" if source else ""))
    script = f'''set -eu
source={path}
source=${{source%/}}
test -n "$source" || {{ echo 'Cannot fetch filesystem root' >&2; exit 1; }}
{shlex.join(['python3', '-c', archives.STREAM])} "$(dirname -- "$source")" "$(basename -- "$source")"
'''
    with tempfile.TemporaryDirectory() as temporary:
        archive = Path(temporary) / "fetch.tar.gz"
        remote.transfer("bash -s", data=script.encode(), output=archive, timeout=timeout).check()
        basename = source.rstrip("/").rsplit("/", 1)[-1]
        extract(archive, destination, force=force, into_directory=into_directory,
                basename=basename if basename not in ("~", "") else None)
    return 0
