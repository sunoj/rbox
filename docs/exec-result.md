<!-- Typed outcome contract for synchronous exec callers. -->
<!-- Describes the versioned JSON protocol and stable failure reasons. -->
`exec` remains a synchronous sync/start/observe wrapper outside the durable task queue.

`exec --result-file PATH` atomically replaces PATH with a version 1 JSON object containing
`phase`, `job` (ID or null), `command_exit` (integer or null), `reason`, and one-line `detail`.
The parent directory must exist. Before any work, rbox atomically writes a provisional
`unknown` / `interrupted` outcome with null job and command exit fields. If this write fails,
rbox reports the error and exits 1 without contacting the box. A failed final write reports
the error without changing the original exit code, leaving the provisional outcome in place.
Replacement preserves an existing destination's mode; a new file uses mode 0644.
Use a distinct PATH per invocation: concurrent invocations sharing one PATH are
last-writer-wins, so one may overwrite another's outcome.
`completed` means the job's own completion marker was observed, including command exits 75, 69,
124, and 76. `not_started` proves no job launched; `timed_out` means the follow window expired
and the job continues; `unknown` means a job may have started without observed completion.
Only `completed` sets `command_exit`; a missing launch acknowledgement is `unknown` even when
no job ID is available. Existing process exit codes and diagnostics are unchanged.

Stable reasons are `lock_timeout`, `disk_refused`, `offline`, `stamp_mismatch`, `ensure_failed`,
`sync_failed`, `unreachable` and `launch_error` for pre-launch failures; `completed` for observed
completion; `follow_timeout` for an expired wait; and `transport_lost`, `box_lost`,
`interrupted`, or `internal_error` for uncertain outcomes. `unreachable` (exit 75) means the
Tailscale CLI is sandboxed, so `exec` was refused before sync. Invalid exec input uses
`not_started` / `launch_error`.
A RuntimeError during box selection, wake, or discovery before exec handling remains
`unknown` / `internal_error`; these early failures are classified conservatively.
