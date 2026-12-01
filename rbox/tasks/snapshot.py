# Freeze self-contained Git inputs and the worker runtime before any remote mutation.
# Reuses transfer patch application; never reads the source again during delivery.
import os
import sys
import tarfile
import tempfile
import uuid
from pathlib import Path

from rbox import trust, ensure, jobs, runner, scheduling, stamps, submodules, transfer
from rbox.results import protocol
from rbox.config import Box, parse_cache_ttl, state_dir
from rbox.tasks.files import digest, durable_write, flush_directory, private_directory
from rbox.tasks.model import MAX_PAYLOAD, Spec
from rbox.tasks.store import Store


def journal() -> Store:
    return Store(state_dir() / "tasks" / "tasks.sqlite")


def task_directory(key: str) -> Path:
    from rbox.tasks.model import task_id
    return state_dir() / "tasks" / "objects" / task_id(key)


def bundle(directory: Path, payload: Path, head: str) -> None:
    with tempfile.TemporaryDirectory(dir=payload) as temporary:
        source = Path(temporary) / "source"
        runner.run(["git", "clone", "--depth", "1", "--no-checkout", directory.as_uri(),
                    str(source)], timeout=transfer.SYNC_TIMEOUT).check()
        actual = runner.run(["git", "rev-parse", "HEAD"], cwd=source).check().stdout.decode().strip()
        if actual != head:
            raise ValueError("Source HEAD changed while freezing task")
        transfer.initial_bundle(source, payload)


def freeze_submodules(directory: Path, payload: Path) -> None:
    manifest = runner.run(["git", "submodule", "foreach", "--recursive", "--quiet",
                           'printf "%s\\0%s\\0" "$displaypath" "$(git rev-parse HEAD)"'],
                          cwd=directory).check().stdout
    durable_write(payload / "submodules", manifest)
    fields = manifest.split(b"\0")[:-1]
    for index, (name, head) in enumerate(zip(fields[::2], fields[1::2])):
        source = directory / os.fsdecode(name)
        dirty = runner.run(["git", "status", "--porcelain", "--ignore-submodules=all"],
                           cwd=source).check().stdout
        if dirty:
            print("submit: submodule edits are excluded; committed snapshots only", file=sys.stderr)
        target = private_directory(payload / "sub" / str(index))
        bundle(source, target, head.decode())


def freeze_inputs(directory: Path, payload: Path, head: str, untracked: bool) -> None:
    submodules.warn_uninitialized(directory)
    bundle(directory, payload, head)
    freeze_submodules(directory, payload)
    for name, options in (("index.patch", ["--cached"]), ("work.patch", [])):
        runner.pipeline([["git", "diff", "--binary", "--full-index", "--no-ext-diff",
                          "--no-textconv", "--ignore-submodules=all", *options]], cwd=directory,
                        output=payload / name).check()
    for name, kind in (("intent", "A"), ("deleted", "D")):
        runner.pipeline([["git", "diff", "--ignore-submodules=all", "--name-only", "-z",
                          "--diff-filter=" + kind]], cwd=directory, output=payload / name).check()
    if untracked:
        transfer.prepare_untracked(directory, payload)


def runtime(archive: tarfile.TarFile) -> None:
    root = Path(__file__).resolve().parents[2]
    for directory in (root / "rbox", root / "bootstrap"):
        for source in sorted(directory.rglob("*")):
            if source.is_file() and source.suffix in (".py", ".sh"):
                archive.add(source, arcname="runtime/" + str(source.relative_to(root)), recursive=False)


def package_payload(target: Path, payload: Path, callback: Path | None) -> Path:
    package = target / "payload.tar"
    with tarfile.open(package, "w") as archive:
        archive.add(target / "spec.json", arcname="spec.json", recursive=False)
        if callback is not None:
            archive.add(callback, arcname="callback.json", recursive=False)
        runtime(archive)
        archive.add(target / "stamp-components.json", arcname="runtime/stamp-components.json",
                    recursive=False)
        for source in sorted(payload.rglob("*")):
            if source.is_file():
                archive.add(source, arcname="input/" + str(source.relative_to(payload)), recursive=False)
    return package


def create(box: Box, local: str, command: list[str], *, env: list[str], jobs_count: int | None,
           untracked: bool, cache_ttl: str | None = None, outputs: tuple[str, ...] = ()) -> str:
    count = box.jobs if jobs_count is None else jobs_count
    jobs.validate_run(command, count, env, 0)
    ttl = box.scheduling.cache_ttl if cache_ttl is None else parse_cache_ttl(cache_ttl)
    directory = Path(local).resolve()
    root = runner.run(["git", "rev-parse", "--show-toplevel"], cwd=directory).check().stdout.decode().strip()
    if Path(root).resolve() != directory:
        raise ValueError("submit local-dir must be the Git repository root")
    if runner.run(["git", "ls-files", "--", ":(glob)**/target/**"], cwd=directory).check().stdout:
        raise ValueError("submit does not support tracked target/ files")
    head = runner.run(["git", "rev-parse", "HEAD"], cwd=directory).check().stdout.decode().strip()
    repo = scheduling.repo_key(str(directory))
    trust.admit(box, repo, env, untracked)
    installed = ensure.components(box)
    spec = Spec(uuid.uuid4().hex, box.name, box.user, repo, head, tuple(command), tuple(env),
                count, stamps.digest(installed), box.free_floor_gib * 1024 ** 2,
                box.scheduling.target_cap_for(repo) * 1024 ** 3, cache_ttl=ttl,
                outputs=outputs)
    spec = Spec.decode(spec.encode())
    target = private_directory(task_directory(spec.id))
    with tempfile.TemporaryDirectory(dir=target) as temporary:
        payload = private_directory(Path(temporary) / "input")
        freeze_inputs(directory, payload, head, untracked)
        durable_write(target / "spec.json", spec.encode().encode())
        durable_write(target / "stamp-components.json", stamps.encoded(installed))
        trust.scan(box, directory, payload, command, env)
        if box.trust == "low":
            durable_write(target / "scan-checkout", os.fsencode(directory))
        callback = protocol.freeze(target) if box.via == "tailscale" and box.trust != "low" else None
        package = package_payload(target, payload, callback)
        if package.stat().st_size > MAX_PAYLOAD:
            raise ValueError("Frozen task exceeds the 512 MiB payload limit")
        with package.open("rb") as stream:
            os.fsync(stream.fileno())
        package.chmod(0o600)
        flush_directory(target)
    journal().accept(spec, digest(package), "LOCAL_PENDING")
    prune_after_accept()
    return spec.id


def prune_after_accept() -> None:
    try:
        from rbox.local_task_retention import prune
        prune()
    except Exception:
        try:
            print("submit: local task cleanup failed; accepted task retained", file=sys.stderr)
        except Exception:
            pass  # A broken diagnostic stream cannot invalidate durable acceptance.
