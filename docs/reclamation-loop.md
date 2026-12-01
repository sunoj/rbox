<!-- Lifecycle and reboot behaviour of the detached hourly disk reclamation loop. -->
<!-- Companion to RUNNING.md; generated scripts live in rbox/clean/timer.py. -->
# Hourly reclamation loop

`ensure` installs `~/.rbox/gc-loop.sh` and starts it as the build user with `setsid nohup`,
a fixed environment and the build user's home as cwd. It holds `~/.rbox/gc.run` with `flock -n`
for its lifetime, runs reclamation, then sleeps 3600 seconds plus a random 0–900 seconds.
Every child closes the lock descriptor, so an orphaned routine or sleep cannot retain it.
Held maintenance or box locks are successful skips; the loop retries after its next sleep.
Full bootstrap and matching-stamp ensure run the same lifecycle script as the build user via
absolute `/usr/sbin/runuser`, with an empty environment and fixed PATH. Root only removes the
legacy root-owned files; the build user creates every lifecycle file under `~/.rbox`.
The lifecycle serializes installation with `gc.lock` and atomically replaces the script only
when its content differs. Only flock exit 75 means `gc.run` is held and the loop is alive;
open failures and other flock errors fail ensure. A dead loop is started
and ensure waits up to five seconds for its lock; delayed launches cannot stack live loops.
No lifecycle operation signals a process or consults a PID file.
A generated loop embeds `GC_VERSION`, the SHA-256 of its script body without that line.
At each wake it reads only the installed file's `GC_VERSION` line and uses `exec` when that
version differs from its executing constant, in the same process with its lock retained.
Updates take effect at the next wake after the installed file's `GC_VERSION` changes.
If the file is missing or has no version line, the loop keeps running;
admission-time reclamation is unaffected. A matching stamp is never rewritten by the lifecycle.
The loop does not survive a reboot or container restart until
the next ensure; admission-time reclamation still runs before every job.
No init system is required. Full bootstrap removes legacy `rbox-gc-<user>.service`/`.timer` units and
their `/usr/local/lib/rbox-gc-<user>.sh` script, disabling units when `systemctl` is available.
The shipped loop and effective disk floor are part of the stamp, so every box re-ensures once
after this update.

Each idle pass expires eligible terminal task checkouts and frozen inputs older than 24 hours,
even above the free-space floor. Callback tasks require acknowledgement; running, UNKNOWN and
log-locked tasks stay retained. Admission does not run this age pass. Pressure checkout eviction
and target reclamation keep their existing ordering. Manual safe cleanup uses the same expiry
rules and supports `--older-than` overrides and dry-run reporting.

Runtimes, inbox logs and durable records have no automatic TTL. Live supervisor, coordinator and
result-sender services execute from task runtimes. A 2026-11-09 measurement found
7.0 GiB of inputs, 0.5 GiB of runtimes and 27 MB of logs in 393 objects (8.0 GiB total), plus
4.2 GiB in 12 checkouts. See [Reclaiming disk](../RUNNING.md#reclaiming-disk) for all class ages,
triggers and retention exceptions.
