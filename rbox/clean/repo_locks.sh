# Hold every configured repository lease across a cleanup callback.
# Each recursive redirection preserves the previous descriptor until the callback returns.
repo_lock_count=''
with_repo_locks() {
    if [[ -z "$repo_lock_count" ]]; then
        safe_path "$root/repo_slots" && safe_path "$root/slots" || return 0
        repo_lock_count=$(installed_repo_slots) || return 0
    fi
    safe_path "$root/locks" || return 0
    if (( already_locked )); then /bin/mkdir -p -- "$root/locks" || return 0; fi
    lock_repo_index "$1" 0 "$repo_lock_count" "${@:2}"
}

lock_repo_index() {
    local repo=$1 index=$2 count=$3 path
    shift 3
    if (( index == count )); then "$@"; return; fi
    if (( index )); then
        path="$root/locks/repo+$index+$repo.lock"
    else
        path="$root/locks/repo-$repo.lock"
    fi
    safe_path "$path" || return 0
    if [[ -f "$path" ]]; then
        lock_repo_next "$repo" "$index" "$count" "$@" 4<"$path"
    elif [[ ! -e "$path" ]]; then
        if (( already_locked )); then
            lock_repo_next "$repo" "$index" "$count" "$@" 4>>"$path"
        else
            lock_repo_index "$repo" "$((index + 1))" "$count" "$@"
        fi
    fi
}

lock_repo_next() {
    flock -n 4 || return 0
    lock_repo_index "$1" "$(($2 + 1))" "${@:3}"
}

clean_checkouts() {
    local repo
    safe_path "$root/work" || return 0
    for repo in "$root/work/"*; do
        [[ -d "$repo" ]] && safe_path "$repo" || continue
        [[ -z "$repo_scope" || "${repo##*/}" == "$repo_scope" ]] || continue
        with_repo_locks "${repo##*/}" clean_repo_checkouts "$repo"
    done
}

clean_targets() {
    local path name backed in_scope ignore_age=0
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
        with_repo_locks "$name" clean_repo_target "$path" "$name" "$backed" "$in_scope" "$ignore_age"
    done
}

clean_repo_target() {
    local path=$1 name=$2 backed=$3 in_scope=$4 ignore_age=$5 latest size
    if (( ignore_age )); then
        remove_item "$path" "target $name" 'stale cache'
        if (( ! dry_run )) && safe_path "$root/warm/$name"; then
            cleanup_path file "$root" "$root/warm/$name"
        fi
        return 0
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
}

clean_named_targets() {
    local name path
    select_jobs
    for name in ${named_targets[@]+"${named_targets[@]}"}; do
        path="$root/target/$name"
        if [[ ! -e "$path" && ! -L "$path" ]]; then
            note "target $name not found"
        elif ! safe_path "$path"; then
            note "skipped target $name: unsafe path"
        elif [[ ! -d "$path" ]]; then
            note "skipped target $name: not a directory"
        elif is_protected "$path" || is_protected "$root/work/$name"; then
            note "skipped target $name: in use by a job"
        else
            with_repo_locks "$name" clean_named_target "$path" "$name"
        fi
    done
}

clean_named_target() {
    local path=$1 name=$2
    remove_item "$path" "target $name" 'named'
    if (( ! dry_run )) && safe_path "$root/warm/$name"; then
        cleanup_path file "$root" "$root/warm/$name"
    fi
}
