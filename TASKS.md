<!-- Durable task submission, delivery, worker execution and original-outcome recovery. -->
<!-- Companion to RUNNING.md; examples use synthetic box names and contain no credentials. -->
# Durable tasks

Use the task interface when submission must survive an offline box, a disconnected client,
or a lost acceptance response. It separates local creation from remote acceptance and execution.
Commands use Python 3.11+ and the existing authenticated rbox transport.

```sh
rbox ensure box-a
task=$(rbox submit box-a . --untracked -- cargo test)
printf '%s\n' "$task" # Preserve this ID before delivery or observation.
rbox task "$task" # Reads the frozen HEAD and payload hash; optional HTTPS wake.
rbox resume "$task"
rbox task "$task" --wait --timeout 120
rbox task-log "$task"
```

Journal scans skip undecodable rows with a diagnostic; `tasks` lists their id, state and error.
Single-task commands refuse those rows. Their journal records and files are left untouched.

Durable command receipts include box epoch `started_at` and `finished_at`, child CPU
`cpu_user_s` and `cpu_sys_s`, and `max_rss_kib` (the largest descendant peak RSS,
not simultaneous tree memory). Polling and completion pushes preserve these fields
in the local journal. Older runtimes and unsuccessful measurements report null.

`rbox usage [--box B] [--repo R] [--since 7d] [--json]` reads only that journal.
It counts terminal states per box and reports measured task count, total and median
elapsed seconds, total CPU seconds, and maximum RSS in KiB. Elapsed time subtracts
the two box timestamps. `--since` filters local `submitted_at` using the existing
hour/day duration syntax. Missing measurements display `-` (JSON null); JSON is a
box-sorted array with `box`, `task_count_by_state`, `measured_tasks`,
`elapsed_total_s`, `elapsed_median_s`, `cpu_total_s`, and `max_rss_kib` keys.
Only terminal tasks contribute; active tasks do not contribute partial measurements.

## Declared output files

Declare literal paths when submitting, then recover them by task ID:

```sh
task=$(rbox submit box-a . --output target/report --output /tmp/out.tgz -- ./build-report)
rbox resume "$task"
rbox task "$task" --wait --timeout 120
rbox task-fetch "$task" ./artifacts
```

Relative paths resolve under the frozen task checkout; absolute paths are accepted.
Declarations do not expand globs, variables or shell expressions. Traversal, filesystem roots,
rbox control paths (components starting with `.rbox`), links, and duplicate basenames are refused.
Each output is published under its declared basename in the destination directory (default `.`).
A missing destination directory is created. Existing directory aliases resolve as with `fetch`.
Repeated downloads refuse existing children; `--force` replaces regular files only, never directories
or symlinks. The command never reruns a task or searches a replacement box for matching filenames.

After the command and its writers exit, the worker snapshots outputs while holding its locks.
Private archives and the manifest live in `.rbox-outputs` inside the task checkout, referenced
beside the task log. Existing `rbox clean` task-work retention removes these staged bytes together
with the checkout; log acknowledgement alone does not remove them. Fetch outputs before retention
expires or disk-pressure cleanup reclaims the task checkout. A task without a result callback,
including low-trust boxes and submissions made with no receiver configured, is reclaimable once
terminal without acknowledgement, subject to retention age or disk pressure. Its record and log
are kept. Missing or rejected source outputs
are recorded as `missing` without changing the command exit status. A live box inspection reports
`missing_outputs` from its bounded staged manifest. Cached receipts omit this field and never contact
the box for outputs. `task-fetch` is the authority for availability and integrity.
`task-fetch` exits nonzero and names missing, lost or invalid outputs; valid siblings of missing
outputs can still be recovered.

Limits per task are 64 declarations, 10,000 archive members, 512 MiB of file content, 528 MiB of
compressed and expanded archive data, and a 128 KiB manifest. The manifest records each declaration,
basename, type, content size, archive size and archive SHA-256, bound to the spec and execution
identity. The client bounds downloads and decompression, rejects links, devices, duplicate members
and escaping paths, and verifies size/hash before publication. Hashes from a low-trust box establish
transfer integrity, not that the box computed a correct result. Tasks with no output declarations
retain their original spec encoding and do no additional remote output work.

Output declarations are an optional `outputs` key in version 1 specs. Older v0.8.1 services ignore
that key, so sender, coordinator and cleanup can continue reading tasks. Coordinators launch each
task's bundled runtime; if an older worker executes a task, it stages no outputs and `task-fetch`
reports them unavailable. An older sender re-encodes the spec without outputs, producing a different
receipt digest: its push for that task is rejected and retried, without blocking other tasks. Pull
inspection hashes the stored spec and still retrieves the completion and log. A cached old sender
result manifest can retain that rejected digest after an upgrade; use pull observation for that task.
Spec comparisons within older code omit outputs on both sides; current admission and inspection
retain the complete stored spec and enforce its digest. Rebinding through an old decoder rejects a
new output-spec digest rather than silently accepting changed declarations.

`submit` only contacts its optional [HTTPS wake endpoint](WAKE.md).
It returns an ID only after a private local SQLite journal and
self-contained archive have been flushed to disk. The archive contains the requested command,
explicit environment, committed HEAD, staged and working-tree patches, optional untracked inputs,
committed initialized submodule snapshots, and the worker runtime. Later delivery reads this
archive rather than the working checkout. Keep the checkout stable while creating the snapshot.
Untracked and ignored inputs follow the existing sync rules; dirty submodule edits are excluded
with a warning. Each task uses a depth-one Git snapshot; full history is not included.

`resume` first binds the original task to the authenticated node identity and Linux boot ID.
It queries that task before uploading. The receiver checks the full archive size and SHA-256,
flushes the extracted object, then commits its SQLite queue entry before returning an acceptance
receipt. A repeated ID with identical content returns the original record, including its original
result. A conflicting ID is refused. Acceptance does not wait for the box build lock.
Matching frozen stamps deliver directly. A missing task auto-ensures only if the current config
computes its frozen stamp and the normal ownership policy allows it. RESET allows only an absent
or strictly owned writer record, rechecked under the box lock. Present corrupt, old-format or
foreign records require explicit `rbox ensure <box>`; writer and reset detection times are ignored.
The stamp check and any auto-ensure complete before the upload-intent fence or the first upload byte.
Rebound tasks use the destination stamp re-derived from current configuration.
Refusals report frozen/current/box stamps and retain the ID. `resume --lock-timeout S` defaults to
60 seconds; timeout returns 75 with holder details and keeps `LOCAL_PENDING` without upload intent.
Accepted tasks on the same node reconcile without ensure; lost identity or generation never permits replay.

## Payload delivery

New submissions freeze `payload.tar`, an uncompressed archive: chunk matching operates on the
exact frozen bytes, and its SHA-256 remains the payload identity. Previously frozen
`payload.tar.gz` tasks still upload in full and unpack through format detection.

For plain archives, `resume` offers up to four earlier accepted payload digests from the same
repository, box, build user and authenticated node, newest first, with verified local archives.
Locally, a finished task's frozen archive is kept for 24 hours, or while it is one of those four
candidates; a group with no task submitted, observed or finished for seven days keeps none.
When the box holds a candidate, the client computes deterministic copy/literal operations locally;
no chunk signatures cross the network. The delta is saved as `delta-<base-digest>` beside the
payload and staged remotely by its own SHA-256. Progress counts delta bytes. Before unpacking,
the receiver reconstructs and verifies the original payload size and SHA-256. A missing or
corrupt base returns `DELTA_BASE_UNAVAILABLE`, causing full upload within the same resume.
Payload integrity failures refuse acceptance. A delta whose digest equals the payload digest
is refused before staging; the client uploads that payload in full. Delta staging lives in
`~/.rbox/sync.task-delta-<id>-<wire>/`, a namespace no full-payload staging lock can share.
Delta selection reports the selected base, wire and payload byte totals, then lists regular
frozen tar members absent by name from that base with their sizes and combined member bytes.
This local summary adds no transfer. Member bytes exclude tar headers/padding and delta framing;
they are not literal-byte attribution, and existing member names can also contain changed bytes.
A small source diff need not imply a small delta: newly initialized submodules add committed
snapshots absent from the earlier payload. Initialize the intended submodules consistently with
`git submodule update --init --recursive` before freezing comparable tasks. Delivery uses only
frozen archives; later checkout changes cannot alter a submitted task. Runtime, spec, patches,
optional untracked inputs and initialized submodule coverage all contribute to frozen scope.

All existing task/spec/HEAD/generation/stamp
checks still run on the verified archive; delivery never changes boxes or replays a command.

`resume` queries the saved upload offset, sends 4 MiB chunks with a 600-second timeout per chunk,
then verifies the complete size and SHA-256 digest before acceptance. A dropped connection loses
at most one chunk; retry with the same ID. Stderr reports bytes sent / total and the peer's direct
or relay (DERP region) path when Tailscale status provides it, with measured bytes/s and ETA.
Before querying the upload offset, it reports an unknown current offset, selected wire size,
path and ETA from the last measured rate for that box (or `unknown`). A successful query
explicitly reports the receiver-confirmed offset, including zero. Before wire selection,
only payload size is known; wire size and current offset are null in diagnostics.
Historical acknowledgement retains its wire SHA-256 and observation time separately;
it never authorizes seeking or sending bytes. A new wire selection resets the current
offset to unknown, even if an earlier wire was acknowledged. Rates live in the local
state directory's `delivery-rates/`;
`status` includes `path` and `delivery_rate_bytes_s` using its existing discovery data.
Unconfirmed delivery retains exit 75 and names the failed step, sanitized transport classification
and current receiver-confirmed byte offset (or unknown). The local `delivery_error` field
persists in task receipts and
JSON inventory until acceptance clears it. Diagnostic persistence is best-effort; a journal
failure preserves the original delivery error, message and exit code. Payloads remain limited to 512 MiB.
Both full and delta chunk receivers enforce a 60-second no-byte deadline, reset after
each read of at most 64 KiB, including the final EOF check. This is below the 120-second
offset-query wait; the 600-second client chunk timeout and 5,400-second receiver alarm
remain unchanged. Incomplete chunks never append; complete chunks are fsynced before
acknowledgement. Slow continuous traffic may outlast the idle interval; a pause exceeding
it requires retrying the same ID. Legacy sync is unchanged.
The current client ships this receiver and its helper inline on every request, including
for old frozen `LOCAL_PENDING` archives; their payload, runtime and stamp stay unchanged.
Abandoned partials live in `~/.rbox/sync.task-<id>-<digest>/`; the existing staging cleanup removes
them after one hour without activity. Acceptance removes its partial; digest failure deletes it.
The durable rebind/discard fence commits before the first offset request or payload chunk. Rebound
specifications travel separately to acceptance; the frozen payload hash remains unchanged.

If a connection fails, repeat `resume` with the same ID. A lost response does not mean rejection.
Do not create a fresh submission just to retry transport: a fresh ID describes another task.
After identity replacement, run `rbox ensure <box>`, then query with `task`, `--wait` or `task-log`.
Payload hash, HEAD and spec digest recover state with identity detail; missing originals become `UNKNOWN`.
After acceptance, identity or boot changes never replay or migrate missing tasks; fresh submit is your choice.

Receipts preserve `seq`/`instance`/`launch`; [rollback diagnostics](docs/task-rollback.md) never replay tasks.
States behind the journal become `UNKNOWN` without a kick; identity-changed inspection is read-only.
Store instance reads use `O_NOFOLLOW` to refuse symlink replacement while retaining atomic creation.
## Local inventory and undelivered tasks

`rbox tasks [--box B] [--repo R] [--state S] [--limit N] [--json]` reads only the local journal.
It needs neither box configuration nor a network connection. The default limit is 20; limits
must be positive. Filters apply before the limit; newest submissions appear first. The table
shows ID, box, repo, a 12-character frozen HEAD, state, UTC submission time and an 80-character
command preview. JSON is a list of full records, including the complete spec, command, HEAD,
payload hash, spec digest, timestamps, observations and previous boxes. Older journals have
no submission timestamps, so their time displays as `unknown` (JSON `null`); ordering uses
journal insertion order. `--repo` matches the stored repository key exactly; it reads no checkout.

Before any acceptance upload, `rbox resume <id> --box box-b` can move a `LOCAL_PENDING` task
to a configured box and deliver it. `rbox task-discard <id>` instead commits the terminal local
state `DISCARDED`; subsequent resume always refuses without connecting. Repeated discard is
idempotent, and `task --wait` reports a discarded task locally with exit 0.
Specifying the current box and build user takes a no-op path before mutation checks, so
`resume --box box-a` can continue the original delivery even after an upload attempt.

Both mutations refuse if any receipt exists or the local state is no longer `LOCAL_PENDING`.
Never-attempted tasks keep the local-only mutation path. An attempted task without a receipt
requires a confirmed receiver fence on its original bound box, under `delivery.lock` then
`observe.lock`. A busy delivery refuses immediately. Unreachable transport, a changed boot
ID, any non-MISSING state, an accepted database row or a published object all refuse mutation.
A lost fence response retains the journal; retry the same mutation with the same ID.
The fence shares the upload staging lock and durably records a refusal in
`~/.rbox/inbox/refusals.sqlite`, outside the one-hour staging cleanup. Later offset, chunk
and acceptance requests refuse that ID. Refusals last for the bound Linux boot generation;
the next refusal check or fence prunes rows from older generations. Acceptance already rejects
an older generation, so retaining its refusal after reboot adds no acceptance protection.
A previously fenced destination cannot accept that same ID again during its current boot.

A confirmed fence permits attempted-task retirement only if the client journal proves no
acceptance request was sent, or the box reports it is not rollback-prone. The client commits
`accept_sent` immediately before full or delta acceptance; legacy rows have an unknown value
and are treated as sent. The fence reads rollback susceptibility live from the existence of
`/run/agent-store-fuse/launch-id`. On a rollback-prone box, a same-boot snapshot restore can
erase the refusal and revive a previously sent acceptance request. A refusal on that box's
filesystem therefore cannot authorize discard or rebind after acceptance was sent.
Rebind resets the client acceptance fact for the new binding. Never-attempted tasks retain
the local-only mutation path.

A successful fence authorizes only the journal row used to build its request. Rebind/discard
compare that basis again inside their SQLite transaction. Local-only mutations still race
against the upload-intent claim through SQLite; a stale resume cannot upload after mutation.
Legacy uncertain bindings can retire only when a fence confirms their recorded generation;
a binding with no provable generation remains refused. New bindings record fence support.
The journal keeps rollback mode and uses `synchronous=EXTRA` to sync the directory after
journal unlink. On macOS, `fullfsync=ON` also flushes the drive cache before delivery begins.

Rebinding records every previous box and clears the old identity and boot binding. It preserves
the archive bytes, payload SHA-256, HEAD, command, environment, jobs and cache TTL. Jobs and TTL
remain the frozen execution settings. The destination's build user, environment stamp, free-space
floor and repository target cap are re-derived from current configuration. The effective spec
has a new SHA-256 digest over its canonical JSON. It travels separately over authenticated
transport: acceptance verifies the original archive hash, the effective-spec digest, unchanged
frozen fields and stamp components, then stores the effective spec before issuing a receipt.
Inspection verifies that same digest. The original spec remains inside the unchanged archive;
the journal is authoritative for the current binding and effective spec.

Discard keeps the archive and journal tombstone. Existing remote job/target cleanup does not
remove local task payloads, and there is currently no automatic local task garbage collection.
No payload deletion or new retention policy is introduced; retaining the tombstone prevents
later delivery. A future local cleanup may reclaim discarded payloads while preserving tombstones.

## Worker and states

Acceptance starts a detached singleton supervisor. It restarts a singleton coordinator after
failure; attempts run in separate process sessions. The coordinator consumes accepted tasks in
acceptance order, up to the ensured slot capacity: oldest QUEUED with no active attempt for its repo.
The supervisor, coordinator and result sender stop on SIGTERM. The supervisor also
terminates its coordinator through its process handle; coordinator shutdown leaves live attempts alone.
FIFO holds per repo; legacy jobs and tasks share box SH → repo EX → slot EX locks and per-job disk admission.
The environment stamp is checked under those locks before applying inputs or starting the command.
Commands inherit no leases; remaining command-group processes get TERM, then KILL after 0.2 s.

At each coordinator start the supervisor selects the newest accepted runtime still present,
using SQLite accept order without importing candidates. Nonterminal queries and acceptance
start a stdlib-only launcher file from that same newest runtime, or use `worker supervise`
when that runtime predates the launcher file. This runtime's `worker supervise` enters the
same launcher. It takes the supervisor lock before any coordinator runtime imports.
Between attempts, once no attempt is
PREPARING, STARTING or RUNNING, a coordinator with an older runtime exits 0 for handoff.
Agents continue using their own task's frozen runtime; custody and fencing are unchanged.

Abnormal coordinator exits restart with delays of 1, 2, 4 seconds, doubling up to 300 seconds.
A clean handoff or a coordinator that ran for ten minutes resets the delay to one second.
`task` observation includes `coordinator_exit` with the last abnormal exit code or signal,
Unix time and scheduled delay; it contains no command or payload data. This diagnostic is
independent of runtime selection. Backoff is in supervisor memory and resets on its restart.
A broken newest runtime stalls the queue: there is no rejection or fallback. Accept a task
carrying a newer corrected runtime to recover at the next restart, without replaying attempts.
Import failures are recorded and retried by the same launcher with this backoff; repeated
queries cannot accumulate launchers, including when an import hangs. The coordinator touches
a heartbeat every loop iteration, including idle waits (at least every 30 seconds). If a newer
runtime is accepted, no attempt is PREPARING, STARTING or RUNNING, and the heartbeat is older
than ten minutes, the supervisor terminates its coordinator through the process handle (TERM,
then KILL after ten seconds) and restarts from the newest runtime. A missing heartbeat becomes
stale only after ten minutes of coordinator execution. A heartbeating or busy coordinator is
left running. No PID read from a file authorizes termination.

After upgrading from a supervisor started by `52353ea` or earlier, restart that supervisor
once while the inbox is idle to gain hang replacement. Accepting a new runtime upgrades its
coordinator but leaves the running supervisor unchanged. Stop it using a process handle or an
OS service manager with verified process identity, never a PID file alone, then query a queued
task or resume a newly submitted task to start the new supervisor. Retain runtimes used by
any live supervisor, coordinator or agent; automatic runtime deletion is not implemented.

| State | Meaning |
| --- | --- |
| `LOCAL_PENDING` | Stored locally; remote acceptance has not been observed |
| `QUEUED` | Remote acceptance is durable; execution has not been claimed |
| `PREPARING` | An attempt is acquiring admission/lock or applying frozen inputs |
| `STARTING` | Durable command-start boundary; launch outcome may already have external effects |
| `RUNNING` | The original attempt entered command execution |
| `SUCCEEDED` / `FAILED` | The original command completed; `command_exit` is its exit code |
| `CANCELLED` | Cancellation completed; the command will not be replayed |
| `NOT_STARTED` | Admission, stamp, or preparation failed before the command-start boundary |
| `UNKNOWN` | Original command outcome cannot be established; no automatic replay |

Process liveness uses PID, boot ID and process start time, preventing PID reuse from proving
that an attempt is alive. A dead `PREPARING` attempt can be reclaimed with a new fenced token.
A dead `STARTING` or `RUNNING` attempt becomes `UNKNOWN`. An original completion can still
resolve `UNKNOWN` when it reports using its original token. Coordinator restart leaves a live
original attempt alone. These rules prevent transport retries from launching another attempt;
they do not guarantee exactly-once external side effects for arbitrary commands.

`task` emits JSON with ID, box, repository, HEAD, archive hash, state, original exit code and
observation outcome. QUEUED receipts include `queue_position` (1 + active/earlier queued tasks) and `ahead`
(ID, repo, state, age_s; unknown ages are null), including wait timeouts. Connection loss preserves state. `task --wait`
bounds observation only; it never cancels the command. Confirmed completed results are read from
the local journal without requiring connectivity. `task-log` collects bounded 64 KiB chunks
using the locally flushed log length as a byte cursor, then prints the full collected log.
Repeated collection does not append duplicate bytes to the local file. Each chunk retries a
transport failure up to three times within 60 s; if only transport fails, `task-log` exits 75
with empty stdout and a `log not fetched` line on stderr.
Missing, unreadable or truncated terminal logs instead exit nonzero with `log unavailable`.
Successful terminal retrieval prints one `rbox:`-prefixed stderr summary with state, command exit
code and `log complete with N bytes`; a zero-byte log is explicitly complete and empty. Stdout
contains the unchanged log bytes, including when the log contains only internal rbox lines.
A silent `set -e` failure is possible: `false`, `test`, or a no-match `grep` can exit without
printing an error. For Bash diagnostics, opt in within the submitted script:
`trap 'rc=$?; printf "failed at line %s (exit %s)\n" "$LINENO" "$rc" >&2' ERR`.

Only `rbox resume <id>` settles uncertain acceptance of a missing LOCAL_PENDING task.
If delivery was attempted and acceptance may have reached a rollback-prone or unknown box,
it records UNKNOWN before checking stamps and does not upload again. Polling remains
observational during acceptance. A fresh submission is an explicit decision to repeat;
the existing discard fence still refuses to certify uncertain work as never accepted.
Task receipts expose known attempt count, token, store instance, sequence and launch marker.
The journal retains the latest known values; missing legacy fields remain unknown.
A changed nonempty token stores the latest passive diagnostic in the journal. Each `task` invocation,
including cached completion and `task --wait`, prints one warning on stderr:
`attempt changed: <old> → <new>; the command may have run more than once`.
These fields are diagnostic only and do not reject attempts or bind logs to an execution.

A per-task observation lock covers inspect requests, acceptance receipts and pushed completions;
responses behind only the newer journal state are ignored, but their receipt markers are kept.

Receipts include `observation_error`, either `null` or an object with `classification` and
`message`. Classifications are `timeout`, `connection reset`, `offline`, `unreachable`,
`identity changed` (a fence refused because the box identity changed since binding),
`cooldown` or `busy` (an instabox HTTP 409 refused the connection), or `transport error`;
messages are fixed, sanitized one-line diagnostics containing no raw transport output,
hostnames, IPs, tokens or URLs. `cooldown` and `busy` messages carry the provider's reason,
sanitized and bounded to 200 characters. During such a lockout `rbox task <id>` returns the last
local observation with `observation: unreachable` and exit 75; `--wait` stops contacting the
provider for the rest of its window, except one retry at an until-time or `Retry-After` that falls
inside the window. `task-fetch` prints the same reason and exits 75. The task is never marked
`UNKNOWN` or terminal because of it. These diagnostics are stored separately
from execution `detail`. A later successful inspection clears the error.
`observed_at` is the local Unix time of the last successful remote verification, including
an authenticated completion push, or `null` if none has occurred. Local reads and failed
inspections preserve that timestamp, execution state and `command_exit`; an observation
error never establishes command failure or authorizes replay.

A definitive startup failure has state `NOT_STARTED` and no original command exit.
`task --wait` returns `125` for that case; shell preparation failures retain their original exit.
An environment stamp rejection records exit `1` when the completion callback succeeds; a signal
that interrupts the attempt after the verdict is written records that signal's exit (e.g. `143`).
The task is `NOT_STARTED` in both cases, with expected/actual 12-hex prefixes (or `missing`) in both `detail` and the task log. Malformed or
unreadable stamps are reported as `invalid`. The one-line detail is at most 300 characters;
only an oversized box name is truncated. An atomic, attempt-token-fenced file retains the verdict
from the attempt shell before it exits, without opening SQLite. Publication waits for log writers
to close. A busy journal can delay completion recording or publication. Once the verdict file is renamed
into place, recovery publishes `NOT_STARTED` without replay, with no exit code if completion was
not recorded. An attempt killed before that rename leaves no verdict; recovery retries it with a
fresh token, and the retry checks the stamp again before launching.
Run `rbox ensure <box>` with a matching configuration, then submit again; the rejected task is not replayed.

`rbox usage` text output includes a `CANCELLED` column; terminal columns are sorted by state name.

On mixed-version boxes, a coordinator predating cancellation can crash during a queued-cancel
race. After supervisor restart, its older publisher can record a new-runtime attempt as
`FAILED` (143) or `NOT_STARTED`. This window lasts milliseconds; no command starts in this race.

Whether a cancel preceded completion is decided by comparing the recorded cancel time with the
completion record's modification time. A running attempt additionally requires its TERM flag and
exit 143. Before launch the timestamps alone decide, so a backward wall-clock step (for example
before NTP synchronizes after a boot) can record a pre-launch `NOT_STARTED` as `CANCELLED` or the
reverse. Neither outcome starts the command.

| CLI result | Exit code |
| --- | --- |
| Local submission, confirmed delivery, or successful status query | `0` |
| `task --wait` observes completion or preparation failure with an original exit | Original recorded code |
| `task --wait` observes `NOT_STARTED` without an original exit | `125` |
| Delivery is unconfirmed, observation is unreachable, or a waited task is still local | `75` |
| Cancellation refused (unknown, undelivered or unsupported frozen runtime) | `77` |
| `task --wait` or `task-cancel` observes `CANCELLED` | `79` |
| `task --wait` observes `UNKNOWN` | `76` |
| Observation deadline expires | `124` |
| Invalid input, identity conflict, or permanent transport/policy failure | Nonzero error |

For message-based transport classification, `permission denied` and the Tailscale SSH diagnostic
`tailnet policy does not permit` are permanent (case insensitive). Other occurrences of `policy`
do not override transient phrases.

Read the receipt state before interpreting the exit code: a confirmed terminal command can
itself exit 75, 76, 77, 79 or 124. Those values describe pending, unknown or timed-out observation only
when the receipt has no terminal result. Use bounded observation windows and keep the original
ID between observations. No command is canceled by an observation deadline.

## Completion push to the submitting Mac

Install the committed runtime with `python3 bin/install-local`, then run:

```sh
rbox results install
rbox results status
```

Installation registers a per-user launchd receiver on loopback port 8768 and a private
Tailscale Serve HTTPS route on port 9443. It refuses an occupied route or a public Funnel
route. Tailscale must be running and permit HTTPS Serve and inbound tailnet access. Endpoint
settings live in the private state directory; source code contains no real endpoint or token.
Completion HTTPS resolves its destination from the local Tailscale peer map, avoiding system
DNS interception. The connection still verifies the certificate for the original endpoint hostname.
`results serve --port <port>` runs the receiver in the foreground for manual operation.

New submissions freeze a random per-task callback capability into their original payload.
Existing frozen tasks have no callback and continue using `task` and `task-log`. Submission
still works offline; only `resume` delivers the archive. There is no automatic local uploader.

After a definitive original completion, a separate remote sender persists an immutable result
manifest and pushes the receipt and log in bounded chunks. It shares neither the build lock
nor the command lifecycle. The receiver validates the capability, task ID, frozen HEAD,
payload hash and complete log digest, then flushes the log and commits the local terminal
record before acknowledging completion. Lost acknowledgements retry the same bytes; late
acceptance or polling responses cannot replace a confirmed completion with a nonterminal state.
`task` and `task-log` then read the received result locally without contacting the box.

When the Mac sleeps, its network is unavailable or the receiver stops, execution and delivery
have different outcomes: the original command can finish while delivery remains unacknowledged.
The remote outbox preserves its cursor and retries with exponential backoff and jitter, up to
approximately 72 seconds between failed attempts. Retries never launch the command again.
Only full log delivery marks the pushed completion locally; large logs take additional time.
The sender's supervisor survives disconnects and restarts the sender after process failure,
but has no remote OS boot registration. A later callback-bearing acceptance or nonterminal
query restarts it after reboot. Retained results and capabilities have no TTL or garbage collection.

## Storage and limits

Local state lives under `$XDG_STATE_HOME/rbox/tasks`, or `~/.local/state/rbox/tasks`:
`tasks.sqlite`, and `objects/<id>/{spec.json,payload.tar,collected.log}` (older tasks use
`payload.tar.gz`). Explicit command
arguments and environment values are private submission data; do not publish this directory.

Remote state lives under the build user's `~/.rbox/inbox`: `tasks.sqlite`, immutable objects,
per-task logs, supervisor/coordinator identity files and `worker.log`. Each attempt materializes
`~/.rbox/task-work/<id>` and records legacy job metadata under `~/.rbox/jobs/<id>`.
Removing legacy completed-job metadata does not remove the durable task result or inbox log.

Verified plain archives are retained at `inbox/bases/<repo>/<payload-digest>` by hard-linking the
verified staging file before its removal. Acceptance retains the newest two per repository,
subject to a 1 GiB total payload-byte cap. An exclusive flock on the persistent `inbox/bases`
directory serializes retention, eviction, reconstruction and base cleanup. Reconstruction holds
that lock through base digest verification and output verification, then releases it before
normal acceptance. It acquires the full-payload staging lock before the base lock, matching
full acceptance's order and preventing a concurrent full/delta delivery lock cycle.
A base evicted during an interrupted delta upload causes full-upload fallback
at acceptance. Base files consume normal filesystem admission capacity. Safe cleanup and hourly
GC account for them, removing bases older than the cleanup age or under disk pressure; dry-run
includes their bytes. Repository-scoped cleanup selects only that repository's bases.

Acceptance limits frozen archives and staged deltas to 512 MiB, extraction to 2 GiB and active tasks to 100.
It checks staging space and the configured free-space floor. Execution rechecks normal disk
admission. The queue transaction is independent of the build lock. The task interface has no
global fleet queue, automatic local uploader, cancellation or result-record TTL.
Terminal frozen inputs and checkouts expire after 24 hours by default in safe cleanup and the
hourly loop, even above the free-space floor. Callback tasks require acknowledgement; nonterminal,
UNKNOWN and log-locked tasks are retained. Inputs use the same age and quarantine safeguards as
checkouts. Pressure can evict eligible checkouts earlier, but does not evict frozen inputs early.
Manual `--older-than` overrides the cleanup age; cache TTL defaults to `1d`, with explicit
`--cache-ttl` or configured `cache_ttl` overrides for a stated reason to retain longer.
The journal, runtime, log, spec, digest, completion and result records have no automatic TTL.
Live supervisor, coordinator and result-sender services run from retained task runtimes.
The owner's 2026-11-09 measurement was 7.0 GiB of inputs, 0.5 GiB of runtimes and 27 MB of logs
in 393 objects (8.0 GiB total), plus 4.2 GiB in 12 checkouts. Log output and aggregate retained
record bytes are not capped. See [class ages and triggers](RUNNING.md#reclaiming-disk).
Terminal checkouts without result callbacks (low-trust boxes and submissions with no receiver
configured) are reclaimable by retention or disk pressure without acknowledgement; their records
and logs are kept. Callback tasks require acknowledgement. Do not manually erase queue records
to retry an uncertain task.
Before refusing result capacity, acceptance tries terminal task-work and input reclamation
with a 30-second deadline, bypassing age. Tasks declaring outputs are retained by this path
because downloads have no cleanup lease or durable fetched marker. Existing manual/hourly
retention policies still apply. Refusal includes free bytes and the floor including its 8 MiB reserve.

The supervisor survives client exit and restarts its coordinator, but is not installed as an
OS boot service. `resume` and queries of nonterminal tasks restart it when absent. After a box
reboot, durable records survive when its disk survives, but execution resumes only after such
a request restarts the supervisor. An autonomous boot service requires separate lifecycle controls;
age-based cleanup resumes when ensure restarts the hourly reclamation loop.

## Verification

The repository gate records HEAD and requires Linux plus explicit E2E opt-in:

```sh
rbox ensure box-a --lock-timeout 60
task=$(rbox submit box-a . -- bash tests/verify-tasks.sh all)
printf '%s\n' "$task"
rbox task "$task"
rbox resume "$task"
rbox task "$task" --wait --timeout 120
rbox task-log "$task"
```

The focused suite covers frozen inputs, lock contention after acceptance, concurrent duplicate
delivery, lost acceptance responses, observation deadlines, resumable logs, ambiguous starts
and coordinator restart with a live original attempt. The complete gate also runs existing
stdlib tests and all remote workflow suites. Hermetic task-store, receiver and mocked-client
tests can run locally without compiling or contacting a box.
Run `bash tests/verify-tasks.sh hermetic` for those checks and task source layout validation.
Use `focused` instead of `all` when only the focused remote suite is required.
