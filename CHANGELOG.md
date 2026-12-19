<!-- Versioned user-facing changes, upgrade steps and verified limitations. -->
<!-- Release source is the tagged Git checkout; runtime dependencies remain stdlib-only. -->
# Changelog

## 0.12.0 — 2026-12-19

- Fleet card: published on HiBoss panel protocol v2 and catalog version 3. It shows box states as
  a distribution, running jobs and the lowest free disk with 60-sample trends, free disk by box on a
  log scale with low disk highlighted, and a table whose state pill carries the reason (why a box is
  unreachable, what holds it, or which repositories are warm; at most three are named, the rest
  counted). The host running the publisher is probed too. `panel.shared_box` is removed: free disk
  by box covers every box. The publisher renews its card on each update instead of the removed
  `panel renew`, no longer registers a session per restart, and installs as a systemd user unit on
  Linux (`Restart=always`, `RestartSec=60`).

- Capacity cleanup on a box without a task journal prints
  `rbox: capacity cleanup skipped: no task journal yet` instead of exiting silently.

- Colab: `rbox stop` first observes the runtime's unfinished tasks and pulls every finished task's
  log into the local store, and names the tasks still unfinished. A completed task's log pulled to
  its terminal size is served locally afterwards, so `rbox task-log` works after the runtime is gone
  instead of failing with `box identity changed since acceptance`. Task outputs are not copied.

- Colab: `ensure` retries an unclassified SSH master failure for 90 seconds after it allocates a
  runtime, which can report READY before it accepts SSH. A failed CLI call names itself
  (`Colab CLI new failed (exit code 1, HTTP 429)`, `... timed out after 600s`) instead of `Colab CLI
  request failed`; vendor output is kept privately in `cli.err`, and ssh's own stderr from a failed
  master start in `master.err`, beside `bridge.err`.

- Local retention prunes the frozen payload of a `NOT_STARTED` task after 24 hours like other
  completed tasks; before, it was kept forever although `resume` never redelivers such a task.

- Free disk counts inodes: a filesystem with free blocks but no free inodes is full. `list`, `status`,
  `pick`, admission, disk-pressure reclamation and durable delivery cap free blocks by what the free
  inodes still hold at the filesystem's current average file size, so such a box is `LOW`, is not
  picked, refuses deliveries with its free inode count, and its terminal task-work is reclaimed. The
  free column reads `0.0GiB(inodes:0)` when inodes set the figure. An `ENOSPC` with free blocks now
  says the filesystem ran out of inodes. A filesystem without an inode count (btrfs) is unaffected.
  The reclamation loop changes, so every box needs `rbox ensure` once.

- `rbox status`, `rbox list` and the fleet card run the read-only activity probe on a reset box too,
  so it shows free disk, load and activity beside its `RESET` or `FOREIGN STAMP` label. The probe
  records no identity and keeps the reset pending; if it fails, the stamp read decides the label as
  before.

- Fleet card: a box that answered its probe but whose environment stamp the publishing host does not
  confirm (`RESET`, `STALE`, `FOREIGN STAMP`) now shows idle or busy, with that label before its
  activity in the detail line, instead of `Unreachable`. The publishing host judges stamps with its
  own config, which may lack the HiBoss secrets that make the stamps of boxes other clients ensured.

- A reset box that another client already ensured to this client's exact stamp is adopted on next
  use instead of showing `FOREIGN STAMP` until an explicit ensure: rbox records the new identity and
  marks it ensured without a bootstrap or any stamp or writer-record write. Two clients sharing a fleet no
  longer lock each other out after every VM replacement. A foreign record of any other stamp, a
  corrupt record or a cached peer map still requires explicit `rbox ensure`.

- Closing a result HTTPS connection on macOS no longer fails with `PermissionError` when its
  `tailscale nc` child has already exited: macOS reports EPERM rather than ESRCH for a process
  group whose members are exiting or exited but not yet reaped. Stopping a group now waits up to a
  second for such an exit and raises only if a member is still alive.

- Reset boxes heal themselves: `pick` and automatic selection for `run`, `sync` and `exec` rank a
  reset box last and so never used it, leaving it in `RESET` until an explicit ensure. Selection now
  starts a detached `rbox heal <box>` for each skipped box labelled `RESET: auto-ensure on next use`;
  the heal is the box's ordinary next use, with the same ownership guards and stale-device pruning.
  One heal runs at a time per box, and a failed heal waits 30 minutes before selection retries it.

- Local task retention: a repository, box and build-user group with no task submitted, observed or
  finished for seven days no longer keeps its four delta-base archives, so a finished task's frozen
  payload in an idle group is removed by the usual 24-hour rule. The next submission of that
  group uploads in full.

## 0.11.0 — 2026-12-03

- Host keys: a Tailscale box may set `host_key = "follow"`. When its live SSH host keys include
  one the tailnet does not advertise (a provider that regenerates keys on upgrade), rbox prints
  both fingerprints once per process and reaches the box with OpenSSH at its tailnet IP, pinned to
  the scanned keys (`StrictHostKeyChecking=yes`). Default `"pinned"` is unchanged; a failed scan
  or a non-tailnet address keeps the strict `tailscale ssh` path; cached peers never follow.

- Documentation is reorganised for the public release: the README is an overview with
  requirements, install and a quick start; reference material moved to `docs/configuration.md`
  (every config key), `docs/resolution.md`, `docs/ensure.md`, `docs/sync.md` and
  `docs/hiboss-node.md`. `examples/boxes.toml` covers every optional section and is loaded by
  the test suite. Every subcommand has `--help` text. Added `LICENSE` (MIT), `CONTRIBUTING.md`
  and `SECURITY.md`. No behaviour changes.

- `tools.playwright` accepts an exact prerelease version (`1.64.0-alpha-1790635538000`), so a box can
  match a lockfile that pins one. Colab allocation (`colab new`) now waits up to 600 s; other Colab CLI
  calls keep 120 s.

- `rbox stop <box>` releases a Colab box's runtime through its own session state and verifies it is
  gone, so a GPU runtime stops spending compute units. The HTTP 429 stale-session message now names
  `rbox stop` instead of the raw CLI command. `select_box` moved from `cli` to `pick`.

- Colab boxes can declare `gpu` (`T4`, `L4`, `G4`, `A100` or `H100`); `ensure` passes it to
  `colab new --gpu` when it creates the runtime. Other transports reject the field.

- Boxes can declare `exclude_repos` to refuse named repositories at every trust level.
  Applies to submissions, uploads, job launches and resumed delivery. Automatic selection
  skips excluded boxes, and fleet status shows the configured exclusions.

- Devin: a Tailscale box may set `devin = { session, awake_hours }` with a `[devin]` key file and org.
  Before work, rbox reads the session's v3 status. If the session would sleep, rbox sends a fixed
  stay-awake message, and a suspended session is awaited until it runs. Quota suspensions and ended
  sessions are reported without a message. `submit`, fleet probes and completed-task status or resume never
  contact Devin. For 180 s after a wake, offline probes of that box retry for up to 60 s. Allowed on
  low-trust boxes. `wake.recent`/`wake.record` replace the private helpers.

- Ensure: Debian/Ubuntu base bootstrap fails when `python3` is older than 3.11 and names the
  found version. Before, ensure completed on such a box and the first task failed importing
  `tomllib`. The base script is part of the environment stamp, so every box re-ensures once.

- instabox: a certificate refused because the machine is suspended starts it once with
  `POST /v1/machines/{id}/start` and waits for `running` before retrying; other 409s are unchanged.
- Durable tasks: add `task-cancel`, terminal `CANCELLED` (exit 79), and cancellation refusal
  exit 77. Cancelled task-work is reclaimable like failed work; `usage` text includes a
  `CANCELLED` column. HiBoss counts cancelled tasks with failed completed work. Cancelled
  attempts retain cache expiry without contributing partial duration estimates.

- Delivery: before refusing result capacity, reclaim eligible terminal task-work and frozen
  inputs for up to 30 seconds, bypassing age while preserving cleanup safety checks. This path
  retains tasks declaring outputs. Refusals include free and required bytes.

- Ensure: stream the reclamation routine through the framed stdin loader and write the
  generated worker through a heredoc, reducing nested shell argument quoting. Environment
  stamps retain their original byte inputs.

- instabox: an HTTP 409 from the API is classified from its body as `cooldown` (with the
  until-time when the body gives one) or `busy`, instead of `unclassified`. `list`, `status` and
  `status --json` (`probe_step`) show it, and `pick` drops the box. `rbox task <id>` during such a
  lockout returns the last local observation as `unreachable` with that reason in
  `observation_error` and exit 75, instead of exiting with the transport error; `--wait` does not
  poll the provider during the lockout (one retry at a named end inside the window), and
  `task-fetch` reports the same reason with exit 75. Provider text is sanitized and at most 200
  characters. A result that arrives while a query fails is reported as the local terminal receipt.
  (#49)

- Scheduling (#48): a waiting `rbox clean` or `rbox ensure` now starts at the next slot boundary
  instead of behind every queued job and task. Queued waiters that have not won a slot drop their
  reservation, box and repo leases while a maintenance waiter is live, and resume afterwards with
  their original deadline. `clean` registers its waiter before waiting for the reservation lock.

- Discovery: agent sandboxes whose Tailscale CLI prints no JSON (exit 0) use the last live,
  `Running` peer map, at most six hours old, saved in `$XDG_STATE_HOME/rbox/peers.json`. The
  map includes the advertised SSH host keys. Cached peers are reached by OpenSSH pinned to those
  keys, and never feed identity, reset, prune, rename or stamp decisions. Probe lines,
  `list` and `status --json` (`peer_cache_age_s`) show the cache age. Live output is unchanged.
  Only the sandbox failure text triggers the cache; other non-JSON bodies keep the old error.
  The cache serves only `status`, `list`, `pick`, `ensure` (a verified no-op that skips the
  `after_ensure` hook), `submit`, `resume`, `task`, `task-log` and `task-fetch`. Inside such a
  sandbox every other command, including `run`, `exec`, `sync`, `wait`, `log`, `fetch`, `cancel`,
  `clean` and `ssh`, exits 75 before any remote command or job recovery:
  `rbox: <cmd> needs a live Tailscale peer map; inside a sandbox use rbox submit/resume`.
- Ensure: the base bootstrap writes `Acquire::EnableSrvRecords "false"` to
  `/etc/apt/apt.conf.d/99rbox-no-srv-records` before its first apt call. Behind a fake-IP DNS
  proxy, apt's SRV lookups resolved to the proxy and every Debian source failed (HTTP 500 or TLS
  EOF) while curl reached the mirror. The file is written before the base bootstrap's
  `apt-get update`, and Playwright's `install-deps` apt config carries the same setting.
  Debian stamps change: every Debian box needs one `rbox ensure`.
- CLI: `rbox.usage` defers annotations, so rbox imports on Python 3.11–3.13 again.
- Legacy jobs: `rbox cancel <box> <job> [--timeout S]` cancels work submitted from the same
  client hostname, including live queued launches. Running cancellation verifies the worker's
  start identity, drains its command group and releases leases before publishing `cancelled`.
  Completion tolerates repeated TERM signals, and queued launchers return 79 before start.
  Cancellation metadata expires with job retention. Unsupported pidfds fail without signalling.
  `wait` and `exec` return 79; `log` shows cancellation. A different or unknown client is refused
  with holder details (77); a pending drain returns 75. Finished jobs keep their original exit.
  Cancelled durations do not become build estimates. Durable task cancellation is unchanged.

- Tasks: per-task usage accounting. The box records `started_at`, `finished_at`, `cpu_user_s`,
  `cpu_sys_s` and `max_rss_kib` (children rusage) around the original command and returns them in
  the terminal receipt, by poll and by completion push; `rbox task <id>` shows them. New
  `rbox usage [--box B] [--repo R] [--since DURATION] [--json]` summarises the local journal per box
  (state counts, measured tasks, total and median elapsed, CPU seconds, peak RSS) without contacting
  a box. Older tasks, receipts and runtimes show `-`, never 0. Limitations: each Mac reports only
  its own journal; descendants that leave the command's process group are not counted; a box's
  running result sender pushes the fields only after it restarts on a runtime that has them.

- Results: completion push works from a box whose tailscaled runs in userspace networking (no
  TUN device, e.g. inside an unprivileged container). There a plain socket cannot reach a tailnet
  address, so every push failed with `URLError` and results arrived only by polling. When the
  local `tailscale status --json` reports `"TUN": false`, the HTTPS client now tunnels through a
  `tailscale nc` child over a socket pair; TLS still verifies the original receiver hostname and
  certificate, proxies stay refused, and the child is reaped on every close and error path.
  Limitation: a box's running result sender keeps the runtime it started with, so an existing
  sender adopts this only after it restarts (box reboot or reset).

- Tasks: `rbox resume` of a never-delivered task now auto-ensures a reset box before its first
  command. Delivery read the boot ID as the build user before anything healed, so on a box whose
  reset removed that user, resume failed with exit 75 (`at boot-id: ... connection reset`) until
  an explicit `rbox ensure`. Resume now prepares the admin transport first and heals a detected
  reset only for a `LOCAL_PENDING` record with no binding, no delivery attempt and no accept
  sent; bound or possibly accepted tasks keep every existing custody guard. Cost: one extra
  discovery (and an offline probe for an offline peer) per undelivered resume.

## 0.10.1 — 2026-11-09

- Colab: a failed SSH master now names its cause (#45). After a client network drop, Colab can keep
  a stale SSH session for the runtime's single connection slot (observed for 45+ minutes) and
  refuse new ones with HTTP 429; rbox reported only `Colab SSH master failed`. The master's bridge
  stderr is now captured in a private per-box `bridge.err` (mode 0600, truncated per attempt;
  OpenSSH `-f` otherwise discards it), and a failure maps `(HTTP 400|401|403|404|429|502)` to a
  fixed message. For 429 it gives the remedy: stop the runtime with the exact `colab ... stop`
  command, then `rbox ensure <box>`. No second vendor connection, kill, retry or automatic
  replacement. Residual: `bridge.err` grows with any bridge stderr for the master's lifetime.

## 0.10.0 — 2026-11-09

- New provider: Google Colab boxes (`via = "colab"`, CPU runtimes, full or low trust). See
  `docs/colab-boxes.md`. Configure `[colab] cli = "<path to the colab CLI>"` and, per box,
  `machine = "<session name>"` and a non-root `user`. rbox never installs the CLI and never
  reads Google credentials; run `colab usage` once interactively to authenticate.
  - Transport: OpenSSH through `colab ssh --proxy-mode` with a dedicated per-box key. Colab
    allows one SSH connection per runtime, so rbox keeps one ControlMaster per box under a
    local flock; a multiplexed round trip takes about 0.5 s instead of 3 s.
  - Only `rbox ensure <box>` creates a runtime; every other command reports
    `no Colab runtime; run rbox ensure <box>`. A new runtime is a new identity, so bound tasks
    report the change instead of running elsewhere. Exit 255 closes the master; nothing is
    replayed.
  - Commands run as the build user through one wrapper, including output downloads.
  - Colab tasks carry no result callback, because the box cannot reach the receiver; their
    checkouts are reclaimed under the callback-less rule. `pick` excludes Colab boxes.
  - Measured on Colab Pro: a CPU runtime has 2 vCPU, 12 GiB RAM and a 226 GB disk, costs
    0.08 compute units per hour, and starts in 6 s; ensure takes 29 s. Transfer runs at about
    1.7 MB/s. An SSH-started job survived 63 idle minutes. Runtimes are capped at 12 hours
    (24 hours on Pro+).
- Use one Mac per Colab box: the lock is local and the vendor allows one connection.
- No ensure-stamp change for existing boxes.

## 0.9.3 — 2026-11-09

- One undecodable journal row no longer breaks operations on other tasks (#44). Before, a row
  this release could not read (here a version-2 spec written by a pre-release build) made
  every delta-eligible `resume` on the same Mac fail with `Unsupported task version or
  repository`, and crash-looped the box's result sender. Now scans skip such a row with one
  diagnostic: delta candidate selection (falls back to a full upload), `rbox tasks` (lists it
  as `undecodable: <reason>`; `--json` carries `error`), local retention, and the box worker
  and result sender. Commands on the undecodable task itself still fail.
- Decode errors name the task, field and value, for example
  `task <id>: spec version 2 is not supported (this release reads version 1)`.
- Box cleanup treats a row as eligible only when its spec is a JSON object with `version` 1;
  anything else keeps its files.
- A hermetic test keeps every generated script passed as one argument under the Linux
  131072-byte limit; the instabox ensure probe has the least headroom (2.8%).
- Upgrade: the ensure stamp changes; run `rbox ensure <box>` once per box.

## 0.9.2 — 2026-11-09

- Box disk used by tasks is retained for 24 hours by default instead of 7 days, and the
  hourly loop enforces it. Defaults that were 7 days are now 1 day: `rbox clean --older-than`,
  the target cache TTL (`cache_ttl`, renewed on each use), jobs, sync temps, checkouts, delta
  bases and legacy warm records. An explicit `--older-than`, `--cache-ttl` or per-box
  `cache_ttl` still overrides the default.
- The hourly loop now removes eligible terminal `task-work/<id>` checkouts older than the
  retention age even above the free-space floor; before, it removed them only under pressure.
  Admission keeps pressure-only behaviour.
- The frozen inputs of terminal tasks (`inbox/objects/<id>/input`) now expire after the same age
  and eligibility as their checkouts, through safe `rbox clean` and the hourly loop. Before, they
  were never removed: one box held 7.0 GiB of inputs for 393 tasks. `runtime/`, logs, records
  and the journal are kept, because box services execute retained runtimes, and records carry
  results and duplicate-delivery identity. Dry runs report input expiry.
- Upgrade: the ensure stamp and `GC_VERSION` change again; run `rbox ensure <box>` once per box
  from an upgraded client. Specs stay version 1, so 0.9.x clients and box workers interoperate.

## 0.9.1 — 2026-11-09

- Task checkouts without a result callback are reclaimed again (#43). Low-trust boxes never
  receive a callback, and neither do submissions made while no result receiver was configured,
  so their `task-work/<id>` was never acknowledged and never removed: a box could fall below its
  free-space floor and refuse tasks. Such a terminal task (`SUCCEEDED`, `FAILED`, `NOT_STARTED`)
  is now eligible for safe retention after `--older-than` and for disk-pressure cleanup, oldest
  first, under the existing log lock, descriptor pinning and private quarantine. A non-regular
  or unreadable `callback.json` retains the checkout. Tasks with a callback still require
  acknowledgement. The box record and log are kept, so `task` and `task-log` keep working;
  staged outputs go with the checkout, as before.
- Upgrade: the embedded cleanup code changes the ensure stamp and `GC_VERSION`. A stamp
  written by an older revision is never restored automatically, so every box reports
  `FOREIGN STAMP` until `rbox ensure <box>` runs once from an upgraded client. The hourly loop
  reloads at its next wake after ensure.

## 0.9.0 — 2026-11-09

- Declare task outputs and fetch them by task ID (#39): `rbox submit … --output <path>`
  (repeatable, literal paths) and `rbox task-fetch <id> [dest] [--force]`. After the command
  exits, the box snapshots each declared file or directory under the task's locks into a
  private archive with a bounded manifest bound to the spec and attempt identity. `task-fetch`
  downloads only from the bound box, validates every member locally (no links, devices or
  escaping paths; bounded counts and sizes), verifies size and SHA-256, keeps source mtimes,
  and exits 1 naming missing or invalid outputs. A live `rbox task` inspection lists
  `missing_outputs`. Outputs are an optional key in version 1 specs: specs without outputs are
  byte-identical, and older clients and box services keep working; a task executed by an older
  box worker stages nothing and `task-fetch` reports its outputs unavailable.
- The delta-retention test gives fixtures distinct mtimes instead of relying on creation order.

## 0.8.1 — 2026-11-09

- `resume` no longer re-delivers a task that a rollback-prone box may already have accepted
  (#36, #37). When delivery was attempted, an accept may have been sent and the box says
  MISSING, `resume` records `UNKNOWN` ("acceptance uncertain … command was not rerun") before
  the stamp check and uploads nothing; observers never make this transition. `accept_sent`
  returns to false only when the request never left the client or the receiver signals an
  explicit refusal before publication. Never-attempted tasks and normal boxes still deliver.
- `rbox task` shows the box's attempt count, attempt token, store instance, seq and launch
  marker when known, and warns once when the attempt token changes. Display only.
- `task-log` separates a missing, unreadable or truncated terminal log (`log unavailable`,
  exit 1) from a complete empty one (#38), refuses discarded tasks without contacting the box,
  and ends with one `rbox:` stderr summary of state, exit code and log size. Stdout bytes are
  unchanged. `TASKS.md` explains silent `set -e` failures and an ERR trap.
- `remote_slots` reads queue detail from a fresh observation instead of a 1 s wait.

## 0.8.0 — 2026-11-08

- Resume makes progress over slow, flapping relays (#42): chunk receivers read with a 60 s
  no-byte idle deadline, so a stalled chunk from a dead attempt releases the staging lock and the
  next resume continues from the receiver-confirmed offset. Progress no longer prints an
  unqueried offset as 0, and a failure before delta/full selection reports an unknown wire size.
- A sync whose client stopped sending releases the box slot (#40): the archive stream is read
  with a 180 s no-byte idle deadline, tar is reaped and slot, locks and holder are released;
  an empty archive is refused. `rbox list` shows IDLE for the holder's stream beside AGE.
- Resume explains a large delta by listing frozen members absent from the base (#41).
  `RUNNING.md` documents no-sync runs (`rbox run --dir … --repo …`) and stable `--to` checkouts;
  `TASKS.md` explains why frozen-input scope changes grow a delta.
- Tests no longer depend on Git history, so `tests/verify-tasks.sh` passes on depth-1 task
  checkouts; the hermetic layout gate passes again.
- Add Simular as a second low-trust provider with MCP discovery, a configured local CLI,
  dedicated build-user sudo commands, and binary stream verification with exit acknowledgement.
  Truncated output fails with exit 255; no API key enters command arguments or remote payloads.

- Automatically prune settled local upload artifacts and terminal payloads older than 24 hours,
  retaining recent delta bases without rehashing payloads. Cleanup failures never reject an
  accepted submission. Completed tasks remain observable after pruning; discarded resume is refused.
- Add optional per-box `distro = "arch"` with native pacman packages and bounded lock waiting.
  Debian remains the default with unchanged stamps; Arch rejects Playwright configuration.
- Reclaim acknowledged terminal task checkouts oldest first under disk pressure, before
  target eviction, in admission and the hourly loop. Stop at 1.5 times the free-space floor;
  retain inbox evidence and keep seven-day task-work retention above the floor.

- Wire instabox discovery and SSH transport into box commands. Low-trust boxes enforce
  repository and environment admission, scanned shallow uploads, and callback-free submissions;
  automatic selection and Tailscale pruning skip them.

## 0.7.0 — 2026-10-21

- Add `exec --result-file PATH` for an atomic, typed JSON outcome that distinguishes command
  completion from pre-launch failures, follow timeouts, and uncertain transport or box loss.
  Existing exit codes and diagnostics remain unchanged; use a distinct path per invocation.

## 0.6.2 — 2026-10-15

- Installed runtimes use their recorded source revision to recognise stamps they wrote,
  allowing automatic ensure after a box reset.
- Box state changes merge under an exclusive file lock, so a concurrent command no longer
  undoes a completed ensure; the read-only reset probe in `status` and `pick` writes no state.

## 0.6.1 — 2026-10-15

- `task-log` retries a transport failure up to three times within each 64 KiB chunk's 60 s
  budget (first attempt 30 s). When only transport fails it exits 75 with empty stdout and
  prints `log not fetched: <reason>; retry rbox task-log <id>`. (#35)
- The Rust tool installs `rustfmt` and `clippy`; provisioned boxes add them on the next
  `ensure`. (#34)
- `clean` reclaims lockless `sync.task-*` staging older than one hour, for full and delta
  uploads, only while holding the exclusive `~/.rbox` lock that receivers hold shared. (#33)
- A fence or delivery refused because the box identity changed since binding is reported as
  `identity changed` instead of `transport error`. The refusal itself is unchanged. (#32)

## 0.6.0 — 2026-10-14

- Retirement refuses sent or legacy-unknown acceptance requests on rollback-prone boxes, even
  after a confirmed fence. Delivery errors survive diagnostic journal failures, and equal
  delta/payload digests use full upload to prevent staging deadlocks. (#30, #31)

- Resume reports the failing delivery step, classified transport cause and acknowledged bytes;
  local receipts and inventory retain the last delivery error until acceptance. (#30)
- Upload progress adds measured rate and ETA, including a cached estimate before uploading.
  Status exposes the discovered direct/DERP path and locally measured delivery rate. (#31)
- Attempted local tasks can be discarded or rebound only after a durable receiver refusal fence
  confirms they were never accepted in their bound boot generation. Lost responses retain custody. (#30)
- Durable tasks freeze plain-tar payloads and deliver resumable copy/literal deltas against
  verified archives retained by the box. Reconstruction verifies the frozen size and SHA-256
  before acceptance; unavailable bases fall back to full upload with the same task identity. (#31)
- Retained delta bases are limited to two per repository and 1 GiB total, with shared locking
  for reconstruction, eviction and clean/GC accounting. Existing frozen gzip tasks still deliver. (#31)

## 0.5.0 — 2026-10-13

Upgrade: install the new client on every machine, then run `rbox ensure <box>` once per box
(helper bytes and the receipt protocol changed). Issues: #26, #28, #29.

- Task receipts and inspections include the remote row sequence, private store instance ID and
  sandbox launch ID when available. Missing accepted tasks report launch changes, store replacement
  or sequence reuse as `UNKNOWN`, without replay; a fresh submit remains the operator's decision. (#26)
- Fleet status adds `rollback_prone`; list shows `ROLLBACK-PRONE` when the sandbox launch marker
  exists, using the existing per-box probe.
- Legacy jobs and durable task commands inherit no box, maintenance, repo or slot lock descriptors.
  Unused slot descriptors close after acquisition. Completion and signal termination clean the
  command process group with TERM, then KILL for any member left after 0.2 seconds, and release
  leases before terminal publication. (#29)
- Durable task observation after tailnet identity replacement requires ensure, then queries the
  original record. Matching payload hash, HEAD and spec digest recover the original outcome with
  identity-change detail; missing originals become `UNKNOWN` with fresh-submit guidance. Bindings and replay rules persist. (#28)
- Rolled-back task states become `UNKNOWN` without a kick; identity-changed inspection stays read-only.
- A per-task observation lock covers inspect requests, acceptance receipts and pushed completions;
  obsolete responses and late receipts preserve newer states and still record receipt markers.
- Store instance reads use `O_NOFOLLOW` to refuse symlink replacement while retaining atomic creation.
- Optional per-box HTTPS wake requests run before targeted CLI work, including durable task commands.
  Private token files, success-only debounce (600 seconds by default), and stderr-only diagnostics
  keep failures nonfatal and submit/resume stdout intact. Fleet inspection and internal probes never wake.

## 0.4.1 — 2026-10-13

- `[[box]] slots = N` (default 1) runs different repos concurrently while serializing each repo;
  ensure and reclamation retain exclusive maintenance access. Run ensure after changing capacity. (#24)
- Fleet views show every holder and free slots; pick uses available capacity. QUEUED task receipts
  include queue position and tasks ahead, even on wait timeout. WAITING includes inbox tasks;
  run/sync/exec announce blocking holders before waiting and timeout names every holder. (#25)
- Matching-stamp ensure remains lock-free while jobs run; admission reclamation skips repositories
  whose lock is held; the coordinator falls back to one slot for an invalid capacity file.

## 0.4.0 — 2026-10-13

Upgrade: install the new client, then let boxes re-ensure on first use (helper bytes changed). Tasks frozen
by 0.3.0 clients still deliver through the self-contained receiver. Issues: #17-#23.

- Fetch rejects regular files whose size or nanosecond modification time changes during
  archiving with `file changed as we read it`, leaving no destination instead of a silent prefix.
- Sync/exec and fetch produce stdlib tar archives without xattrs or generated macOS metadata,
  preventing GNU tar's per-file `LIBARCHIVE.xattr` warnings. Untracked, task and ensure archives
  also omit xattrs; adding local xattrs does not change a frozen task payload's digest. (#22)
- `fetch` into an existing local directory uses the remote basename, with or without a trailing
  `/`; a missing directory ending in `/` is refused. Existing final paths remain protected.
  `fetch --force` atomically replaces regular files only and refuses directory or symlink targets. (#21)
- `fetch` accepts symlinks to destination directories, checks archive roots against requested basenames,
  and claims new file or directory names exclusively, including on filesystems without hard links.
- `tasks` lists local durable tasks, newest first, with box/repo/state filters, a default limit
  of 20, submission timestamps and full JSON records. (#17)
- `resume --box` rebinds provably undelivered tasks without changing their frozen payload hash;
  acceptance verifies a separate effective-spec digest, destination stamp and admission limits.
- `task-discard` permanently marks undelivered tasks `DISCARDED`, retaining their payloads.
  Journal transactions fence both mutations against upload; receipts and uncertain delivery
  attempts forbid mutation. Older bound tasks are treated conservatively as uncertain. (#18)
- Old-client bindings written after migration also forbid rebind/discard; new bindings record
  fence support. Rollback journals use `synchronous=EXTRA` and macOS `fullfsync=ON` for durable fences.
- `resume --box` with the current box continues delivery even after an upload attempt.
- Fleet and ensure share authenticated reachability probes with failing steps and measurement
  ages. Online=false peers get one SSH `true` probe (5 s connect, 10 s total); failure reports
  `offline (tailnet-offline)` without spending the command's timeout. Success permits normal
  execution and panel metrics. `pick` conservatively excludes Online=false peers. Timeouts with empty
  stdout are reported as timeouts, with a remote-command phase when its start was confirmed. (#20)
- Task waits reserve time for inspection retries with bounded backoff. Receipts add only
  `observation_age_s`; the existing last-success `observed_at` is unchanged. Tasks are never replayed
  or cancelled by inspection failures. (#20)
- Target reporting streams directory entries with deadlines and a 4096-entry limit per repository.
  Large directories report unknown sizes within the scan budget. The reclamation component changes,
  so boxes re-ensure once to install the updated helper. (#20)
- Task delivery resumes from a durable box-side byte offset with bounded, fsynced 4 MiB chunks.
  The rebind/discard fence commits before offset lookup or chunk upload; acceptance applies the rebind overlay.
  `resume` reports bytes sent / total and the direct or relay (DERP region) transport when available.
  Size and digest verification precede acceptance; digest failure discards the partial. (#23)
- Acceptance supports older frozen runtimes without `rbox/delivery`. Concurrent retries reuse the
  committed receipt, missing staging reports a clean retry error, and cleanup skips locked partials.
  Receive-path hashing uses bounded reads without requiring `hashlib.file_digest` on the box.
- RESET auto-ensure accepts only an absent or strictly owned writer record, including the check
  under the lock. Corrupt, old-format and foreign records require explicit ensure; list/status/pick
  show FOREIGN STAMP. Writer timestamps and client reset detection times no longer authorize writes.
- Resume preserves the task's frozen stamp: matching boxes deliver without ensure; mismatches require
  the current config to compute that frozen stamp. Refusals retain the ID and report all three stamps.
- Automatic stamp ownership uses the remote writer's host, user, config hash and rbox revision,
  never shared local stamp history. RESET rechecks foreign writers under the lock; readiness labels
  identify foreign stamps explicitly.
- `resume --lock-timeout S` defaults to 60 seconds for auto-ensure; timeout returns 75 with holder
  details and retains `LOCAL_PENDING`. Scheduling record writes refuse temporary symlinks and hard links;
  ensure's holder records are written as the build user.
- Sync and missing-task `resume` use exec's automatic ensure policy for RESET and owned stale stamps;
  foreign stamps still require explicit ensure. `list`, `status`, `doctor` and `pick` distinguish them. (#19)
- Lock timeouts include the live scheduling holder's kind, ID, PID, client host and age when known.
  Ensure records its holder and releases the lock before completion; stale records report unknown. (#19)

## 0.3.0 — 2026-10-12

### Durable task runtime

- The supervisor runs from a stdlib launcher (`rbox/launcher/supervisor.py`) that takes its lock
  before importing anything outside `rbox/launcher/`, backs off coordinator crashes from 1 s to
  300 s, and replaces an idle coordinator whose heartbeat stops. Coordinators adopt the newest
  accepted runtime between attempts. (#8, #12)
- The launcher, coordinator and result sender stop on SIGTERM and SIGINT. Their handlers set a
  flag instead of a `threading.Event`, which could deadlock against a waiting loop. (#15)
- An environment stamp rejection inside an attempt ends `NOT_STARTED` with expected/actual 12-hex
  prefixes (or `missing`/`invalid`) in the detail (at most 300 characters) and the task log, plus
  the differing component names when known. The attempt shell records a token-named verdict before
  exiting; a busy journal cannot replay a rejected task. (#3)
- Transient observation failures keep a sanitized `observation_error` and `observed_at` in task
  receipts. Retry decisions are unchanged except that `connection closed`, `context deadline
  exceeded`, `temporary failure in name resolution` and `could not resolve hostname` are transient. (#6)
- Only `permission denied` and Tailscale's `tailnet policy does not permit` diagnostic make a
  delivery or observation failure permanent; other text containing `policy` stays transient. (#13)

### Sync, fetch and ensure

- Sync imports bundles with `git bundle unbundle`, so a full sync restores complete history even
  when HEAD is unchanged on a shallow box checkout. Box `fetch.fsckObjects` and
  `transfer.fsckObjects` settings do not apply to synced objects. (#11)
- `fetch` reports empty, truncated or corrupt archives as errors and extracts with the tar data
  filter where available. (#9)
- The HiBoss node and the reclamation loop start with every descriptor above 2 closed, so `ensure`
  returns when the box-side bootstrap exits. Loops already running keep inherited descriptors until
  they restart. (#16)
- `ensure` treats the reclamation loop as running only when a build-user process with the exact
  loop command holds the granted `gc.run` lock; any other holder fails `ensure` with its pids and
  is never signalled. The loop waits up to ten seconds for a momentary lock probe at startup. (#10, #14)

### Upgrade

- Every box re-ensures once because the environment stamp format and the shipped scripts change.
- A supervisor started by 0.2.0 or earlier needs one restart while its inbox is idle to run the
  launcher; see TASKS.md.

### Earlier changes in this release

- Ensure stamps hash named installation components instead of the rbox version. Identical
  scripts and configuration share a stamp across versions; mismatches name differing components
  from `~/.rbox/stamp-components.json`, with stamp prefixes for older boxes. HiBoss credentials
  contribute only a keyed digest. Every box re-ensures once after this stamp format change. (#1)
  HiBoss key files strip one trailing LF, preserve spaces and reject control characters; HMAC keys
  derive from length-prefixed UTF-8 bytes. Bootstrap rechecks the accepted stamp under the box lock.
  Delivery of older frozen runtimes without component diagnostics reports stamp prefixes and the
  `rbox ensure <box>` remedy. Tasks accepted before the upgrade retain their original frozen agent:
  a mismatched stamp refuses execution silently, without a diagnostic.
- Reclamation loops validate replacement syntax and the generated line-4 `GC_VERSION` assignment
  before reloading, retaining the current loop and logging invalid replacements. The lifecycle and
  loop reject symlinked `gc.run` locks. Every box re-ensures once because the loop script changes. (#10)
- Remote cleanup handles empty arrays under Bash 3.2 nounset; local submodule tests supply
  a stdlib timeout adapter when coreutils is absent, with remote shell compatibility guards. (#5)
- Remote paths in `sync --to`, `exec --to`, `run --dir` and `fetch` rewrite locally expanded
  home paths to `~` with a hint to quote the tilde. (#2)
- Per-box HiBoss cards show completed work over 24 hours with success/failure counts and durable
  queued/preparing tasks. Collection is read-only; unavailable records show `?`, and layout upgrades
  replace the existing card definition in place.
- Disk reclamation runs at admission and hourly across every box, with expired targets,
  unscoped safe cleanup, stale-executable pruning and LRU target eviction under pressure.
  `ensure` starts a detached build-user loop without an init-system dependency, removes legacy
  systemd units on full bootstrap and checks the lifetime singleton lock even when the stamp matches.
  Lifecycle files are created as the build user; no PID-based signaling is used. Changed scripts
  are replaced atomically and adopted through `exec` at the next wake after the installed file's
  `GC_VERSION` changes. A dead loop restarts on
  ensure without rewriting a matching stamp. Reboot or container restart stops the loop until the
  next ensure; admission reclamation still runs before every job. Each iteration sleeps one hour
  plus up to 15 minutes of random delay. Every box re-ensures once because the shipped loop
  changes the stamp.
- `run`, `exec` and `submit` accept `--cache-ttl <N>d|<N>h`; the scheduling default is `7d`.
  Completion preserves the longer existing cache expiry and immediately removes per-job tmp.
  Durable tasks freeze their TTL; legacy specs use seven days. Per-box `min_free_gib` overrides
  the scheduling floor in selection, admission and hourly reclamation.
- `rbox clean` without `--repo` now means all repos at safe/cache levels. Target-level cleanup
  requires `--repo` or `--all-targets`; `--expired` selects only expired targets and supports dry-run.
- Stream generated shell scripts without argv size limits; retain definitive startup failures as
  `NOT_STARTED` without a command exit code and cap abandoned preparation attempts at three (#4)

- Per-box `tools` replaces `role`, `rust` and `foundry`; configs containing the removed keys
  fail with a migration message. Declare Rust, Foundry, Node and Playwright versions in `tools`,
  or omit it for a base-only box. Playwright requires Node in the same box.
- `ensure` restores base packages followed by declared tools in fixed order, verifies Node
  tarball checksums and launches Playwright Chromium. Node is available in jobs and login profiles.
  Every box re-ensures once because the environment stamp changes.
- `pick --tool NAME` is repeatable and requires every requested tool before probing;
  `--role` is removed, and candidate diagnostics include declared tool names.
- Repository warm-cache affinity in `pick` respects the lowest priority among idle, non-reset
  eligible boxes; preferred affinity remains unchanged, and the full ranking is documented.

## 0.2.0 — 2026-10-11

### Durable tasks

- `submit` freezes command inputs, HEAD and payload hash in a persistent local record without
  contacting the box. `resume` delivers that same task to a persistent remote queue.
- A detached worker executes accepted tasks independently of the submitting client. Lost
  acceptance responses and observation deadlines do not replay the command.
- `task` and `task-log` preserve the original task identity, command exit code and log cursor.
  An unreachable observation retains the last-known state; missing accepted tasks become `UNKNOWN`.

### Completion delivery

- `results install` registers a background receiver on macOS and exposes it through private
  Tailscale Serve HTTPS on port 9443. New submissions include a task-scoped callback capability.
- A separate remote sender persists results and retries delivery after receiver downtime.
  The receiver verifies identity and the complete log, then persists completion before acknowledging it.
- Lost acknowledgements retry the same bytes. Late acceptance and polling responses cannot
  overwrite a confirmed completion. Received results are readable locally while the box is offline.
- HTTPS connects through addresses from the Tailscale peer map to avoid fake-IP DNS interception,
  while retaining certificate verification for the original endpoint hostname.
- HTTPS setup timeouts preserve diagnostics for inspection and subsequent installation attempts.

### Upgrade

Update the checkout to `v0.2.0`, then run:

```sh
bin/install-local
rbox results install
rbox results status
```

The installer atomically switches the CLI to an immutable, credential-scanned runtime and keeps
earlier runtimes available to running clients. Updating Git alone does not update the installed CLI.
The version is part of environment stamps; run `rbox ensure <box> --lock-timeout 60` before delivery.
Existing frozen tasks without callback metadata continue using `task` and `task-log`.
An already running remote result sender keeps its loaded runtime until restarted.
See [durable task operation](TASKS.md) for states, delivery and recovery.

### Verification and limitations

Completion-specific remote tests cover multi-chunk delivery, receiver downtime, lost acknowledgements
and verified TLS, including rejection of a wrong-host certificate. A real 125-second task delivered
all 150,035 log bytes and its original exit code without command replay.

The preceding implementation gate passed 439 unit tests and 43 E2E tests, with one skipped E2E test.
Six E2E failures or errors also occurred in the earlier baseline: full-history synchronization and
ensure/reset refusal tests. The complete gate is not green; those issues remain unresolved.

The receiver currently installs automatically on macOS only. Submission has no automatic uploader.
Remote worker and sender supervisors have no OS boot registration; a later task request restarts
them after reboot. Completion is acknowledged only after full log delivery. Retained results and
logs have no TTL, garbage collection or aggregate size cap. Transport retries never replay commands.
