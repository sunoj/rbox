<!-- Receipt markers and accepted-task loss diagnostics for snapshot-based box stores. -->
<!-- Describes the private store identity, inspection protocol and operator recovery decision. -->
# Detecting lost accepted tasks

Receipts and inspections carry `seq` (remote database row sequence), `instance` (a random ID in
the private, durable `tasks.sqlite.instance` file beside the database), and `launch` (the stripped
contents of `/run/agent-store-fuse/launch-id`, or empty when absent). The local journal preserves
the first observed receipt's markers. Store IDs persist across reopen and do not use boot ID or hostname.

When an accepted task is `MISSING`, inspection returns current markers and `seq_owner`, the task
now occupying the recorded sequence, or empty. The client records `UNKNOWN`: a launch change reports
rollback; an instance change reports store replacement; sequence reuse reports fork or rollback
and names the other task. In that priority order, the first matching diagnostic wins; no matching
evidence keeps the generic missing-task detail. Re-verifying with a fresh submit is the operator's
decision, since the original command may have produced external effects before its records were lost.

Status JSON includes `rollback_prone`; list flags `ROLLBACK-PRONE` when the launch marker exists.
The check shares the existing per-box probe. Its presence identifies a platform with a relaunch
marker; unchanged or unavailable markers cannot establish whether a rollback occurred.
