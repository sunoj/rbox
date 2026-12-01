# Confinement, liveness and accounting helpers for the generated clean script.
# Sourced as text by clean.script; uses Bash and standard Linux utilities.
fail() { printf 'rbox: %s %s\n' "$box" "$*" >&2; exit 1; }
note() { printf 'rbox: %s %s\n' "$box" "$*"; }
[[ "$HOME" == /* ]] || fail 'HOME must be an absolute path'
[[ -d "$HOME/.rbox" && ! -L "$HOME/.rbox" ]] || fail 'refusing missing or symlinked ~/.rbox'
root="$(cd -- "$HOME" && pwd -P)/.rbox"
shopt -s nullglob dotglob

safe_path() {
    local path=$1 part current=$root
    [[ "$path" == "$root/"* ]] || return 1
    [[ "$path" != *$'\n'* && "$path" != *$'\r'* ]] || return 1
    path=${path#"$root/"}
    local -a parts
    IFS=/ read -r -a parts <<< "$path"
    for part in ${parts[@]+"${parts[@]}"}; do
        [[ -n "$part" && "$part" != . && "$part" != .. ]] || return 1
        current="$current/$part"
        [[ ! -L "$current" ]] || return 1
    done
}

normalize_path() {
    local path=$1 part current=$root
    [[ "$path" == "$root/"* && "$path" != *$'\n'* ]] || return 1
    path=${path#"$root/"}
    local -a parts
    IFS=/ read -r -a parts <<< "$path"
    for part in ${parts[@]+"${parts[@]}"}; do
        case "$part" in
            ''|.) continue ;;
            ..) [[ "$current" != "$root" ]] || return 1
                current=${current%/*} ;;
            *) current="$current/$part"
               [[ ! -L "$current" ]] || return 1 ;;
        esac
    done
    printf '%s\n' "$current"
}

mtime() { stat -c %Y -- "$1"; }
gib() { awk -v kib="$1" 'BEGIN {printf "%.1f GiB", kib / 1048576}'; }
disk() {
    local output
    output=$(df -Pk "$HOME") || fail 'disk probe failed'
    printf '%s\n' "$output" | awk 'NR == 2 {print $4, $5}'
}

remove_item() {
    local path=$1 kind=$2 reason=$3 size verb=removed
    if (( reclaim )); then reason=stale; fi
    safe_path "$path" && [[ -d "$path" ]] || fail "unsafe removal: $path"
    size=$(du -sk -- "$path")
    size=${size%%[[:space:]]*}
    if (( dry_run )); then
        verb='would remove'
    else
        safe_path "$path" || fail "unsafe removal: $path"
        cleanup_path tree "$root" "$path" || fail "unsafe removal: $path"
    fi
    estimated=$((estimated + size))
    selected+=("$path")
    note "$verb $kind ($(gib "$size"), $reason)"
}

was_selected() {
    local item
    for item in ${selected[@]+"${selected[@]}"}; do [[ "$item" != "$1" ]] || return 0; done
    return 1
}

# A failed or missing liveness record is uncertain, so retain it.
job_alive() {
    local job=$1 pid status=0 message
    if [[ -e "$job/pid" || -L "$job/pid" ]]; then
        safe_path "$job/pid" && [[ -f "$job/pid" ]] || return 0
        pid=$(cat -- "$job/pid") || return 0
        [[ "$pid" =~ ^[1-9][0-9]{0,9}$ ]] || return 0
        message=$(python3 -c 'import os, sys; os.getpgid(int(sys.argv[1]))' "$pid" 2>&1) && return 0
        [[ "$message" == *'No such process'* ]] || return 0
        return 1
    fi
    safe_path "$job/log" || return 0
    [[ ! -e "$job/log" && -f "$job/exit" ]] && return 1
    [[ -f "$job/log" ]] || return 0
    if [[ -n "$opener" ]]; then
        "$opener" "$job/log" >/dev/null 2>&1 || status=$?
        [[ "$status" != 1 ]]
    else
        [[ ! -f "$job/exit" ]]
    fi
}

protect_job() {
    local job=$1 directory repo known_repo=0
    if safe_path "$job/repo" && [[ -f "$job/repo" ]]; then
        repo=$(cat -- "$job/repo") || repo=''
        if [[ -n "$repo" && "$repo" != */* && "$repo" != . && "$repo" != ..
              && ! "$repo" =~ [[:cntrl:]] ]]; then
            protected+=("$root/target/$repo" "$root/work/$repo")
            known_repo=1
        else
            protect_all=1
        fi
    fi
    (( known_repo )) || protect_all=1
    if safe_path "$job/directory" && [[ -f "$job/directory" ]]; then
        directory=$(cat -- "$job/directory") || directory=''
        if [[ "$directory" == /* && "$directory" != *'/../'* && "$directory" != *'/./'*
              && "$directory" != */.. && "$directory" != */. && "$directory" != *$'\n'* ]]; then
            directory=$(cleanup_path resolve "$directory") || {
                protect_all=1
                note 'skipped protected data: job directory could not be resolved safely'
                return
            }
            protected+=("${directory%/}")
            return
        fi
    fi
    protect_all=1
}

is_protected() {
    local directory
    (( ! protect_all )) || return 0
    for directory in ${protected[@]+"${protected[@]}"}; do
        if [[ "$directory" == "$1" || "$directory" == "$1/"* || "$1" == "$directory/"* ]]; then
            return 0
        fi
    done
    return 1
}

safe_path "$root/lock" || fail 'refusing symlinked lock'
# The directory lock excludes job reservations before touching the box lock or targets.
if (( ! already_locked )); then exec 8<"$root"; fi
if (( already_locked )); then
    :
elif [[ -e "$root/lock" ]]; then
    [[ -f "$root/lock" ]] || fail 'refusing non-file lock'
    exec 9<"$root/lock"
else
    (( ! dry_run )) || fail 'dry-run requires an existing ~/.rbox/lock'
    exec 9>"$root/lock"
fi
