<!-- Declared box environments, the ensure stamp, bootstrap and tool installers. -->
<!-- Companion to README.md and docs/configuration.md; examples use fixture box names. -->
# Environment restore (`ensure`)

Each box declares an environment in the config:

```toml
[[box]]
name = "box-a"            # Tailscale hostname prefix, never an IP
distro = "debian"        # optional: debian (default) or arch
admin = "root"           # transport used only by ensure
user = "builder"         # non-root account for every other command
jobs = 4                  # parallelism inside a job
slots = 4                 # optional box-wide concurrency, default 1
repo_slots = 3            # optional durable tasks per repository, default 1; at most slots
priority = 0              # optional integer; lower wins in `pick`
packages = ["clang", "lld", "rsync", "git", "build-essential", "pkg-config", "libssl-dev"]
tools = { rust = "stable", foundry = "stable", node = "22", playwright = "1.56.1" }
```

`ensure` hashes the selected base script, tool scripts and environment components, checks
the build user's `~/.rbox/stamp` on the box, and checks the reclamation loop on a match without
taking the box lock or rewriting the stamp. The stamp includes box and repository slot capacity.
Otherwise it streams the bootstrap scripts over `tailscale ssh … bash -s` and re-verifies with real probes (declared tool
versions, package checks, `getconf ARG_MAX`, free disk) before writing the stamp.
Ensure starts a detached hourly disk-reclamation loop as the build user; no init system is required.
A lifetime lock prevents duplicate loops. Dead loops restart on ensure, and running loops adopt changed
scripts through `exec` at the next wake after the installed file's `GC_VERSION` changes.
Admission-time reclamation is unaffected.
Full bootstrap removes legacy systemd units; the shipped loop affects the stamp.
The admin connection must be root. Bootstrap creates the build user with `useradd -m -s /bin/bash`
if missing and installs missing apt packages as root with `DPkg::Lock::Timeout=120`.
Base bootstrap installs `ca-certificates curl git python3-venv` plus `packages`, then tools run
in separate subshells in fixed order: Rust, Foundry, Node, Playwright. The build user needs no sudo.
Base bootstrap fails unless `python3` on the admin PATH is 3.11 or newer, because box-side
helpers import `tomllib`. Ubuntu 22.04 ships 3.10: install `python3.11 python3.11-venv` (for
example from deadsnakes) and link `/usr/local/bin/python3` to it, leaving `/usr/bin/python3` for apt.
For `distro = "arch"`, use native package names, for example
`packages = ["base-devel", "openssl", "pkgconf", "lld", "rsync"]`. Arch installs
`ca-certificates curl git python` (including venv support) plus declared packages. It queries
pacman first and runs `pacman -Syu --needed --noconfirm` only when packages are missing,
waiting up to 120 seconds for `/var/lib/pacman/db.lck`. Declared packages and build commands
are probed before stamping. Arch rejects Playwright in configuration; Rust, Foundry and Node
use the same installers. Omitted or explicit `debian` preserves existing stamps and config hashes.
Arch's `base` has no Python, and rbox runs `python3` on the box before bootstrap starts, so an
Arch host needs `pacman -S python` (3.11+) before its first ensure, alongside Tailscale.
Toolchains, stamps, locks, jobs and default work directories all live under that user's home.
A distro `cargo` that predates the pin is not accepted as present.
Bootstrap waits for the per-box lock (`--lock-timeout`, default 3600 seconds; zero is an
immediate attempt) and exits 75 with `Box lock not acquired within N s` if it is not acquired.
Lock timeouts report the live holder's kind, ID, PID, client host and age; unavailable fields say unknown.
Bootstrap must exit zero and emit the literal `ensure complete` line before local state is marked
ensured. Failures report the exit code and last 20 output lines, including an apt lock contention
hint (`DPkg::Lock::Timeout`) when apt appears in the tail, or a pacman retry hint for `db.lck`.

After installing toolchains, bootstrap manages a delimited `rbox toolchain PATH` block at
the end of the build user's `~/.profile` and any existing `~/.bash_profile` or `~/.bash_login`
(which Bash reads in preference to `~/.profile`). Re-ensure replaces that block without
duplicating it and preserves the rest of each file. Updates replace files atomically,
preserve existing modes and symlinks, and create a missing `~/.profile` with mode `0644`.
Login shells prepend `$HOME/.cargo/bin`, `$HOME/.foundry/bin`, then `$HOME/.rbox/tools/node/bin`,
retaining the inherited user and distro PATH. Jobs use the same prefix followed by the fixed system PATH:
`/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin`.

The shared toolchain prefix and profile installer are included in the environment stamp.

### Tools

`tools` maps tool names to version strings. An empty or absent table gives a base-only box;
unknown names and missing dependencies are config errors. Each tool's version and shipped
`bootstrap/tools/<name>.sh` script affect the stamp only when that tool is declared.
A matching stamp skips installation even for moving channels; use `ensure --force` to refresh them.

- `rust`: a rustup channel or pinned toolchain, plus ziglang and cargo-zigbuild in the build
  user's home. A project's `rust-toolchain.toml` still wins. Rust and Cargo versions are probed.
- `foundry`: a channel such as `stable` or tag such as `v1.3.5`; installs foundryup in
  `~/.foundry`, runs `foundryup --install <version>`, and probes Forge, Cast and Anvil.
- `node`: a major such as `22` or exact version such as `22.11.0`. Major installs resolve the
  newest matching linux-x64 release from nodejs.org; tarballs are verified against
  `SHASUMS256.txt` and installed in `~/.rbox/tools/node`. An installed version satisfying the
  request skips download. Node and npm versions are probed.
- `playwright`: an exact version such as `1.56.1` or `latest`; requires `node` in the same box.
  Installs Chromium as the build user into `~/.cache/ms-playwright`, then launches it headless.
  A failed launch triggers root `install-deps chromium` with an apt lock timeout of 120 seconds;
  a successful launch skips that OS dependency installation. The final launch must succeed.

Jobs and login profiles include all three tool directories on PATH; missing directories are harmless.

`admin` defaults to `root`; `user` defaults to `builder` and cannot be `root`.

## Automatic ensure

Remote access resolves identity and detects resets first. `run`, `exec`, `sync` and missing-task
`resume` auto-ensure RESET only with an absent or owned writer record, rechecked under the lock.
Ownership matches stamp, host, user, config hash and rbox revision; timestamps grant no authority.
Owned stale stamps also auto-ensure. A RESET box already carrying this client's exact stamp, recorded by
another client, is adopted on next use from a live peer map: no bootstrap and no stamp or writer-record
write, then the usual stale-device pruning and `after_ensure`. Present corrupt, old-format or foreign RESET records require
explicit `rbox ensure <box>`; `list`, `status` and `pick` show `FOREIGN STAMP: run rbox ensure explicitly`.
Allowed RESET/STALE labels say `auto-ensure on next use`; stale unrecorded stamps require explicit ensure.
Resume checks the frozen stamp before fencing/uploading; see [delivery preconditions](../TASKS.md).
