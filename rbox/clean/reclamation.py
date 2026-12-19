# Assemble one lock-protected reclamation routine for admission, CLI expiry and the hourly loop.
# Reuses clean's safety/selection scripts and bundles stdlib target modules without installation.
import shlex
from pathlib import Path

from rbox.scheduling import deletion, space, target_cap
from rbox.slots.scripts import repository_source


def reclamation_source(directory: Path, legacy: bool) -> str:
    source = (directory / "reclamation.py").read_text().split('\n\nif __name__ != "__main__":')[0]
    if legacy:
        return source
    head, marker, tail = source.partition('\nif __name__ == "__main__":')
    head = head[:head.index('@contextmanager')] + head[head.index('def timestamp'):]
    return (head + "\n" + repository_source() +
            "\nfrom functools import partial\n"
            "repo_lease = partial(repository_lease, check_path=targets.confined)\n" +
            marker + tail)


def helper(*, legacy: bool = True) -> str:
    directory = Path(__file__).resolve().parents[1] / "scheduling"
    task_source = Path(__file__).with_name("task_work.py").read_text()
    source = (deletion.bundle() + space.bundle() + target_cap.walk_source() +
              "clean = types.ModuleType('rbox.clean')\n"
              "sys.modules[clean.__name__] = clean\n"
              "task_work = types.ModuleType('rbox.clean.task_work')\n"
              "sys.modules[task_work.__name__] = task_work\n"
              "clean.task_work = task_work\n"
              "exec(" + repr(task_source) + ", task_work.__dict__)\n" +
              "helper = types.ModuleType('rbox.scheduling.targets')\n"
              "sys.modules[helper.__name__] = helper\n"
              "sys.modules['rbox.scheduling'].targets = helper\n"
              "exec(" + repr((directory / "targets.py").read_text()) + ", helper.__dict__)\n" +
              reclamation_source(directory, legacy))
    return f'''reclaim_targets() {{
    (( ! protect_all )) || return 0
    local output size line
    output=$(python3 -c {shlex.quote(source)} "$1" "$root" "$min_free" "$dry_run" \
        "$protected_repo" "$estimated" "$already_locked" "${{protected[@]}}") || return
    size=${{output##*$'\\n'}}
    estimated=$((estimated + size))
    if (( dry_run )); then
        while IFS= read -r line; do
            if [[ "$line" =~ "would remove task-work/"([a-f0-9]{{32}})" " ]]; then
                protected+=("$root/task-work/${{BASH_REMATCH[1]}}")
            fi
        done <<< "$output"
    fi
    if [[ "$output" != "$size" ]]; then printf '%s\\n' "${{output%$'\\n'*}}"; fi
}}
'''


def script(box: str, min_free: int, *, protected_repo: str = "", protect: str = "",
           already_locked: bool = False, expired: bool = False, dry_run: bool = False,
           lock_timeout: float = 60, skip_busy: bool = False, legacy: bool = True) -> str:
    from rbox.clean import script as clean_script
    return clean_script(box, already_locked=already_locked, protect=protect, dry_run=dry_run,
                        lock_timeout=lock_timeout, expired=expired, reclaim=not expired,
                        protected_repo=protected_repo, min_free=min_free, skip_busy=skip_busy, legacy=legacy)
