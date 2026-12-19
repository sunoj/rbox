<!-- Running jobs, repository target selection and managed disk cleanup. -->
<!-- Companion to README.md; examples use fixture box names. -->
# Running and cleanup

## Running work

`pick` filters by all requested `--tool NAME` values and exclusions; unknown tools fail with a reason.
It drops unresolved/offline boxes and probes the rest concurrently as the build user, with 10-second timeouts.
Reset replacements rank after measured boxes; read-only admin probes check the build user's writer.
Only absent or strictly owned records show `RESET: auto-ensure on next use`; present corrupt, old-format
or foreign records show `FOREIGN STAMP: run rbox ensure explicitly`, also when ownership is unreadable.
Timestamps grant no overwrite authority. Owned stale stamps show `STALE: auto-ensure on next use`.
A reset box whose stamp and foreign writer record both equal this client's expected stamp also shows
RESET: its next use adopts it (records identity, marks it ensured, runs `after_ensure`) with no bootstrap
and no stamp or writer-record write; the writer record must name host, user and config hash.
Because reset boxes rank last, `pick` and automatic selection for `run`, `sync` and `exec` start a
detached `rbox heal <box>` for each `RESET: auto-ensure on next use` box they skip; foreign stamps
never heal. One heal runs per box; a failure waits 30 minutes. Logs: `$XDG_STATE_HOME/rbox/heal/<box>.log`.
Other failed probes drop that box; `df -Pk` drops boxes below `min_free_gib` (default 10 GiB).
Eligible boxes rank by: non-reset, warm-cache affinity, `[scheduling.preferred]` affinity, idle,
matching stamps, lower integer `priority` (default 0), lower one-minute load/`nproc`, more free disk,
then config order. Both affinities require a repository and an idle box or estimated wait within
`[scheduling].wait_budget` (default 1200 seconds). Warm affinity requires priority at most the lowest
among idle non-reset candidates; with none idle, that limit is omitted. Preferred affinity has no
priority limit. Stderr reports each candidate's tools, normalized load, stamp state and priority.
Stdout contains one box name; no eligible box exits 1 with a stderr reason. Busy boxes can win.
Selection reserves nothing; the normal per-box lock governs work.

```sh
box=$(rbox pick --repo . --tool rust --exclude box-b) || exit 1
rbox ensure "$box" --lock-timeout 60 || exit 1
task=$(rbox submit "$box" . --untracked -- cargo test) || exit 1
printf '%s\n' "$task" # Preserve this ID before delivery or observation.
rbox task "$task" # Records the frozen HEAD and payload hash locally.
rbox resume "$task"
rbox task "$task" --wait --timeout 120
rbox task-log "$task"
```

Without `--repo` in `pick` (or `auto` as the box for `run`/`sync`/`exec`), no affinity applies;
`submit` takes an explicit box, so pick with `--repo` first; optional [wake hooks](WAKE.md) run after selection.
`auto` selection for `run`/`sync`/`exec` applies no tool filter.

[Durable observation](TASKS.md) never cancels work; identity replacements need ensure, then a query.
Queries use ≤60 s or half the window, 1–5 s backoff; `observed_at`/`observation_age_s`: success (null: none).
`rbox tasks [--box B] [--repo R] [--state S] [--limit N] [--json]` lists local tasks without a connection.
`resume --box` with the current box continues delivery; another box rebinds only provably undelivered tasks.
`task-discard` retains payloads and refuses receipts, uncertain uploads and older-client bindings.
Upload progress shows bytes and transport; admission supports older payloads and cleanup skips locked partials.

`run` executes `cmd` under `nohup … & disown` in `remote-dir`, with `CARGO_BUILD_JOBS`,
`CARGO_TERM_COLOR=never` and a clean, small environment (`env -i` plus an explicit PATH and the
build user's `HOME`, `USER`, and `LOGNAME`), writes
`~/.rbox/jobs/<job>/log` and an `exit` file. The shell owns box, repo and slot leases; commands
inherit none. Unused slot descriptors close on acquisition. On exit or termination, remaining command-group
processes get TERM then KILL after 0.2 s; leases close before the exit file. Jobs survive client disconnects.
Each job gets `TMPDIR=~/.rbox/jobs/<job>/tmp`, avoiding shared temporary files left by other users.
New jobs also record their worker `pid` and physical working `directory` for cleanup protection.

For a diagnostic against an existing managed checkout, `run` starts without syncing:

```sh
job=$(rbox run box-a --dir '~/.rbox/work/demo/checkout' --repo demo -- git status --short)
rbox wait box-a "$job" --timeout 120
rbox log box-a "$job"
```

| Legacy job command | Behavior |
|---|---|
| `rbox cancel <box> <job> [--timeout S]` | Cancel a running job or a live queued waiter; default 30 s |
| `rbox wait <box> <job> [--timeout S]` | Observe completion; cancellation returns 79 |
| `rbox log <box> <job> [--tail N]` | Read the log and show a cancelled terminal state |

Only the short client hostname recorded at launch may cancel a legacy job. Refusals name the
holder and age; jobs from older clients without an owner record are refused as `unknown`.
Hostnames prevent accidental cancellation between clients sharing the remote account; they are
not credentials. A waiting launch prints its job ID to stderr. Cancellation while waiting or
in admission stops the launcher and writes an ordinary completed job directory, with log line
`rbox: job <id> cancelled before start`; the launcher returns 79. Admission is never
interrupted, so a cancel during admission takes effect when admission returns; past the cancel
deadline, `rbox cancel` exits 1, and a repeated cancel reports 79. After directory creation,
requests are recorded in its cancel file and consumed by the worker before its command starts.
Repeating cancel re-sends TERM while the worker drains; a finished job reports its result unchanged.

The worker receives TERM after its recorded process start identity is verified. Its supervisor
continues the command group, sends TERM, waits up to 0.2 s, then sends KILL. The worker releases
leases after draining and publishes `cancelled` before the exit record. Children that leave the
command's process group can survive this drain. Observation timeouts continue to cancel nothing.

| Legacy cancellation exit code | Meaning |
|---|---|
| `0`–`255` | Finished job's original exit code, except a cancelled state returns 79 |
| `75` | Cancel requested; completion was not observed before the cancel deadline |
| `77` | Cancellation refused because the submitting host differs or is unknown |
| `79` | Cancelled, including a queued waiter cancelled before start |

`wait` and `exec` also return 79 for a cancelled job; the worker's shell exit record remains 143.
An `exec --result-file` result uses phase and reason `cancelled`, with command exit 143
for a running command and no command exit for a launch cancelled before start.
Cleanup removes cancelled job directories using the ordinary completed-job retention threshold.

Choose the existing directory and its repository explicitly; this executes its current contents.
Normal validation, trust admission (including low-trust repository/environment allowlists and
command scanning), ensure, locking and disk admission still apply. `exec` always syncs first;
its wait timeout does not bound the preceding sync.

For repeated legacy sync across commits, use a stable explicit destination:
`rbox sync box-a . --to '~/.rbox/work/demo/checkout'`. On normal-trust boxes, a known previous
HEAD permits an incremental `previous..HEAD` bundle; identical HEAD needs no bundle.
Missing prerequisites can require a full-history retry. Low-trust sync deliberately uses a
scanned depth-one snapshot, without transferring history. The default HEAD-specific destination
keeps checkouts isolated; choosing a stable destination opts into reusing that checkout.
The managed `work/<repo>/<checkout>` layout participates in scoped cleanup:
`rbox clean box-a --repo demo --dry-run` previews safe, age-based cleanup with job protection
and `main`/`master` retention. Arbitrary paths outside `~/.rbox` are outside cleanup scope;
`--target demo` removes only the shared target and warm stamp, never the checkout.

For CI callers, `exec` performs sync, run and wait in one invocation, printing the job id to
stderr and new log bytes to stdout every two seconds. It drains the final log before returning
the command's unchanged exit code. `--timeout` bounds waiting after launch (default 3600 seconds).
On timeout it exits 124 and prints `rbox: job <id> still running after S s; the job continues on
the box`. Use `rbox wait <box> <id>` to wait again. `wait` uses the same timeout diagnostic.
Completed job logs end with `rbox: job <id> exited with code N`; a wait timeout does not append
this line, distinguishing a running job from a command that itself exits 124.

If a detached job's box goes offline or changes identity before reporting completion,
`wait` and `exec` wait up to **15 minutes** for reconnection, checking Tailscale status with
backoff from 1 to 30 seconds. After any identity change, a completed or still-running original
job is read or resumed without replay, retaining its own exit code. Recovery never syncs,
ensures or launches a replacement job. If the original job is missing, its state cannot be
read, or reconnection expires, recovery exits **76** with:
`box lost mid-job; job state unknown or lost; NOT rerun — re-run the command if it is safe to repeat`.
A lost job may have produced external effects before its box disappeared; repeat the command
only when it is safe. `log` always reads the original job's log.
`run` still returns immediately with its detached job ID; recovery occurs when it is observed.
Recovery needs a live Tailscale peer map and the launcher's local identity record. Inside an
agent sandbox whose Tailscale CLI cannot reach its daemon, `run`, `exec`, `sync`, `wait`, `log`
and `fetch` are refused before any remote command or recovery (exit 75, `needs a live Tailscale
peer map; inside a sandbox use rbox submit/resume`); a job launched earlier keeps running and can
be observed again from outside the sandbox. Use `submit`/`resume`/`task` there. Unobserved jobs are not monitored in the
background. No local sync source or command replay record is kept.

Automatic ensure/prune refuses multiple online matching peers or deletion of an online device
and requests manual `rbox ensure <box>`. Manual ensure retains its explicit cleanup behavior.
A healthy box with an outdated environment stamp runs the same locked ensure automatically
only if its remote writer record matches this client's host, user, config hash and rbox revision.
Shared local `ensure_stamp` history does not establish ownership. Stamps hash named installed
components, independent of rbox version and bootstrap admin. Ensure writes their 12-hex hashes to
`~/.rbox/stamp-components.json` under the stamp lock; HiBoss secrets contribute a keyed digest.
Mismatches show prefixes and `differs: packages, hiboss`; older boxes show prefixes only. Foreign or
unrecorded stamps refuse automatic ensure: `box was ensured by a different rbox/hiboss configuration`.
Missing-task `resume` checks identity, generation and the frozen stamp before fencing/uploading.
See [delivery preconditions](TASKS.md) for ownership, frozen/current/box diagnostics and lock timeouts.
RESET retains automatic restoration, but a foreign writer published after reset detection is refused,
including a writer change while waiting for the lock. Run explicit ensure for foreign stamps.
Uninitialized submodules, including nested gitlinks, warn with their paths and the exact command
`git submodule update --init --recursive`; sync continues and skips them. Initialize them locally
so their committed snapshots can travel without requiring remote repository credentials.
The wait timeout applies to each observation; reconnection adds its own budget.
The identity-change guard still aborts a reset during sync or any other individual operation.

Jobs take reservation SH → box SH → repository leases EX → first free slot EX (`locks/slot-<i>.lock`).
Durable tasks take one repository lease each. `sync`, `exec` and `run` take every lease for the
repository and release any partial acquisition before retrying.
In `[[box]]`, `slots` limits total jobs and `repo_slots` limits concurrent durable tasks per repository.
Both default to 1. Set `repo_slots = 3` to let three durable tasks overlap on a box with at least three slots.
Both values must be positive integers and `repo_slots` must be at most `slots`.
Enable or change `repo_slots` with `rbox ensure <box>` on an idle box with no queued or running receivers.
The first repository lease uses `locks/repo-<repo>.lock`; additional leases use
`locks/repo+<i>+<repo>.lock` for indices starting at 1. Ensure writes capacity under box EX.
Matching-stamp ensure is lock-free. For CPU-bound workloads, size for `slots * jobs ≈ cores`.
`--lock-timeout` defaults to 3600 seconds; box/repo/slot acquisition shares one deadline (zero is immediate).
Run/sync/exec announce blocking holders before waiting; timeout exits 75 with every holder's ID, repo, slot and age.
The maintenance reservation and box lock each use `--lock-timeout`; they do not share
one total deadline. With contention at both locks, their waits can add up, and the
remote command timeout can expire first (`run` allows `--lock-timeout` plus 30 seconds).
Pre-queue maintenance scans also consume that remote command deadline.
Durable tasks use separate task worktrees and share per-repository caches such as
`~/.rbox/target/<repo>` and its warm-cache record. Cleanup needs every repository lease before
removing a shared cache or checkout.
A waiting `rbox ensure` or non-dry-run `rbox clean` goes ahead of queued jobs and tasks: until a
waiter wins a slot, a live maintenance waiter makes it drop its reservation, box and repo leases,
so maintenance starts when the running jobs finish. Yielded waiters keep their state and their
original `--lock-timeout` deadline, then resume in lock order. `clean --dry-run` does not yield.
Jobs are subject to a disk space admission gate; if the box has less than the configured minimum free GiB, sync and run commands will refuse to start and exit 69.
On refusal, the largest managed targets are listed with sizes, last-change timestamps and
exact `rbox clean <box> --target <name>` commands.

`[scheduling].target_cap_gib` is a positive integer (default 60), applied separately to
each `~/.rbox/target/<repo>`. Set overrides in `[scheduling.target_caps]`, for example
`demo = 12` for a smaller repository; omitted repositories use the default cap.
Before queueing a sync or run, an idle box reclaims an
oversized repo target: Cargo profile incremental directories first, then stale hash-named
executables in profile `deps` directories, then the remaining repo cache if still over the cap.
It invalidates that repo's warm stamp after reclamation.
Incremental cleanup selects only `<target>/<profile>/incremental` and
`<target>/<triple>/<profile>/incremental`, including custom profiles.
When free disk is below `min_free_gib`, maintenance also reclaims incremental data and stale executables
from the requested repo if its target is the largest eligible target on the box
(ties qualify). A symlinked `~/.rbox/target`, a symlinked repo target, and targets
containing a directory on another filesystem are skipped by maintenance and the cap check; jobs
continue with the existing disk admission rule. Cleanup never follows those symlinks.
Targets with unsafe maintenance metadata are also skipped by maintenance.
The remaining cache is reset only if it still exceeds the repo cap;
if disk is still short, normal admission cleanup and refusal apply. Maintenance
does not delete another repo's target to make room for this one.
Jobs reserve a shared maintenance lock before waiting for the box lock and retain it
through completion; idle cap maintenance, manual target cleanup and the hourly loop also require
exclusive reservation access. The hourly loop skips while a job holds or waits for the box
lock; manual cleanup waits as above. Admission holds box SH, skips live holder/waiter repos and takes each candidate repo lock
non-blockingly across deletion, skipping busy repos. Exclusive reclamation reclaims freely. Queued jobs recheck
the cap after acquiring the box lock; an oversized target produces a warning and the
job continues. Cleanup waits for an idle admission. Exit 69 remains reserved for
`min_free_gib` disk refusal. Admission also reclaims other repositories as described below.
This cache cap is enforced only during idle maintenance. A single running command
can exceed it and exhaust disk space; a continuously busy box can remain over cap
until the queue drains. `min_free_gib` retains its existing admission meaning. Custom target paths
supplied through `--env` are outside this cap.

`rbox fetch box-a '~/result' ./downloads/` resolves directory symlinks; trailing `/` needs an existing directory.
Archive roots must match the requested basename (except `~`); names are claimed exclusively, even without hard
links. `--force` replaces regular files only. A file that changes while archived fails (`file changed as we read
it`). Fetch omits xattrs and takes no lock: keep the job alive or copy artifacts out of target under lock.

Repeat `--env KEY=VALUE` on `run` or `exec` to export values to the command. Names must match
`^[A-Z_][A-Z0-9_]*=`; values are passed literally, and later assignments win. For example:

```sh
rbox exec box-a . --to '~/.rbox/work/demo-release' \
  --env CARGO_TARGET_DIR=/home/builder/.rbox/target/demo -- cargo build --release
```

Quote a remote tilde path (`--to '~/.rbox/work/demo-release'`) to prevent local shell expansion.
Choose a shared target directory under the configured build user's home for each repository.
Rbox defaults `CARGO_TARGET_DIR` to `~/.rbox/target/<repo>`; `--env` can override it.
After materialising a checkout (including the no-bundle reuse path), sync sets tracked-file mtimes to the sync time so cargo does not reuse another checkout's artifacts from that shared target.

`run` keys its warm-stamp and queue records by repository: `--repo` if given, else the
`work/<repo>` segment of `--dir ~/.rbox/work/<repo>/<checkout>`, else the repository containing
the local working directory (`git rev-parse --git-common-dir`, so a Git worktree keys by the main
repository rather than its branch directory). Outside any repository the working directory's
basename is the key. `run` has no local source argument, so a flat `--dir ~/.rbox/work/<name>`
keys by the repository containing the local working directory and warns when that repository's
name differs from `<name>` (pass `--repo` if the checkout belongs to another repository); outside
any local repository it keys by `<name>` and warns that the layout gets its own cold `target/<name>`.
`sync` and `exec` key by their local source argument instead.
`sync`, `exec`, `pick --repo` and `clean --repo` derive the key from a local path the same way,
so the checkout under `work/<repo>`, the lock and the warm stamp agree for one repository.

## Reclaiming disk

Disk reclamation runs automatically on every box, including boxes too full for `pick`.
Admission holds box SH and protects live repos; the detached hourly loop uses the same routine under box EX:

1. If free space is below `min_free_gib`, remove eligible terminal `task-work/<id>`
   checkouts oldest first until free space reaches 1.5 times the floor. Age uses the newest
   checkout, result, acknowledgement or log mtime (only checkout and log without a callback).
   Locked, running, unknown, unacknowledged callback tasks
   and incoming task checkouts are retained. Inbox logs and result records stay intact.
2. Remove expired `target/<repo>` directories and their `warm/<repo>` records. A recorded
   `expires` must be strictly earlier than now. Legacy records without expiry, and targets
   that have never finished a job, expire one day after the newest mtime in the target tree.
3. Run safe cleanup across all repositories using the retention rules below. The hourly loop
   also expires terminal task checkouts and frozen inputs above the floor; admission skips
   this age-based task cleanup because it already holds the box lock.
4. If free space remains below `min_free_gib`, prune stale executables in every eligible target,
   then evict whole targets least-recently-used first until free space reaches 1.5 times the floor
   or no eligible target remains. LRU uses warm `finished`, falling back to the newest target mtime.

Admission protects the incoming repository and physically resolved directory throughout this
routine, including directory aliases through symlinks, `.` and `..`. If a protection path cannot
be resolved safely, the routine skips all removals and reports why. Admission retains exit 69
when space is still below the floor. `[[box]] min_free_gib` overrides the scheduling
floor for that box in `pick`, admission and the hourly loop; otherwise `[scheduling].min_free_gib`
defaults to 10. Existing idle maintenance still applies the per-repository cap before admission.
Each automatic removal prints its size and reason: `expired`, `stale` or `pressure`.
Pressure task-work removal reuses the safe cleaner's acknowledgement, log lock, quarantine and
identity checks. Above the floor, the hourly loop expires task-work after one day; pressure
cleanup leaves crash quarantines to safe cleanup.
Receiver result-capacity admission separately runs terminal checkout and frozen-input cleanup
for at most 30 seconds without taking the build lock or a SQLite write transaction. It bypasses
age only, retains all tasks declaring outputs (fetches have no cleanup lease), and rechecks the
configured floor plus the 8 MiB result reserve. Refusal reports both byte counts.

Safe cleanup can reclaim a terminal task without a result callback once its checkout and log
exceed the retention age, without acknowledgement. This includes low-trust boxes and submissions
made with no receiver configured. Pressure cleanup bypasses the age cutoff. The task record and
log are kept; tasks with a callback still require acknowledgement.

See [the hourly loop lifecycle](docs/reclamation-loop.md) for installation, ensure-time restart
and reboot behaviour. The build user owns the lifecycle files and lifetime lock; no init system is required.
Matching stamps remain; dead loops restart. Loops `exec` at the next wake after installed `GC_VERSION` changes.

`run`, `exec` and `submit` accept `--cache-ttl DURATION`: `<N>d` or `<N>h`, with nonnegative
integer N. The default is `[scheduling] cache_ttl = "1d"`. Completion records
`expires = max(existing expires, finish time + ttl)` in `warm/<repo>` on success or failure.
A short TTL cannot shorten a longer recorded lease. Zero permits expiry after completion;
pressure eviction can reclaim an eligible cache before its TTL ends. Durable submissions freeze
their TTL; a legacy spec missing that field uses one day. Every completed job or task removes
`jobs/<id>/tmp` immediately while retaining its log, exit code and other records.

`rbox clean box-a` defaults to `--level safe --older-than 1d`, across **all repositories**.
Use explicit `--older-than`, `--cache-ttl` or configured `cache_ttl` overrides when longer retention
has a stated reason. Existing recorded cache leases remain valid until their recorded expiry.
Pass `--repo PATH` or `--repo NAME` to scope safe/cache cleanup. `--expired` runs only the
expiry step above, across all repositories, with optional `--dry-run`; it does not remove
jobs, checkouts or unexpired pressure candidates and cannot be combined with scope/level options.
Manual safe cleanup removes these managed artifacts:

- Terminal `task-work/<id>` and `inbox/objects/<id>/input` older than one day by default,
  also expired by the hourly loop. Each directory and its log must be older than the cutoff;
  callback tasks additionally require old, matching result and acknowledged delivery records.
  Running, UNKNOWN and log-locked tasks stay retained. Input expiry uses a descriptor-pinned
  rename into a private quarantine, as does checkout cleanup. Only checkouts are pressure-evicted.
  Dry runs report both classes. Fetch declared outputs before checkout expiry or pressure eviction.

The inbox runtime, log, spec, digest, completion and result records, and journal have no automatic
TTL. The measured 393-task inbox (2026-11-09) held 7.0 GiB of inputs, 0.5 GiB of runtimes and
27 MB of logs (8.0 GiB total); 12 task checkouts used 4.2 GiB. Runtimes are retained because live
supervisor, coordinator and result-sender services execute from them even after their task ends.
Records preserve inspection, deduplication and original outcomes. Other safe classes follow:

1. Completed `jobs/<id>` directories whose `exit` file is older than the threshold,
   including their retained logs and other records; per-job tmp was already removed at completion.
2. Abandoned job directories without an `exit` file, once their recorded PID is gone.
   Without a PID, cleanup checks whether any process has the job log open using `fuser`
   or `lsof`. If neither is installed, this class is skipped with a diagnostic. There is
   no age threshold for confirmed abandoned jobs. Invalid or uncertain process records
   are retained; live jobs are retained even if an exit file exists.
3. `sync.*` temporary directories older than one hour, independent of `--older-than`.
4. `work/<repo>/<checkout>` directories whose newest directory, Git `HEAD`, or Git index
   mtime is older than the threshold. Checkouts named `main` or `master`, and checkouts
   used by live or uncertain jobs, are retained. If such a job has no usable repository identity
   or working directory record, cleanup conservatively retains all checkouts, sync temps and
   targets, regardless of where its recorded cwd is.

`--level cache` performs all safe steps, then prunes stale executables from idle targets,
regardless of age or remaining checkouts. In each `<profile>/deps` or
`<triple>/<profile>/deps`, executables matching `<name>-<16 hex>` (optionally `.exe`)
are grouped by name; the newest mtime is retained, including ties. Older copies and
their matching `.d` files are removed. Libraries (`rlib`, `rmeta`, and shared libraries)
are retained because multiple feature sets can be current simultaneously. Pruning uses
the exclusive idle lock, reports freed GiB, and supports `--dry-run` without deletion.
Existing `--repo` scoping applies.

Manual cache cleanup also removes `target/<repo>` directories whose
repo has no remaining checkout under `work/<repo>`. The newest mtime anywhere in the target
directory must also be older than `--older-than`. A target with no `work/<name>` at all is
reported as `orphaned`. That is also the normal state of a target used through `exec --to
<custom>` or `run --repo X --dir <elsewhere>`. All repos are in scope by default; when `--repo`
is supplied, `--level cache --orphans` also considers out-of-scope orphans, still subject to
`--older-than`, job and lock-holder protection.
Orphans typically come from callers passing `--repo <worktree basename>`; `--repo <path>` resolves
a worktree path to its main repository instead. `--level cache --all-targets` additionally
allows old targets for repos that still have checkouts; job protection and the age threshold
still apply. `--all-targets` and `--orphans` are rejected with the safe level.

`--level target` performs all cache steps, then removes `target/<repo>` regardless of age
and of remaining checkouts, along with `warm/<repo>`. Scope is required: an explicit `--repo`
selects one repo, or `--all-targets` selects every
repo's shared target. Job protection, protect paths and symlink safety still apply.
`--all-targets` is rejected with the safe level. Target-level cleanup always acquires
the per-box lock.
`--target NAME` (repeatable) removes exactly the named `target/NAME` directories and their
`warm/NAME` stamps, and nothing else: no jobs, sync temps, checkouts, executable pruning or other
targets. Naming a target is the explicit intent, so it implies `--level cache` and ignores
`--older-than` and `--repo`; it is rejected with `--all-targets` or `--orphans`. Names that are
empty or contain `/` or `..` are rejected before anything runs. The box lock is held as usual; a
name used by a live or uncertain job, a symlink, or a non-directory is skipped with a reason, and
a missing name is reported without stopping the others.

The managed checkout layout is `work/<repo>/<checkout>`: for example, sync with
`--to '~/.rbox/work/demo/task'`. A flat checkout such as `work/demo` (one containing `.git`)
is evaluated as a single checkout under the same age and protection rules; its subdirectories
are never selected separately. While it is retained it backs that repo's target.
Cleanup skips detected symlinked categories, candidates and Git metadata. Before each deletion,
it revalidates the exact path and its ancestors and anchors removal to directory descriptors
opened without following symlinks. Concurrent ancestor replacement cannot redirect deletion;
nested symlinks are unlinked without following them. Gitfiles are supported only when their
Git directory stays inside `~/.rbox` without traversing symlinks. Anything
outside `~/.rbox`, including other users' `/tmp` files and other home directories, is out of
scope by design. Cleanup refuses to run if `~/.rbox` is missing or is a symlink.

```sh
rbox clean box-a --dry-run
rbox clean box-a --expired --dry-run
rbox clean box-a --level cache --older-than 14d
rbox clean box-a --level target --repo demo
rbox clean box-a --level target --all-targets --dry-run
rbox clean box-a --target old-branch --target other-branch --dry-run
rbox submit box-a . --cache-ttl 2h -- cargo test --locked
```

Every run holds the same per-box `flock` as jobs and sync for the entire operation.
`--lock-timeout` defaults to 60 seconds; zero makes an immediate attempt. Lock contention
exits 75. Cleanup does not interrupt a running build: retry after it releases the lock.
`--dry-run` acquires the lock and reports `would remove` without changing files; it requires
an existing `~/.rbox/lock` so it need not create one. Both modes exit 0 on completion.

Each removal reports its size and reason. The final summary reports the increase in free
space measured by `df -Pk "$HOME"` before and after cleanup, followed by current free GiB
and percentage used. Other filesystem activity can affect that measured increase. Dry-run
reports estimated reclaimable size and simulates checkout removal when selecting targets.
Online=false peers first get one shared SSH `true` probe (5 s connect, 10 s total). Failure reports
`offline (tailnet-offline)` without retry; success permits execution and panel metrics. Online=true
adds no probe. `pick` conservatively excludes Online=false peers. `list` and `status` probe in
parallel (10 s, one 20 s timeout retry after admission). `ensure` shares the initial stamp probe.
`ONLINE` is the hint; `STATE` reports `dns`, `tailnet-offline`, `tcp`, `ssh-auth`, `remote-command`,
`timeout`, `unclassified`, or for an instabox HTTP 409 `cooldown` (the body says the machine is
cooling down; the until-time when given) or `busy` (any other 409; the body's message field). The
provider text is sanitized and at most 200 characters; `pick` drops such a box. JSON adds `probe_step`, `probe_at`, `probe_age_s`; `PROBE_AGE` reports age.
Start markers identify remote timeouts; empty stdout proves nothing. Unprobed resets have null ages.
IDLE is seconds since the last sync archive byte; AGE is time since holder registration.
A present holder without progress shows `unknown`; a free slot shows `-`. Sync releases
its slot after 180 seconds without bytes, with a separate 5400-second overall limit.
Fleet shows all holders/free slots; WAITING includes inbox QUEUED tasks; FREE is GiB; LOW marks disk floor.
Status JSON adds `rollback_prone`; list flags `ROLLBACK-PRONE`; see [markers](docs/task-rollback.md).
Box JSON `target_gib` maps repository names to allocated target GiB; marker checks share the same probe.
Reporting skips vanished entries and emits `null` for unmeasurable sizes, including symlinked targets.
Target scans have a two-second budget and 4096-entry limit per repo, checked inside directory iteration.
A skipped or unreadable target parent produces an empty map; failed fleet probes also have an empty map.

### Task checkout and input retention

Safe cleanup includes `~/.rbox/task-work/<id>` when the box journal records `SUCCEEDED`,
`FAILED`, `CANCELLED`, or `NOT_STARTED` and result delivery is durably acknowledged; a task without
a result callback (low-trust boxes, or no receiver configured) needs no acknowledgement. Work and result
records must be older than `--older-than` (default `1d`); locked and unknown tasks are retained.
Logs and result records remain in the inbox. `--dry-run` lists each selected task-work directory,
its size in GiB, and its terminal state. `--repo` limits selection; `--expired` and `--target`
keep their target-only scope. Task completion itself retains the checkout until cleanup.
The hourly loop expires eligible checkouts and `inbox/objects/<id>/input` after 24 hours even
above the disk floor. Safe manual cleanup does the same; pressure may reclaim checkouts earlier.
Before a result-capacity refusal, delivery also tries terminal checkout/input cleanup for up to
30 seconds, retaining tasks with declared outputs; refusal reports free and required bytes.
Cache TTL also defaults to `1d`; explicit age/TTL overrides retain longer for a stated reason.
Runtimes and inbox logs/records have no automatic TTL: services execute from retained runtimes.
Reclamation renames each validated directory into a private quarantine and checks its inode
before deletion. It protects against concurrent rbox tasks and admissions; it does not defend
against another process running as the box user that replaces directories during cleanup, which
could already delete them directly.

## Lost boxes and cancellation

If a box is lost mid-job, `wait` and `exec` wait up to 15 minutes for reconnection and resume or
read the original job when it is still running or completed, preserving its exit code. They
never rerun it. Unknown or lost job state, including an unreadable probe or reconnection expiry,
exits 76: `box lost mid-job; job state unknown or lost; NOT rerun — re-run the command if it is safe to repeat`.

Legacy cancellation matches the short client hostname recorded at launch. This prevents
accidental cancellation between clients sharing an account; the hostname is not a credential.
Running jobs drain their command group before releasing locks. Queued jobs are cancelled before
starting and leave an ordinary completed job record; their ID appears on stderr while waiting,
and the launcher returns 79. Repeating cancel re-sends TERM until completion;
finished jobs report their original result. Durable tasks are outside this command's scope.

| Cancellation exit code | Meaning |
|---|---|
| `75` | Cancel requested, still awaiting completion at the deadline |
| `77` | Refused; a different or unknown submitting host is named with its age |
| `79` | Cancelled; also returned by `wait` and `exec` for a cancelled job |
| Original job code | Finished naturally; result unchanged |
Recovery uses the launcher's local job identity record; `log` reads the original job's log.
