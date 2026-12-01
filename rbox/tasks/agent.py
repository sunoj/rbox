# Execute one fenced attempt under the existing box lock and record its durable result.
# Invoked by the coordinator and its shell callbacks; uses the shared runner and admission scripts.
import json
import shlex
import sys
from pathlib import Path

from rbox import jobs, runner, scheduling, shell, toolchain, transfer, task_agent_cancel
from rbox.config import Box, BoxName, Scheduling
from rbox.slots import repo_capacity
from rbox.tasks.files import boot_id, durable_write, process_start, startup_detail, startup_path
from rbox.tasks.custody import log_writer
from rbox.tasks.model import Record, object_json
from rbox.tasks.store import Store


def store() -> Store:
    return Store(Path.home() / ".rbox/inbox/tasks.sqlite")


def callback(operation: str, record: Record) -> str:
    return shlex.join([sys.executable, "-P", "-m", "rbox.tasks.agent", operation,
                       record.spec.id, record.token])


def component_note(record: Record) -> str:
    """Best-effort log line naming differing components; runs after the verdict is durable."""
    try:
        from rbox.stamps.diagnostic import guard_script
    except ImportError:
        return ""
    components = Path.home() / ".rbox/inbox/objects" / record.spec.id / "runtime/stamp-components.json"
    try:
        wanted = json.loads(components.read_bytes())
    except (OSError, ValueError):
        return ""
    if not isinstance(wanted, dict):
        return ""
    return f"if ! {guard_script(record.spec.stamp, wanted)}then :; fi"


def script(record: Record) -> str:
    spec = record.spec
    directory = "~/.rbox/task-work/" + spec.id
    repo_slots = repo_capacity(Path.home() / ".rbox")
    box = Box(BoxName(spec.box), user=spec.user, repo_slots=repo_slots, scheduling=Scheduling(
        min_free_gib=spec.min_free_kib // 1024 ** 2,
        target_cap_gib=max(1, spec.target_cap_bytes // 1024 ** 3)))
    lease = (task_agent_cancel.acquire(spec.id, spec.repo) if repo_slots == 1
             else task_agent_cancel.acquire(spec.id, spec.repo, repo_slots))
    return f'''set -eu
{shell.command_scope("~/.rbox/inbox/objects/" + spec.id + "/usage-" + record.token + ".json")}
{completion(record)}
printf '%s\\n' "$$" > "$job/pid"
printf '%s\\n' {shlex.quote(spec.repo)} > "$job/repo"
{scheduling.maintenance(box, spec.repo)}
if [ "$rbox_interrupted" != 0 ]; then exit "$rbox_interrupted"; fi
exec 9>"$HOME/.rbox/lock"
{lease}
{callback('guard', record)} || exit 75
{stamp_check(record)}
printf '%s\\n' {jobs.remote_path(directory)} > "$job/directory"
{scheduling.admission(box, spec.repo, directory)}
payload="$HOME/.rbox/inbox/objects/{spec.id}/input"
{transfer.apply_payload(directory, spec.head)}
pwd -P > "$job/directory"
mkdir -p "$job/tmp"
{callback('start', record)} || exit 75
{callback('running', record)} || exit 75
launched=1
if [ "$rbox_interrupted" != 0 ]; then exit "$rbox_interrupted"; fi
rbox_run env -i {toolchain.proxy_env()} HOME="$HOME" \\
    USER={shlex.quote(spec.user)} LOGNAME={shlex.quote(spec.user)} \
TMPDIR="$job/tmp" PATH="{toolchain.job_path()}" CARGO_BUILD_JOBS={spec.jobs} \
CARGO_TERM_COLOR=never CARGO_TARGET_DIR={jobs.remote_path('~/.rbox/target/' + spec.repo)} \
{shlex.join(spec.env)} {shlex.join(spec.command)}
'''


def completion(record: Record) -> str:
    spec = record.spec
    finish = scheduling.record_command("finish", spec.id, spec.repo)
    remove = scheduling.record_command("remove", spec.id)
    return f'''rbox_cancel_signal=0
rbox_interrupted=0
job={jobs.job_path(spec.id)}
launched=0
complete() {{
    code=$?
    trap - EXIT
    trap '' TERM INT
    {task_agent_cancel.cleanup()}
    rbox_stop_command{output_callback(record)}
    if [ "$rbox_cancel_signal" = 1 ] && [ "$code" = 143 ]; then
        printf 'cancelled\\n' > "$job/state"
    fi
    {finish} "$code" {spec.cache_ttl} || true
    rbox_close_leases
    {callback('finish', record)} "$code" "$launched" "$rbox_cancel_signal" || true
    {remove} || true
    exit "$code"
}}
trap complete EXIT
{task_agent_cancel.traps()}
{callback('register', record)} "$$" || exit 75
if [ "$rbox_interrupted" != 0 ]; then exit "$rbox_interrupted"; fi
{scheduling.record_tool()}'''


def output_callback(record: Record) -> str:
    if not record.spec.outputs:
        return ""
    return (f'; if [ "$launched" = 1 ]; then {callback("outputs", record)} '
            '"$code" "$rbox_cancel_signal" || true; fi')


def stamp_formats(record: Record) -> str:
    suffix = " with a matching configuration, then submit again."
    cases = ['case "$stamp_actual" in']
    for descriptor in ("missing", "invalid", "%s"):
        prefix = (f"Environment stamp mismatch: expected {record.spec.stamp[:12]}, actual {descriptor}; "
                  "command not started. Run rbox ensure ")
        limit = 300 - len(prefix) - len(suffix) - (10 if descriptor == "%s" else 0)
        box = record.spec.box
        if len(box) > limit:
            box = box[:limit - 3] + "..."
        detail = prefix + box + suffix
        verdict = json.dumps({"token": record.token, "detail": detail, "logged": True})
        pattern = "*" if descriptor == "%s" else descriptor
        cases.extend([f"{pattern})", f"    stamp_detail={shlex.quote(detail)}",
                      f"    stamp_verdict={shlex.quote(verdict)}", "    ;;"])
    return "\n".join([*cases, "esac"])


def stamp_check(record: Record) -> str:
    name = startup_path(Path(), record.token).name
    expected = record.spec.stamp.encode().hex()
    return f'''stamp_bytes=invalid
if [ ! -e "$HOME/.rbox/stamp" ]; then
    stamp_bytes=
elif [ ! -f "$HOME/.rbox/stamp" ] || [ ! -r "$HOME/.rbox/stamp" ]; then
    stamp_bytes=invalid
elif stamp_bytes=$(LC_ALL=C od -An -v -tx1 -N66 "$HOME/.rbox/stamp" 2>/dev/null); then
    stamp_bytes=${{stamp_bytes//[[:space:]]/}}
else
    stamp_bytes=invalid
fi
if [[ "$stamp_bytes" =~ ^(3[0-9]|6[1-6]){{64}}(0a)?$ ]]; then
    if [ "${{stamp_bytes:0:128}}" = {shlex.quote(expected)} ]; then
        stamp_actual=match
    else
        stamp_actual=
        for ((stamp_offset=0; stamp_offset<24; stamp_offset+=2)); do
            printf -v stamp_character '%b' "\\x${{stamp_bytes:stamp_offset:2}}"
            stamp_actual+=$stamp_character
        done
    fi
elif [ -z "$stamp_bytes" ]; then
    stamp_actual=missing
else
    stamp_actual=invalid
fi
if [ "$stamp_actual" != match ]; then
    {stamp_formats(record)}
    printf "$stamp_detail\\n" "$stamp_actual" >&2
    verdict="$HOME/.rbox/inbox/objects/{record.spec.id}/{name}"
    (umask 077; printf "$stamp_verdict" "$stamp_actual" > "$verdict.tmp" &&
        mv "$verdict.tmp" "$verdict")
    {component_note(record)}
    exit 1
fi'''


def finish(record: Record, code: int, launched: bool, cancelled: bool = False) -> None:
    if not 0 <= code <= 255:
        raise ValueError("Invalid attempt exit code")
    path = Path.home() / ".rbox/jobs" / record.spec.id
    from rbox.scheduling.records import remove_tmp
    remove_tmp(Path.home() / ".rbox", record.spec.id)
    before = ("STARTING", "RUNNING", "UNKNOWN") if launched else ("PREPARING",)
    if record.state not in before:
        return
    durable_write(path / "exit", f"{code}\n".encode())
    directory = Path.home() / ".rbox/inbox/objects" / record.spec.id
    from rbox.observation_state import measurements
    usage = {}
    try:
        usage = measurements(object_json((directory / f"usage-{record.token}.json").read_bytes()))
    except (OSError, ValueError, TypeError):
        pass
    durable_write(directory / "completion.json", json.dumps(
        {"token": record.token, "code": code, "launched": launched,
         "cancelled": cancelled, **usage}).encode())


def execute(record: Record) -> int:
    database = store()
    directory = database.path.parent / "objects" / record.spec.id
    try:
        with log_writer(directory) as lease:
            if lease is None:
                return 75
            current = database.get(record.spec.id)
            if current.token != record.token or current.state != "PREPARING" or current.detail:
                return 75
            path = directory / "attempt.sh"
            durable_write(path, script(record).encode())
            child = runner.spawn(["/bin/bash", str(path)], output=directory / "log",
                                 output_stream=lease)
            code = child.wait()
    except Exception as error:
        database.not_started(record.spec.id, record.token, startup_detail(error))
        return 1
    database.settle(record.spec.id, record.token)
    return code


def dispatch(operation: str, record: Record, arguments: list[str]) -> int:
    database = store()
    if operation == "register":
        pid = int(arguments[0])
        return 0 if database.transition(record.spec.id, record.token, ("PREPARING",), "PREPARING",
                                        pid=pid, boot=boot_id(), start=process_start(pid)) and \
            database.get(record.spec.id).cancel_requested_at is None else 75
    if operation == "guard":
        return 0 if record.state == "PREPARING" and record.cancel_requested_at is None else 75
    if operation == "start":
        return 0 if database.transition(record.spec.id, record.token, ("PREPARING",), "STARTING") else 75
    if operation == "running":
        return 0 if database.transition(record.spec.id, record.token, ("STARTING",), "RUNNING") else 75
    if operation == "outputs":
        if record.cancel_requested_at is not None and arguments == ["143", "1"]:
            return 0
        from dataclasses import replace
        from rbox.delivery.markers import store_markers
        from rbox.task_outputs.staging import snapshot
        markers = store_markers(database.path, read_only=True)
        snapshot(replace(record, instance=str(markers["instance"]), launch=str(markers["launch"])))
        return 0
    if operation == "finish":
        finish(record, int(arguments[0]), arguments[1] == "1", arguments[2:] == ["1"])
        return 0
    if operation == "execute":
        return execute(record)
    raise ValueError("Unknown attempt operation")


def main(arguments: list[str]) -> int:
    operation, key, token, *rest = arguments
    record = store().get(key)
    if record.token != token:
        return 75
    return dispatch(operation, record, rest)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
