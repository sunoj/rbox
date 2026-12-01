# Ordered cleanup selection under the inherited per-box lock.
# Uses safety.sh helpers; modifies only validated managed directories.
now=$(date +%s)
cutoff=$((now - max_age))
before=$(disk)
read -r before_free before_used <<< "$before"
[[ "$before_free" =~ ^[0-9]+$ && "$before_used" =~ ^[0-9]+%$ ]] || fail 'invalid disk probe'
estimated=0
protect_all=0
selected=() protected=() exited=() abandoned=()
if [[ -n "$protect_path" ]]; then
    case "$protect_path" in
        '~'|'') protect_path="$HOME" ;;
        '~/'*) protect_path="$HOME/${protect_path:2}" ;;
        /*) ;;
        *) protect_path="$HOME/$protect_path" ;;
    esac
    protect_path=$(cleanup_path resolve "$protect_path") || {
        note 'skipped all removals: protected path could not be resolved safely'
        exit 0
    }
    protected+=("$protect_path")
fi
if [[ -n "$protected_repo" ]]; then
    protected+=("$root/work/$protected_repo" "$root/target/$protected_repo")
fi
# Admission holds box SH: protect every live holder and waiting repo before any removal.
# Exclusive reclamation has no concurrent jobs and keeps its existing selection rules.
if (( already_locked )); then
    holder_paths=$(rbox_record protected) || { note 'holder probe failed; retaining all'; exit 0; }
    while IFS= read -r holder_path; do
        [[ -z "$holder_path" ]] || protected+=("$holder_path")
    done <<< "$holder_paths"
fi
opener=''
if command -v fuser >/dev/null 2>&1; then opener=fuser
elif command -v lsof >/dev/null 2>&1; then opener=lsof
fi
missing_tools=0

select_jobs() {
    local job name timestamp
    exited=() abandoned=()
    safe_path "$root/jobs" || { protect_all=1; return; }
    for job in "$root/jobs/"*; do
        name=${job##*/}
        [[ "$name" =~ ^[a-f0-9]{32}$ && -d "$job" ]] || continue
        if ! safe_path "$job" || ! safe_path "$job/exit"; then
            protect_all=1
            continue
        fi
        if job_alive "$job"; then
            protect_job "$job"
            if [[ ! -e "$job/exit" && ! -e "$job/pid" && -z "$opener" ]]; then missing_tools=1; fi
            continue
        fi
        if [[ -f "$job/exit" ]]; then
            timestamp=$(mtime "$job/exit")
            if (( timestamp < cutoff )); then exited+=("$job"); fi
        elif [[ ! -e "$job/exit" ]]; then
            abandoned+=("$job")
        fi
    done
}

clean_jobs() {
    local job date
    select_jobs
    for job in ${exited[@]+"${exited[@]}"}; do
        date=$(date -u -d "@$(mtime "$job/exit")" +%F)
        remove_item "$job" "job ${job##*/}" "exited $date"
    done
    for job in ${abandoned[@]+"${abandoned[@]}"}; do
        remove_item "$job" "job ${job##*/}" 'process gone'
    done
    if (( missing_tools )); then note 'skipped jobs without pid: fuser/lsof unavailable'; fi
}

clean_sync() {
    local path timestamp
    [[ -z "$repo_scope" ]] || return 0
    for path in "$root/"sync.*; do
        [[ -d "$path" ]] || continue
        safe_path "$path" || continue
        is_protected "$path" && continue
        if [[ "${path##*/}" == sync.task-* ]]; then
            safe_path "$path/lock" || continue
            if [[ -f "$path/lock" ]]; then
                exec 5<"$path/lock" || continue
            elif [[ ! -e "$path/lock" ]]; then
                if (( already_locked )); then
                    exec 5<"$root" || continue
                else
                    exec 5<&8
                fi
            else
                continue
            fi
            if ! flock -n 5; then
                exec 5<&-
                continue
            fi
        fi
        timestamp=$(mtime "$path")
        if (( timestamp < now - 3600 )); then
            remove_item "$path" "sync ${path##*/}" 'older than 1h'
        fi
        if [[ "${path##*/}" == sync.task-* ]]; then exec 5<&-; fi
    done
}

checkout_mtime() {
    local path=$1 file latest value git_dir line
    latest=$(mtime "$path") || return 1
    safe_path "$path/.git" || return 1
    git_dir="$path/.git"
    if [[ -f "$git_dir" ]]; then
        IFS= read -r line < "$git_dir" || return 1
        [[ "$line" == 'gitdir: '* && "$line" != *$'\r'* ]] || return 1
        git_dir=${line#gitdir: }
        [[ "$git_dir" == /* ]] || git_dir="$path/$git_dir"
        git_dir=$(normalize_path "$git_dir") || return 1
        safe_path "$git_dir" && [[ -d "$git_dir" ]] || return 1
    elif [[ -e "$git_dir" && ! -d "$git_dir" ]]; then
        return 1
    fi
    for file in "$git_dir/HEAD" "$git_dir/index"; do
        safe_path "$file" || return 1
        if [[ -e "$file" ]]; then
            [[ -f "$file" ]] || return 1
            value=$(mtime "$file") || return 1
            if (( value > latest )); then latest=$value; fi
        fi
    done
    printf '%s\n' "$latest"
}

clean_checkouts() {
    local repo
    safe_path "$root/work" || return 0
    for repo in "$root/work/"*; do
        [[ -d "$repo" ]] && safe_path "$repo" || continue
        [[ -z "$repo_scope" || "${repo##*/}" == "$repo_scope" ]] || continue
        if (( already_locked )); then
            safe_path "$root/locks/repo-${repo##*/}.lock" || continue
            /bin/mkdir -p -- "$root/locks"
            exec 4>"$root/locks/repo-${repo##*/}.lock" || continue
            if ! flock -n 4; then
                exec 4>&-
                continue
            fi
        fi
        clean_repo_checkouts "$repo"
        if (( already_locked )); then exec 4>&-; fi
    done
}

clean_repo_checkouts() {
    local repo=$1 path latest
    if [[ -e "$repo/.git" || -L "$repo/.git" ]]; then
        case "${repo##*/}" in main|master) return 0 ;; esac
        is_protected "$repo" && return 0
        latest=$(checkout_mtime "$repo") || return 0
        if (( latest < cutoff )); then
            remove_item "$repo" "checkout ${repo##*/}" 'stale checkout'
        fi
        return 0
    fi
    for path in "$repo/"*; do
        [[ -d "$path" ]] && safe_path "$path" || continue
        case "${path##*/}" in main|master) continue ;; esac
        is_protected "$path" && continue
        latest=$(checkout_mtime "$path") || continue
        if (( latest < cutoff )); then
            remove_item "$path" "checkout ${repo##*/}/${path##*/}" 'stale checkout'
        fi
    done
}

has_checkout() {
    local repo=$1 path
    was_selected "$repo" && return 1
    safe_path "$repo" || return 0
    [[ ! -e "$repo/.git" && ! -L "$repo/.git" ]] || return 0
    for path in "$repo/"*; do
        if [[ -d "$path" || -L "$path" ]] && ! was_selected "$path"; then return 0; fi
    done
    return 1
}

# A target with no work/<name> is orphaned; --orphans makes it eligible regardless of repo_scope.
# An unsafe work/ (e.g. a symlink) leaves every target backed, so nothing is classified orphaned.
clean_targets() {
    local path name latest size backed in_scope ignore_age=0
    [[ "$level" == cache || "$level" == target ]] || return 0
    [[ "$level" == target ]] && ignore_age=1
    safe_path "$root/target" || return 0
    for path in "$root/target/"*; do
        [[ -d "$path" ]] && safe_path "$path" || continue
        name=${path##*/}
        backed=1 in_scope=1
        if safe_path "$root/work" && [[ ! -e "$root/work/$name" && ! -L "$root/work/$name" ]]; then
            backed=0
        fi
        [[ -z "$repo_scope" || "$name" == "$repo_scope" ]] || in_scope=0
        (( in_scope || (ignore_age && all_targets) || (orphans && ! backed) )) || continue
        is_protected "$path" && continue
        is_protected "$root/work/$name" && continue
        if (( ignore_age )); then
            remove_item "$path" "target $name" 'stale cache'
            if (( ! dry_run )) && safe_path "$root/warm/$name"; then
                cleanup_path file "$root" "$root/warm/$name"
            fi
            continue
        fi
        latest=$(find "$path" -xdev -exec stat -c %Y -- {} + | awk 'BEGIN {m=0} $1>m {m=$1} END {print m}')
        if (( latest < cutoff )) && { (( all_targets )) || ! has_checkout "$root/work/$name"; }; then
            if (( backed )); then
                remove_item "$path" "target $name" 'stale cache'
            else
                remove_item "$path" "target $name" "orphaned: no work/$name"
            fi
            if (( ! dry_run )) && safe_path "$root/warm/$name"; then
                cleanup_path file "$root" "$root/warm/$name"
            fi
        elif (( in_scope )); then
            size=$(prune_target "$name")
            estimated=$((estimated + size))
        fi
    done
}

if (( expired_only || reclaim )); then
    select_jobs
    if (( reclaim )); then reclaim_targets task-work; fi
    reclaim_targets expire
    if (( reclaim )); then
        clean_task_work
        clean_jobs
        clean_sync
        clean_bases
        clean_checkouts
        if (( before_free < min_free )); then
            reclaim_targets pressure-started
        else
            reclaim_targets pressure
        fi
    fi
elif (( ${#named_targets[@]} )); then
    clean_named_targets
else
    clean_task_work
    clean_jobs
    clean_sync
    clean_bases
    clean_checkouts
    clean_targets
fi
after=$(disk)
read -r after_free after_used <<< "$after"
[[ "$after_free" =~ ^[0-9]+$ && "$after_used" =~ ^[0-9]+%$ ]] || fail 'invalid disk probe'
freed=$((after_free - before_free))
if (( freed < 0 )); then freed=0; fi
verb=freed
if (( dry_run )); then verb='would free'; freed=$estimated; fi
if (( ! reclaim )); then
    note "$verb $(gib "$freed"); disk $(gib "$after_free") free ($after_used used)"
fi
