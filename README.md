# rbox — remote build boxes that survive being reset

`rbox` runs builds and tests on remote Linux machines that may be reset at any time. A reset
changes the machine's SSH host key and address and wipes its toolchain. `rbox` hides all three:

- **Boxes are named, never addressed.** rbox resolves a box's name on every command, so a new
  IP is a non-event. An address never appears in the config.
- **Identity is checked for you.** A reset is detected and reported as a reset, not as a
  `known_hosts` warning to click through.
- **Transports are pluggable.** The default is [Tailscale](https://tailscale.com) SSH, where the
  tailnet authenticates the machine. Tailscale is not required: Instabox, Simular and Google
  Colab boxes are reached through their own channels. See [Box types](#box-types).
- **Environments are declared.** Each box lists its packages and tools in one TOML file.
  `rbox ensure` restores a wiped box in one idempotent step, and work commands run it
  automatically after a reset.
- **Work is durable.** `rbox submit` freezes a checkout and command locally and `rbox resume`
  delivers them once the box is reachable. The box then runs the task without the client, and
  rbox never reruns a job whose outcome is unknown.

It is a single-user tool for a handful of machines: Python standard library only, no required
client daemon, and no package to install on the box. `ensure` streams rbox's own helper scripts
over SSH; they run as the build user and need no init system.

## Requirements

**Client** (macOS or Linux)

- Python 3.11 or newer
- `git` and `ssh`
- For `via = "tailscale"` boxes only: the `tailscale` CLI, logged in, with
  [Tailscale SSH](https://tailscale.com/kb/1193/tailscale-ssh) permitted to the boxes
- For other box types: that provider's key or CLI, as its page under [Box types](#box-types) describes

**Box** (Debian/Ubuntu or Arch; the `node` and `playwright` tools need x86_64)

- For the default transport: joined to the same tailnet with Tailscale SSH enabled
  (`tailscale up --ssh`)
- Root access for the `admin` account; `ensure` creates the unprivileged build user
- `python3` 3.11 or newer on the PATH (Ubuntu 22.04 and a bare Arch `base` need it installed
  first; see [Environment restore](docs/ensure.md))

`rbox doctor` checks only the transports the config uses.

## Install

```sh
git clone https://github.com/sunoj/rbox.git
mkdir -p ~/.local/bin   # must be on PATH
ln -s "$PWD/rbox/bin/rbox" ~/.local/bin/rbox
rbox doctor
```

`bin/rbox` runs directly from the checkout; there is nothing to build and nothing to `pip install`.
Update with `git pull`. See the [changelog](CHANGELOG.md) for version changes and upgrade steps.

`bin/install-local` is an alternative for pinned installs: it copies the committed `HEAD` of a
clean checkout to `~/.local/share/rbox/releases/<rev>-<ns>` and atomically repoints
`~/.local/bin/rbox`, so clients that are already running keep their files. It scans the release
with an external `security-guard` executable expected at `~/.local/bin/security-guard` and fails
without one.

## Quick start

The steps below use the default Tailscale transport.

1. Describe a box in `~/.config/rbox/boxes.toml`
   (start from [`examples/boxes.toml`](examples/boxes.toml)):

   ```toml
   [[box]]
   name = "box-a"                 # the box's Tailscale hostname, never an IP
   packages = ["build-essential", "git", "rsync", "pkg-config", "libssl-dev"]
   tools = { rust = "stable" }
   ```

2. Check the client and bring the box to its declared environment:

   ```sh
   rbox doctor
   rbox ensure box-a
   rbox list
   ```

3. Run a command against the current checkout and stream its log. The exit code is the job's:

   ```sh
   rbox exec box-a . -- cargo test
   ```

4. Or use a durable task, which survives an offline box, a disconnected client and a lost
   acceptance response:

   ```sh
   task=$(rbox submit box-a . -- cargo build --release)   # freeze locally
   rbox resume "$task"                                    # deliver; repeat if the box was away
   rbox task "$task" --wait
   rbox task-log "$task"
   ```

`exec`, `run` and `sync` accept `auto` in place of a box name to let rbox pick one for the
repository.

## Documentation

| Topic | Document |
|---|---|
| Every config table and key | [Configuration reference](docs/configuration.md) |
| Name resolution, reset detection, stable DNS names | [Resolution and identity](docs/resolution.md) |
| Declared environments, tools, bootstrap | [Environment restore](docs/ensure.md) |
| How a checkout reaches a box | [Syncing a checkout](docs/sync.md) |
| Jobs, build targets, disk reclamation, cancellation | [Running and cleanup](RUNNING.md) |
| Offline submission, queues, outputs, completion push | [Durable tasks](TASKS.md) |
| `exec --result-file` JSON outcome | [Exec result](docs/exec-result.md) |
| Waking a sleeping box over HTTPS | [Optional box wake](WAKE.md) |
| Instabox, Simular, Colab, Devin | [Box types](#box-types) |

## Commands

| Command | Does |
|---|---|
| `rbox list` | Peers, shared probe step/age, Online hint, **RESET** and **FREE** GiB |
| `rbox status [--json]` | Probe every box: reachability, stamp, lock holder, load and free disk; `--json` for scripts |
| `rbox clean <box> [--repo PATH] [--level safe\|cache\|target] [--expired] [--older-than Nd] [--dry-run] [--all-targets] [--orphans] [--target NAME]… [--lock-timeout S]` | Reclaim disk across all repos by default; `--expired` selects only expired targets |
| `rbox pick [--repo PATH] [--tool NAME]… [--exclude NAME]…` | Choose a box; diagnostics go to stderr |
| `rbox ssh <box> [-- cmd…]` | Interactive or one-shot shell on the box; one argument is a remote shell command line (`rbox ssh box 'df -h / \| tail -1'`), several are quoted word by word |
| `rbox ensure <box> [--force] [--lock-timeout S]` | Bring the box to its declared environment; a no-op when the stamp on the box matches |
| `rbox stop <box>` | Release a Colab box's runtime so it stops spending compute units; refuses other boxes |
| `rbox prune-stale [--dry-run] [box]…` | Delete stale Tailscale devices and restore clean DNS names; defaults to every configured box |
| `rbox sync <box> <local-dir> [--to <remote-dir>] [--full] [--untracked] [--lock-timeout S]` | Copy a real Git checkout with staged and unstaged tracked edits to the box |
| `rbox run <box> [--dir <remote-dir>] [--jobs N] [--env K=V]… [--cache-ttl DURATION] [--lock-timeout S] -- <cmd…>` | Start `cmd` detached under a per-box lock; declares target lifetime and prints a job id |
| `rbox submit <box> <local-dir> [--jobs N] [--env K=V]… [--cache-ttl DURATION] [--untracked] -- <cmd…>` | Freeze inputs, command and target lifetime in a local durable record; optional HTTPS wake |
| `rbox resume <task> [--box B] [--lock-timeout S]` | Deliver or rebind; auto-ensure lock wait defaults to 60 s |
| `rbox tasks [--box B] [--repo R] [--state S] [--limit N] [--json]` | List local tasks, newest first |
| `rbox task-discard <task>` | Permanently discard a provably undelivered task; retain its payload |
| `rbox task <task> [--wait] [--timeout S]` | Original exit, bounded retries, last observation age |
| `rbox usage [--box B] [--repo R] [--since DURATION] [--json]` | Local per-box task counts, elapsed time, CPU and peak RSS |
| `rbox task-cancel <task> [--timeout S]` | Cancel an accepted durable task |
| `rbox task-log <task>` | Collect the original task log using a durable byte cursor |
| `rbox task-fetch <task> [dest] [--force]` | Fetch the task's declared output files, verified against the box's record |
| `rbox exec <box> <local-dir> [--to <remote-dir>] [--jobs N] [--env K=V]… [--cache-ttl DURATION] [--untracked] [--timeout S] [--lock-timeout S] [--result-file PATH] -- <cmd…>` | Sync, declare target lifetime, start a job, stream its log, and exit with its exit code |
| `rbox wait <box> <job> [--timeout secs]` | Block until the job ends; exit with the job's exit code |
| `rbox cancel <box> <job> [--timeout S]` | Request submitter-host cancellation; wait up to 30 s by default |
| `rbox log <box> <job> [--tail N]` | Show a job's log |
| `rbox fetch <box> <remote-path> <local-path> [--force]` | Copy back; directory links; [rules](RUNNING.md) |
| `rbox results install\|status\|serve` | Manage the local completion receiver (macOS) that boxes push task results to |
| `rbox doctor` | Local prerequisites: `tailscale` CLI, Python, config parses, state dir writable |

Run `rbox <command> --help` for the options of one command.

Exit codes shared across commands: `75` means a temporary condition (a lock or deadline not met,
or a live peer map is needed); `76` means the box was lost mid-job and the job state is unknown, so
nothing was rerun; `77` means a cancellation was refused; `79` means the job was cancelled. Any
other code from `exec`, `wait` or `task --wait` is the job's own.

## Box types

| `via` | Trust | Notes | Details |
|---|---|---|---|
| `tailscale` (default) | full | Any Debian/Ubuntu or Arch host on the tailnet | this page |
| `tailscale` + `devin` | full or low | A Devin session VM, kept awake through the Devin API | [Devin session boxes](docs/devin-boxes.md) |
| `instabox` | low | Dedicated SSH identity, no tailnet | [Low-trust boxes](docs/low-trust-boxes.md) |
| `simular` | low | Vendor CLI with verified binary streams | [Low-trust boxes](docs/low-trust-boxes.md) |
| `colab` | full or low | Google Colab runtime, CPU or a declared `gpu`; never auto-picked | [Colab boxes](docs/colab-boxes.md) |

Low-trust boxes accept only allowlisted repositories and environment names, receive scanned
depth-1 snapshots, and must be named explicitly.

## Concurrency model

A box runs up to `slots` jobs. Up to `repo_slots` durable tasks run concurrently per repository,
each in its own checkout; `sync`, `exec` and `run` take exclusive repository access. Build caches
such as `~/.rbox/target/<repo>` are shared per repository. Change `repo_slots` with
`rbox ensure <box>` on an idle box with no queued or running receivers.

## Non-goals

- Provisioning. rbox does not create VMs or join them to a tailnet.
- A fleet queue. `pick` chooses a box and reserves nothing; each box queues its own work.
- Multi-user isolation. Everyone who can reach a box shares its build user.
- Windows clients or boxes.

## Contributing and security

See [CONTRIBUTING.md](CONTRIBUTING.md) for the development rules and test command, and
[SECURITY.md](SECURITY.md) for reporting a vulnerability.

## License

[MIT](LICENSE)
