# Google Colab boxes

This provider uses the separately installed
`google-colab-cli` and OpenSSH. Measurements below were supplied from CLI 0.7.5 on Colab Pro
on 2026-11-09; the implementation tests use fake executables only.

## Configuration and authentication

```toml
[colab]
cli = "~/.local/share/colab-cli-venv/bin/colab"

[[box]]
name = "box-e"
via = "colab"
machine = "rbox-box-e"
user = "builder"
jobs = 2
tools = { rust = "stable" }
packages = ["build-essential", "pkg-config", "libssl-dev", "python3.13-venv"]
```

Colab images point `python3` at 3.13 (Ubuntu 24.04 ships 3.12), while base bootstrap installs
`python3-venv` for 3.12. The `rust` tool builds its ziglang venv with `python3`, so declare
`python3.13-venv` (matching `python3 --version` on the runtime). Without it, ensure fails in
`ensurepip`.

Install the CLI yourself, then run `colab usage` once interactively to authenticate.
The CLI owns OAuth credentials in the OS keyring. rbox never reads, stores or forwards
Google credentials, and no secret is placed in argv. `rbox doctor` checks that the configured
CLI exists and is executable. rbox allocates CPU runtimes unless the box names a GPU: `gpu = "L4"` (one of `T4`, `L4`, `G4`, `A100`,
`H100`) passes `--gpu` when `ensure` creates the runtime. Availability depends on the Colab tier, and a GPU
runtime spends compute units faster. The field changes the box's config hash; a running runtime keeps the
accelerator it was created with, so stop it and ensure again to change it. TPU and high-memory flags are
not offered.

`machine` is the owned session name, matching `[a-z0-9][a-z0-9-]{0,39}`. Build users cannot
be root. Trust defaults to `full`, allowing `hiboss` and `after_ensure`; `wake` is rejected.
For `trust = "low"`, configure nonempty `repos` and optional `env_allow` as described in
[Low-trust boxes](low-trust-boxes.md); credentials and hooks are then excluded by those rules.
Neither `pick` nor automatic box selection chooses Colab, even with full trust, because
allocation consumes compute units. Name the box explicitly.

`rbox stop <box>` releases the runtime when the work is done, so it stops spending compute units.
It runs `stop` against the box's own session file (the plain CLI's session list does not show
rbox's runtimes), then lists sessions again and fails if the runtime is still there. A box with no
runtime is a no-op; non-Colab boxes are refused. Stopping destroys the runtime disk, so `stop` first
observes the runtime's unfinished tasks and pulls each finished task's state, exit code and complete
log into the local store; `rbox task` and `rbox task-log` then answer from that copy. It names any
task still unfinished, which the stop destroys. Task outputs are not copied: fetch them first.

## State and transport

State is isolated under `<state>/colab/<box>/`, mode `0700`, where `<state>` defaults to
`~/.local/state/rbox` (or `$XDG_STATE_HOME/rbox`). It contains `sessions.json`, a dedicated
`id_ed25519`, and `known_hosts`. Every CLI invocation receives this session file with
`--config`; your personal CLI session state and SSH keys are not used.

Discovery runs `sessions` to prune stale records and reads the endpoint. It never allocates
a runtime. Missing sessions appear online with path `absent`. Runtimes are created only by
`rbox ensure <box>`; other operations refuse an absent runtime and ask you to ensure it.
Endpoint changes use the existing RESET and automatic ensure flow. Ensure creates the build
user and its home. SSH logs in as root for administration; build commands switch to the
configured user with `sudo -n -u … -H` and start in that user's home. Interactive SSH opens
that user's login shell. Ubuntu runs in a container without systemd; rbox's existing detached
cleanup loop needs no systemd service.

The measured plan permits only one SSH connection per runtime; a second fails with HTTP 429.
A per-box flock serializes session creation and OpenSSH ControlMaster startup. Channels reuse
that master (`ControlPersist=600`), including concurrent probes and transfers. A dead master
is re-established on the next call. Exit 255 closes the master; the failed operation is never
replayed. Only one client may use a given Colab box at a time, with no manual `colab ssh` alongside
rbox: the vendor allows one SSH connection and the flock is local. A changed runtime identity
is rejected during recovery. Worker channels cannot fall back to a separate SSH connection.

Sockets live under `/tmp/rbox-colab-<uid>/`, whose owner and exact `0700` mode are checked.
Names hash the state directory and endpoint; the complete path is checked to be under 100
bytes. SSH ignores personal configuration and agents and disables forwarding. Colab cannot
provide an independently verified host key: `accept-new` pins it in the per-box known_hosts
under `colab-<endpoint>` for that runtime's lifetime. The next endpoint gets a new alias.

## Stale SSH session after a network drop

After a client network drop, the vendor may retain an SSH session even when the runtime is
healthy. A failed master start classifies its own bridge's captured stderr; HTTP 429
reports the runtime and the remedy. First check that no other client is using the box. If the
session is stale, run `rbox stop <box>`, then `rbox ensure <box>`.
Stopping destroys the runtime disk and running tasks. rbox never replaces it automatically.

## Failed CLI calls and fresh runtimes

A runtime can report READY before it accepts SSH. For 90 seconds after `ensure` allocates it, an
unclassified master failure is retried every 5 seconds; a classified one (HTTP 4xx/502) is not.
Errors name the failed CLI call (`sessions`, `new`, `stop`) with its exit code, timeout or HTTP
status only. The vendor's text stays in the box's private state directory, mode 0600: `cli.err`
for the last failed CLI call, `bridge.err` and `master.err` for the last master start.

## Lifetime and task outcomes

The runtime cap is 12 hours, or 24 hours on Pro+; idle reclamation can occur earlier.
Idle liveness (measured 2026-11-09, Colab Pro, CPU runtime): a `nohup` job started over SSH
that appended a timestamp every minute kept running for 63 minutes with no SSH connection and
no kernel activity. All 64 entries were present, and the runtime's `boot_id` was unchanged, so
durable tasks survive client disconnects of at least an hour. Longer idle periods and the
12-hour cap were not measured.
Reclamation deletes the runtime disk, installed tools, checkouts, running processes and remote
task records/logs. The next allocation starts cold and must be ensured.

Colab tasks freeze no `callback.json`, including under full trust, because the runtime cannot
reach the tailnet receiver. Completed callback-less tasks need no acknowledgement for normal
checkout reclamation under the existing retention rules. This does not make UNKNOWN or running
tasks eligible for cleanup.

For accepted tasks on a reclaimed runtime, existing task safety rules apply: identity changes
block observation/replay against the replacement, leaving the locally recorded outcome until
reconciliation. If a previously accepted task is observed as missing, it becomes UNKNOWN;
it is not reported as successful or automatically rerun. Local frozen inputs and receipts
survive subject to local retention, but lost remote results cannot be recovered. Tasks still
LOCAL_PENDING have not been accepted remotely and retain their pending state.

To stop the runtime manually (this terminates its work), run:

```sh
colab --config <state>/colab/<box>/sessions.json stop -s <machine>
```

## Measured performance

- CPU allocation: 6 seconds, 0.08 compute units/hour; 2 Xeon 2.2 GHz vCPU, 12 GiB RAM,
  226 GB overlay disk, Ubuntu 24.04, root login, PID 1 `docker-init`.
- git, gcc, make, rsync, flock, curl, Python 3.13 and sudo were present. Rust was absent;
  rustup took 20 seconds and a release ripgrep build with `-j2` took 109 seconds.
- Fresh SSH connection: about 3.0 seconds; multiplexed round trip: 0.53 seconds.
  Eight parallel channels succeeded through one master.
- 50 MiB transfers in each direction: about 30 seconds (1.7 MB/s), through both cat and
  rsync, with matching SHA-256 digests.
- CLI 0.7.5 has no `colab ssh -- CMD`; transport uses OpenSSH with the CLI's
  `ssh --proxy-mode`. Only ed25519 and ECDSA keys are accepted.
