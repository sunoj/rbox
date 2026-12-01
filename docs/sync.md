<!-- How sync and exec copy a Git checkout to a box: history, submodules, edits, untracked files. -->
<!-- Companion to RUNNING.md; examples use fixture box names. -->
# Syncing a checkout

`sync` requires a committed HEAD. Without `--to` it writes to
`~/.rbox/work/<repo>/<HEAD>-<origin>`, where `<origin>` is the first 12 hex digits of the SHA-256
of the resolved local checkout path, so two worktrees at the same HEAD never share a remote
directory; `--to` names the directory exactly. Initial sync creates a temporary depth-1 clone locally and
streams its small Git bundle and shallow boundary. Later syncs query the remote HEAD and send
only `<remote HEAD>..HEAD` when that commit exists locally. An unchanged HEAD or a rewind to
an ancestor of a locally known remote HEAD sends no bundle, only the index and working-tree
patches; checkout still moves to the local HEAD. A missing or locally unknown remote HEAD starts a new
shallow snapshot. `--full` explicitly sends all history available locally, including when HEAD
is unchanged; a shallow source can only supply its available history. If Git reports missing bundle
prerequisites or an unavailable target commit on the box, sync logs the reason and retries once with
the same history as `--full`. A failed retry returns an error, and `exec` does not launch the job.
The box imports bundles with `git bundle unbundle`, so its `fetch.fsckObjects` and
`transfer.fsckObjects` settings do not apply to synced objects.

Initialised submodules travel at their checked-out HEAD, recursively and incrementally,
using the same shallow snapshot and bundle scheme. Uninitialised submodules are skipped;
sync warns with their paths and `git submodule update --init --recursive`, then continues.
Edits inside a submodule are not shipped; sync warns once per dirty submodule. Uncommitted gitlink
changes are not applied: a submodule HEAD differing from the superproject's committed
gitlink appears as a working-tree modification on the box.

Sync checks out the same detached HEAD remotely, then applies staged and unstaged edits; rbox
archives omit xattrs. Tracked deletions propagate and tracked `git status --porcelain` is preserved.
Untracked files are excluded by default. `sync --untracked` and `exec --untracked` also send files
listed by `git ls-files --others --exclude-standard`, marking them intent-to-add remotely (unstaged
additions, not staged files). Ignored files and every `target/` directory remain excluded;
repositories tracking `target/` files are rejected. Regular files and symlinks are supported;
untracked nested repositories and special files are rejected rather than copied recursively. Sync
holds the same build lock, resets previous index entries, and removes remote untracked files
(including ignored files) except `target/` before applying the new patches. This also removes files
left by previous intent-to-add edits: a later sync without `--untracked` removes the untracked
additions sent earlier. The local diagnostic prints the bundle size in bytes and destination;
transfer errors and timeouts include both values.
