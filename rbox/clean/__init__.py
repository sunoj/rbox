# Build-user disk reclamation entry point and CLI options.
# Exports add_command, script and run; depends on jobs, Remote and bundled Bash.
from __future__ import annotations

import argparse
import re
import shlex
import sys
from collections.abc import Sequence
from pathlib import Path

from rbox.jobs import check_lock, lock_script
from rbox.scheduling import exclusive
from rbox.remote import Remote
from rbox.config import repo_name
from rbox.scheduling import deletion, target_cap

LOCK_TIMEOUT = 60.0
CLEAN_TIMEOUT = 3600.0


def add_command(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    command = commands.add_parser("clean", help="reclaim disk inside the build user's ~/.rbox")
    command.add_argument("box")
    command.add_argument("--repo", help="repository path or name (default: all repositories)")
    command.add_argument("--expired", action="store_true", help="remove only expired targets")
    command.add_argument("--level", choices=("safe", "cache", "target"), default="safe",
                         help="safe: old jobs, terminal task-work and inputs, sync temps and checkouts; "
                              "cache: also stale executables and "
                              "orphaned targets; target: also the shared build target (default: safe)")
    command.add_argument("--older-than", default="1d", metavar="Nd",
                         help="age of completed jobs, terminal task-work and inputs, checkouts and targets "
                              "(default: 1d)")
    command.add_argument("--dry-run", action="store_true", help="report selections without changing files")
    command.add_argument("--all-targets", action="store_true",
                         help="with --level cache, also remove old targets for repos with checkouts; "
                              "with --level target, every repo's shared target")
    command.add_argument("--orphans", action="store_true",
                         help="with --level cache, also remove old targets of any repo with no work/<name>")
    command.add_argument("--target", action="append", default=[], metavar="NAME", dest="targets",
                         help="remove only ~/.rbox/target/NAME (repeatable); implies --level cache and "
                              "ignores --older-than and --repo")
    command.add_argument("--lock-timeout", type=float, default=LOCK_TIMEOUT, metavar="S",
                         help="seconds to wait for the box lock (default: 60; timeout exits 75)")


def script(box: str, *, level: str = "safe", older_than: str = "1d",
           dry_run: bool = False, all_targets: bool = False, orphans: bool = False,
           lock_timeout: float = LOCK_TIMEOUT, repo: str | None = None,
           already_locked: bool = False, protect: str = "", targets: Sequence[str] = (),
           expired: bool = False, reclaim: bool = False, protected_repo: str = "",
           min_free: int = 0, skip_busy: bool = False, legacy: bool = True) -> str:
    if expired and (level != "safe" or all_targets or orphans or targets or repo is not None):
        raise ValueError("--expired cannot be combined with cleanup scope or level options")
    names = target_names(targets, all_targets=all_targets, orphans=orphans)
    if names:
        level = "cache"
    if level not in ("safe", "cache", "target") or all_targets and level not in ("cache", "target"):
        raise ValueError("--all-targets requires --level cache or --level target")
    if level == "target" and not all_targets and repo is None:
        raise ValueError("--level target requires --repo or --all-targets")
    if orphans and level != "cache":
        raise ValueError("--orphans requires --level cache")
    if not re.fullmatch(r"[0-9]+d", older_than):
        raise ValueError("--older-than must be a nonnegative number of days, e.g. 7d")
    days = int(older_than[:-1])
    if days > 365000:
        raise ValueError("--older-than must not exceed 365000d")
    if level == "target":
        already_locked = False
    maintenance = (lock_script(lock_timeout).replace(" 9 ||", " 8 ||") + "\n" + lock_script(lock_timeout)
                   if dry_run else exclusive(lock_timeout, "clean", reservation=True))
    lock = "" if already_locked else maintenance
    if skip_busy:
        lock = "flock -n 8 || exit 0\nflock -n 9 || exit 0"
    scope = repo_name(repo) if repo is not None else ""
    settings = (f"box={shlex.quote(box)}\nlevel={level}\nmax_age={days * 86400}\n"
                f"dry_run={int(dry_run)}\nall_targets={int(all_targets)}\n"
                f"orphans={int(orphans)}\n"
                f"repo_scope={shlex.quote(scope)}\nalready_locked={int(already_locked)}\n"
                f"protect_path={shlex.quote(protect)}\n"
                f"expired_only={int(expired)}\nreclaim={int(reclaim)}\nmin_free={min_free}\n"
                f"protected_repo={shlex.quote(protected_repo)}\n"
                f"named_targets=({' '.join(map(shlex.quote, names))})\n")
    directory = Path(__file__).parent
    helpers = ((directory / "safety.sh").read_text() +
               ((directory / "named.sh").read_text() if legacy else ""))
    helpers += path_helpers()
    helpers += base_helper()
    helpers += task_work_helper()
    helpers += holder_tool(already_locked)
    if expired or reclaim:
        from rbox.clean.reclamation import helper
        helpers += helper(legacy=legacy)
    return ("set -eo pipefail\nset +u\nexport LC_ALL=C\n" + settings + helpers +
            "\n" + lock + "\n" + selection_source(directory, legacy))


def selection_source(directory: Path, legacy: bool) -> str:
    selection = (directory / "selection.sh").read_text()
    if legacy:
        return selection
    from rbox.slots.scripts import repo_capacity_command
    marker = '\nif (( expired_only || reclaim )); then'
    functions, dispatch = selection.split(marker, 1)
    functions = re.sub(r'^clean_(?:checkouts|targets)\(\) \{\n.*?^}\n', '', functions, flags=re.M | re.S)
    locks = f"installed_repo_slots() {{ {repo_capacity_command()}; }}\n"
    locks += (directory / "repo_locks.sh").read_text()
    return functions + "\n" + locks + marker + dispatch


def path_helpers() -> str:
    helpers = ""
    deletion_source = Path(deletion.__file__).read_text()
    helpers += "\ncleanup_path() { python3 -c " + shlex.quote(deletion_source) + ' "$@"; }\n'
    source = target_cap.source()
    helpers += "\nprune_target() { python3 -c " + shlex.quote(source) + ' prune "$1" "$dry_run" 0; }\n'
    return helpers


def base_helper() -> str:
    directory = Path(__file__).parent
    bases = (directory.parent / "delivery/bases.py").read_text()
    bases += "\nimport sys\nprint(clean_bases(Path(sys.argv[1]), float(sys.argv[2]), "
    bases += "sys.argv[3], bool(int(sys.argv[4])), int(sys.argv[5]) * 1024))\n"
    return ("\nclean_bases() { local size; size=$(python3 -c " + shlex.quote(bases) +
                ' "$root/inbox" "$cutoff" "$repo_scope" "$dry_run" "$min_free") || return;\n'
                'estimated=$((estimated + size));\n'
                'if (( size )); then note "delta bases: $(gib "$size") selected"; fi; }\n')


def task_work_helper() -> str:
    source = deletion.bundle()
    source += "clean = types.ModuleType('rbox.clean')\nsys.modules[clean.__name__] = clean\n"
    for name in ("task_work", "inputs"):
        source += f"helper = types.ModuleType('rbox.clean.{name}')\n"
        source += f"sys.modules[helper.__name__] = helper\nclean.{name} = helper\n"
        source += "exec(" + repr(Path(__file__).with_name(name + ".py").read_text()) + ", helper.__dict__)\n"
    source += ("from pathlib import Path\nroot, cutoff, repo, preview, box, *paths = sys.argv[1:]\n"
               "args = (Path(root), float(cutoff), repo, bool(int(preview)), box)\n"
               "print(clean.task_work.clean(*args, protected=tuple(map(Path, paths))) + "
               "clean.inputs.clean(*args))\n")
    return ("\nclean_task_work() {\n"
            '    (( ! already_locked )) || return 0\n'
            '    local output size\n'
            "    output=$(python3 -c " + shlex.quote(source) +
            ' "$root" "$cutoff" "$repo_scope" "$dry_run" "$box" "${protected[@]}") || return\n'
            "    size=${output##*$'\\n'}\n"
            '    estimated=$((estimated + size))\n'
            "    if [[ \"$output\" != \"$size\" ]]; then printf '%s\\n' \"${output%$'\\n'*}\"; fi\n}\n")


def holder_tool(already_locked: bool) -> str:
    from rbox.scheduling import record_tool
    return record_tool() if already_locked else ""


def target_names(targets: Sequence[str], *, all_targets: bool, orphans: bool) -> list[str]:
    """Validate --target names client-side; order kept, duplicates dropped."""
    if targets and (all_targets or orphans):
        raise ValueError("--target cannot be combined with --all-targets or --orphans")
    for name in targets:
        if not name or "/" in name or ".." in name or name == "." or not name.isprintable():
            raise ValueError(f"invalid --target name: {name!r}")
    return list(dict.fromkeys(targets))


def run(remote: Remote, *, level: str = "safe", older_than: str = "1d",
        dry_run: bool = False, all_targets: bool = False, orphans: bool = False,
        lock_timeout: float = LOCK_TIMEOUT, repo: str | None = None,
        targets: Sequence[str] = (), expired: bool = False) -> int:
    command = script(remote.box.name, level=level, older_than=older_than, dry_run=dry_run,
                     all_targets=all_targets, orphans=orphans, lock_timeout=lock_timeout, repo=repo,
                     targets=targets, expired=expired, legacy=remote.box.repo_slots == 1)
    result = remote.execute("bash -s", data=command.encode(), timeout=lock_timeout + CLEAN_TIMEOUT)
    sys.stdout.write(result.stdout.decode(errors="replace"))
    check_lock(result, lock_timeout)
    sys.stderr.write(result.stderr.decode(errors="replace"))
    return 0
