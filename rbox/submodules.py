# Prepare recursive, committed submodule snapshots and their remote checkout loop.
# Exports prepare and checkout; depends on Git, runner, Remote and transfer bundles.
import os
import re
import shlex
import sys
import tempfile
from pathlib import Path

from rbox import runner
from rbox.jobs import remote_path
from rbox.remote import Remote


def warn_uninitialized(directory: Path) -> None:
    result = runner.run(["git", "submodule", "status", "--recursive"], cwd=directory).check()
    missing = [line[1:].split(" ", 1)[1] for line in result.stdout.decode().splitlines()
               if line.startswith("-")]
    if missing:
        print("sync: warning: uninitialized submodules skipped: " + ", ".join(missing) +
              "\nInitialize locally with: git submodule update --init --recursive",
              file=sys.stderr)


def prepare(remote: Remote, directory: Path, destination: str, payload: Path,
            *, full: bool = False) -> None:
    manifest = runner.run([
        "git", "submodule", "foreach", "--recursive", "--quiet",
        'printf "%s\\0%s\\0" "$displaypath" "$(git rev-parse HEAD)"',
    ], cwd=directory).check().stdout
    (payload / "submodules").write_bytes(manifest)
    if not manifest:
        return
    fields = manifest.split(b"\0")[:-1]
    entries = [(os.fsdecode(path), head.decode()) for path, head in zip(fields[::2], fields[1::2])]
    command = "\n".join(
        f"git -C {remote_path(destination)}/{shlex.quote(path)} "
        "rev-parse --verify HEAD 2>/dev/null || echo none" for path, _ in entries)
    previous = (["none"] * len(entries) if remote.box.trust == "low" else
                remote.execute(command).check().stdout.decode().splitlines())
    if len(previous) != len(entries) or any(
        value != "none" and not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", value)
        for value in previous
    ):
        raise RuntimeError("Invalid remote submodule HEAD")
    for index, ((path, head), old_head) in enumerate(zip(entries, previous)):
        source = directory / path
        dirty = runner.run(["git", "status", "--porcelain", "--ignore-submodules=all"],
                           cwd=source).check().stdout
        if dirty:
            print(f"sync: submodule {path}: worktree edits are not shipped (HEAD only)", file=sys.stderr)
        if remote.box.trust == "low":
            from rbox.tasks.snapshot import bundle
            target = payload / "sub" / str(index)
            target.mkdir(parents=True)
            bundle(source, target, head)
            continue
        if not full and old_head == head:
            continue
        target = payload / "sub" / str(index)
        target.mkdir(parents=True)
        prepare_bundle(source, old_head, target, full=full)


def prepare_bundle(directory: Path, previous: str, payload: Path, *, full: bool) -> None:
    from rbox.transfer import SYNC_TIMEOUT, initial_bundle

    if full:
        initial_bundle(directory, payload)
        return
    if previous != "none" and runner.run(
        ["git", "cat-file", "-e", f"{previous}^{{commit}}"], cwd=directory
    ).code == 0:
        if runner.run(["git", "merge-base", "--is-ancestor", "HEAD", previous],
                      cwd=directory).code == 0:
            return
        runner.pipeline([["git", "bundle", "create", "-", f"{previous}..HEAD"]],
                        cwd=directory, output=payload / "checkout.bundle").check()
        return
    with tempfile.TemporaryDirectory() as temporary:
        shallow = Path(temporary) / "source"
        runner.run(["git", "clone", "--depth", "1", "--no-checkout", directory.as_uri(),
                    str(shallow)], timeout=SYNC_TIMEOUT).check()
        initial_bundle(shallow, payload)


def checkout() -> str:
    return '''if [ -s "$payload/submodules" ]; then
    n=0
    while IFS= read -r -d '' path && IFS= read -r -d '' sub_head; do
        (
            mkdir -p -- "$path"
            cd -- "$path"
            if [ ! -e .git ]; then git init -q; fi
            boundary=$(git rev-parse --git-path shallow)
            sub_payload="$payload/sub/$n"
            if [ -f "$sub_payload/shallow" ]; then
                if [ -s "$sub_payload/shallow" ]; then
                    cp "$sub_payload/shallow" "$boundary"
                else
                    rm -f "$boundary"
                fi
            fi
            if [ -f "$sub_payload/checkout.bundle" ]; then
                git bundle unbundle --no-progress "$sub_payload/checkout.bundle" >/dev/null
            fi
            git -c advice.detachedHead=false checkout -q --detach --force "$sub_head"
            git clean -qfdx -e target/
        )
        n=$((n + 1))
    done < "$payload/submodules"
fi'''
