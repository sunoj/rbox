# Removal of explicitly named ~/.rbox/target/<name> directories for clean --target.
# Ignores age and repo scope; keeps job protection, safe_path and the box lock.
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
            remove_item "$path" "target $name" 'named'
            if (( ! dry_run )) && safe_path "$root/warm/$name"; then
                cleanup_path file "$root" "$root/warm/$name"
            fi
        fi
    done
}
