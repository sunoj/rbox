# Input rules for low-trust boxes: what may leave the Mac, checked on the exact frozen payload.
# Exports admit, admit_run and scan; depends on the runner seam and the external security-guard CLI.
import json
import os
import shutil
import tempfile
from collections.abc import Sequence
from pathlib import Path

from rbox import runner
from rbox.config import Box

SCAN_TIMEOUT = 600.0
# The user's global or system git config could define a smudge filter that rewrites the scan view.
ISOLATED = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}


def guard() -> str:
    found = shutil.which("security-guard") or str(Path.home() / ".local/bin/security-guard")
    if not Path(found).is_file():
        raise ValueError("low-trust upload needs security-guard; it is not installed")
    return found


def admit(box: Box, repo: str, env: Sequence[str], untracked: bool) -> None:
    """Refuse before anything is frozen or uploaded; a normal box passes unchanged."""
    box.require_repo(repo)
    if box.trust != "low":
        return
    if repo not in box.repos:
        raise ValueError(f"{box.name} is a low-trust box; repository {repo} is not in its repos list")
    if untracked:
        raise ValueError(f"{box.name} is a low-trust box; --untracked is refused")
    names = [item.split("=", 1)[0] for item in env]
    refused = sorted(name for name in names if name not in box.env_allow)
    if refused:
        raise ValueError(f"{box.name} is a low-trust box; --env names not in env_allow: {', '.join(refused)}")


def admit_run(box: Box, repo: str, command: Sequence[str], env: Sequence[str]) -> None:
    """A job started without a sync still ships its command and env; they get the same rules."""
    admit(box, repo, env, False)
    if box.trust != "low":
        return
    from rbox.scheduling import path_repo
    with tempfile.TemporaryDirectory() as temporary:
        scan(box, path_repo(), Path(temporary), command, env)


def expand(bundle: Path, target: Path) -> None:
    """Write the one commit a bundle carries as a tree; any object beyond that tree is refused."""
    with tempfile.TemporaryDirectory() as temporary:
        repo = Path(temporary)
        runner.run(["git", "init", "-q", "--bare", str(repo)], env=ISOLATED).check()
        # The repo's own .gitattributes must not hide shipped files from the scan view.
        (repo / "info").mkdir(exist_ok=True)
        (repo / "info/attributes").write_text("* -export-ignore -export-subst -filter -text -ident\n")
        git = ["git", "--git-dir", str(repo)]
        runner.run([*git, "bundle", "unbundle", str(bundle)], timeout=SCAN_TIMEOUT, env=ISOLATED).check()
        tip = only_commit(git, bundle)
        target.mkdir(parents=True)
        (target.parent / (target.name + ".commit")).write_bytes(
            runner.run([*git, "cat-file", "commit", tip], env=ISOLATED).check().stdout)
        runner.pipeline([[*git, "archive", "--format=tar", tip],
                         ["tar", "-xf", "-", "-C", str(target)]], timeout=SCAN_TIMEOUT, env=ISOLATED).check()


def only_commit(git: list[str], bundle: Path) -> str:
    """Count what the pack holds, not what a shipped shallow file claims about it."""
    heads = runner.run([*git, "bundle", "list-heads", str(bundle)], env=ISOLATED).check().stdout.split()
    tips = sorted({value.decode() for value in heads[::2]})
    listed = runner.run([*git, "cat-file", "--batch-all-objects", "--batch-check=%(objectname) %(objecttype)"],
                        timeout=SCAN_TIMEOUT, env=ISOLATED).check().stdout.decode().split()
    objects = dict(zip(listed[::2], listed[1::2]))
    commits = [name for name, kind in objects.items() if kind == "commit"]
    if len(tips) != 1 or commits != tips:
        raise ValueError("low-trust payload carries history; only the HEAD snapshot may leave")
    (Path(git[2]) / "shallow").write_text(tips[0] + "\n")
    reachable = runner.run([*git, "rev-list", "--objects", tips[0]],
                           timeout=SCAN_TIMEOUT, env=ISOLATED).check().stdout.decode().split("\n")
    if objects.keys() - {line.split(" ", 1)[0] for line in reachable if line}:
        raise ValueError(f"low-trust payload bundle carries objects outside its tree: {bundle.name}")
    return tips[0]


def materialize(payload: Path, scan: Path, command: Sequence[str], env: Sequence[str]) -> None:
    for source in sorted(payload.rglob("*")):
        relative = source.relative_to(payload)
        if source.is_symlink() or not (source.is_file() or source.is_dir()):
            raise ValueError(f"low-trust payload has an unsupported entry: {relative}")
        if source.is_dir():
            continue
        if source.suffix == ".bundle":
            expand(source, scan / relative.parent / (relative.name + ".tree"))
        elif source.name != "shallow":
            (scan / relative).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, scan / relative)
    (scan / "command.json").write_text(json.dumps({"command": list(command), "env": list(env)}))


def scan(box: Box, checkout: Path, payload: Path, command: Sequence[str], env: Sequence[str]) -> None:
    """Every byte of the payload (bundles as their one tree) plus command and env must pass."""
    if box.trust != "low":
        return
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary) / "low-trust-payload"
        root.mkdir()
        materialize(payload, root, command, env)
        result = runner.run([guard(), "artifact", str(root), "--repo", str(checkout)],
                            timeout=SCAN_TIMEOUT)
    if result.code:
        # security-guard reports rule/file/line only; pass that through, never the payload.
        detail = (result.stdout + result.stderr).decode(errors="replace").strip()
        outcome = "found possible credentials" if result.code == 1 else "could not complete"
        raise ValueError(f"{box.name}: low-trust payload scan {outcome}; nothing uploaded\n{detail}")
