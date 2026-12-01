<!-- Optional per-box status card producer for a HiBoss server. -->
<!-- Companion to docs/ensure.md; examples use synthetic endpoints. -->
# Per-box HiBoss node

HiBoss is an optional external status dashboard. rbox works without it; skip this page unless
a HiBoss server is available. Low-trust boxes never receive a HiBoss node.

Add a top-level `[hiboss]` table to `boxes.toml` with `server = "https://hiboss.example.com"`
and `binary = "~/Downloads/hiboss-linux-x86_64"` (a local Linux x86_64 HiBoss binary).
Put each box's own agent key on one line in `~/.config/rbox/hiboss/<box>.key`, with mode
`0600`. With `[hiboss]` configured, `rbox ensure <box>` always ships the binary and installer
and installs the standalone Python 3.11+ producer with a detached supervisor loop.
The payload includes a private build-user config only when the key file exists. Otherwise,
an existing root HiBoss config is copied to the build user with mode `0600` and removed
from root if the build user has none. A supplied key takes precedence; an existing
build-user identity is retained without one. With no identity, ensure reports this and
completes without starting the supervisor. Adding a key later changes the stamp
and the next ensure starts the supervisor. The stamp covers all shipped files, including
script, binary and supplied config changes. Credentials travel over SSH stdin, never in
command arguments. The supervisor runs as the build user, outside `rbox run` and its build lock.
It restarts the producer 30 seconds after any exit and needs no systemd or session bus.
Its process-group leader is recorded in `~/.rbox/hiboss-node.pid`; a new installation
stops that group before starting its replacement and checks the new PID after one second.
An unchanged stamp remains a no-op; use `ensure --force` to restart the supervisor.

The supervisor sets `RBOX_BOX_NAME` to the declared box name and `HIBOSS_PROJECT=rbox`.
Cards use that name as their title and `box-<name>` as their task key; standalone nodes
fall back to the hostname when `RBOX_BOX_NAME` is absent. Each card shows CPU, load, memory,
home-disk space, uptime, lock holder, waiting clients, running jobs, completed work over 24 hours,
durable queued work and the last 60 CPU samples. **Completed (24h)** shows a total and `ok / failed`
counts for legacy `run`/`exec` jobs and durable tasks; non-zero exits and durable `FAILED`,
`NOT_STARTED`, `UNKNOWN` or `CANCELLED` states count as failed. **Queued** shows `queued` and, when
non-zero, `preparing` counts from durable `QUEUED` and `PREPARING` states. Waiting clients still counts
build-lock waiters. These fields read `~/.rbox/inbox/tasks.sqlite` in SQLite `mode=ro` with no
lock wait (an absent database means zero tasks) and existing `~/.rbox/jobs/<id>/` records.
Completion time is the `exit` file's mtime; terminal tasks without that file use
`~/.rbox/inbox/objects/<id>/log` mtime as an approximation of when their attempt ended.
Only times from exactly 24 hours ago through the current tick are included. Task IDs in the
journal are excluded from legacy job counts, so each task/job counts once even with both records.
An unreadable source, corrupt record or missing terminal-task timestamp shows `?` for the affected
field; a busy database obscures both fields without delaying the tick. The producer makes no
changes to these sources or their schema. Updates run every 60 seconds; visibility renews every
six hours with a seven-day TTL. CPU starts with a gap
until two samples exist. `~/.rbox/hiboss-node.json` preserves the card across node restarts;
a new boot completes the cached previous card before publishing another. On process start
and after publishing, the node lists the agent's cards and completes other running cards
with the same box task key, including cards left behind by a VM reset. CLI failures retry on
the next tick; lease recovery uses the suggested epoch once per process. Inspect failures
in `~/.rbox/hiboss-node.log`. The separate Mac fleet publisher also completes other running
cards with its `rbox-fleet` task key. Box and fleet layout changes replace the definition in place;
changes to the title, task key, lifecycle or explicit session require a new card.
