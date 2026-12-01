# Assemble shell-owned box/repository/slot lock descriptors for remote jobs.
# Embeds the existing record reader and stdlib lock helper through the runner seam.
import shlex
from pathlib import Path

from rbox import slots
from rbox.slots import locks, multiple, repository
from rbox.config import Box
from rbox.scheduling import records


def acquire(timeout: float, repo: str, *, interruptible: bool = False,
            repo_slots: int = 1, durable: bool = False) -> str:
    source = Path(records.__file__).read_text().split('\nif __name__ == "__main__":')[0]
    source += '\n' + Path(locks.__file__).read_text()
    setup = select = ''
    arguments = '"${slot_fds[@]}"'
    if repo_slots > 1:
        source += '\n' + Path(slots.__file__).read_text() + '\n' + Path(multiple.__file__).read_text()
        source += '\nmain_multiple()\n'
        setup, select = repo_descriptors(repo, durable)
        arguments = '"$(IFS=,; echo "${slot_fds[*]}")" "$(IFS=,; echo "${repo_fds[*]}")"'
        arguments += ' durable' if durable else ' exclusive'
    else:
        source += '\nmain()\n'
    prepare = "from pathlib import Path; root=Path.home()/'.rbox'; "
    prepare += "(root/'locks').mkdir(exist_ok=True); "
    prepare += "print((root/'slots').read_text().strip() if (root/'slots').exists() else 1)"
    return f'''# Lock order: box SH, repo EX, then first free slot EX.
# The shell owns all leases; no slot is held while waiting for the box.
slot_count=$(python3 -c {shlex.quote(prepare)})
exec 7>"$HOME/.rbox/locks/"{shlex.quote('repo-' + repo + '.lock')}
[[ "$slot_count" =~ ^[1-9][0-9]*$ ]] || {{ echo 'Invalid installed slot capacity' >&2; exit 1; }}
slot_fds=()
for ((slot_index=0; slot_index<slot_count; slot_index++)); do
    slot_fd=$((10 + slot_index))
    eval 'exec '"$slot_fd"'>"$HOME/.rbox/locks/slot-'"$slot_index"'.lock"'
    slot_fds+=("$slot_fd")
done
{setup}{wait_script(source, timeout, interruptible, arguments)}
{select}export RBOX_SLOT=${{rbox_slot:-0}}
rbox_lease_slot=$RBOX_SLOT
for slot_fd in "${{slot_fds[@]}}"; do
    if (( slot_fd != 10 + RBOX_SLOT )); then
        eval 'exec '"$slot_fd"'>&-'
    fi
done
'''


def wait_script(source: str, timeout: float, interruptible: bool, arguments: str) -> str:
    command = f'python3 -c {shlex.quote(source)} {timeout:g} {arguments}'
    failure = '''    rbox_code=$?
    rbox_record lock-holder >&2 2>/dev/null || true
    exit "$rbox_code"'''
    if not interruptible:
        return f'rbox_slot=$({command}) || {{\n{failure}\n}}'
    return f'''{command} > "$HOME/.rbox/slot-$$.tmp" &
rbox_waiter=$!
wait "$rbox_waiter" || {{
    rbox_code=$?
    rm -f "$HOME/.rbox/slot-$$.tmp"
    rbox_record lock-holder >&2 2>/dev/null || true
    exit "$rbox_code"
}}
unset rbox_waiter
rbox_slot=$(cat "$HOME/.rbox/slot-$$.tmp")
rm -f "$HOME/.rbox/slot-$$.tmp"'''


def repo_descriptors(repo: str, durable: bool) -> tuple[str, str]:
    from rbox.config import repo_name
    if repo_name(repo) != repo:
        raise ValueError('Invalid repository name')
    setup = f'''repo_count=$({repo_capacity_command()}) || exit 1
if ! [[ "$repo_count" =~ ^[1-9][0-9]*$ ]] || (( repo_count > slot_count )); then
    echo 'Invalid installed repository slot capacity' >&2
    exit 1
fi
repo_fds=(7)
repo_name={shlex.quote(repo)}
for ((repo_index=1; repo_index<repo_count; repo_index++)); do
    repo_fd=$((9 + slot_count + repo_index))
    eval 'exec '"$repo_fd"'>"$HOME/.rbox/locks/repo+$repo_index+$repo_name.lock"'
    repo_fds+=("$repo_fd")
done
'''
    select = '''read -r rbox_slot repo_fd <<< "$rbox_slot"
'''
    if durable:
        select += '''\
exec 7>&"$repo_fd"
for repo_fd in "${repo_fds[@]}"; do
    if (( repo_fd != 7 )); then
        eval 'exec '"$repo_fd"'>&-'
    fi
done
'''
    return setup, select


def repo_capacity_command() -> str:
    source = Path(slots.__file__).read_text() + "\nprint(repo_capacity(Path.home() / '.rbox'))\n"
    return "python3 -c " + shlex.quote(source)


def repository_source() -> str:
    return Path(slots.__file__).read_text() + "\n" + Path(repository.__file__).read_text()


def capacity_write(box: 'Box') -> str:
    user = shlex.quote(box.user)
    script = capacity_file("slots", box.slots, user)
    if box.repo_slots > 1:
        script += "\n" + capacity_file("repo_slots", box.repo_slots, user)
    return script


def capacity_file(name: str, value: int, user: str) -> str:
    path = f'$HOME/.rbox/{name}'
    return (f"printf '%s\\n' {value} > \"{path}.tmp\"\n"
            f'chown {user} "{path}.tmp"\n'
            f'mv "{path}.tmp" "{path}"')


def ensure_probe(box: 'Box', expected: str, force: bool) -> str:
    from rbox import admin
    from rbox.clean import timer
    # Capacity is part of the stamp; a match needs no box lease or capacity write.
    return f'''set -eu
export PATH={admin.system_path()}
HOME=$({admin.getent()} passwd {shlex.quote(box.user)} | cut -d: -f6)
value=$(cat "$HOME/.rbox/stamp" 2>/dev/null || true)
if [ {int(force)} = 0 ] && [ "$value" = {expected} ]; then
{timer.probe(box)}
fi
printf '%s\\n' "$value"
'''
