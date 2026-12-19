<!-- Reference for every table and key in boxes.toml, with types, defaults and constraints. -->
<!-- Companion to README.md; examples use fixture box names and synthetic endpoints. -->
# Configuration reference

rbox reads one TOML file. Nothing in it is a secret: credentials live in separate one-line files
that the config names by path.

## Files and environment

| Path or variable | Purpose |
|---|---|
| `~/.config/rbox/boxes.toml` | The configuration. Start from [`examples/boxes.toml`](../examples/boxes.toml). |
| `RBOX_CONFIG` | Absolute path of the configuration file; overrides the default location. |
| `XDG_CONFIG_HOME` | Base of the default configuration path (`$XDG_CONFIG_HOME/rbox/boxes.toml`). |
| `XDG_STATE_HOME` | Base of local state (`$XDG_STATE_HOME/rbox`, default `~/.local/state/rbox`). |

Local state holds `<box>.json` (last identity, last IP, last ensure stamp and time), a
`known_hosts` file per box for the OpenSSH fallback, the cached peer map, durable task records and
private `job-<id>.json` / `sync-<hash>.json` recovery records. Deleting a box's identity file only
costs a re-detect; deleting task records loses the ability to resume or inspect those tasks.

Run `rbox doctor` after editing: it checks Python, the transport CLI, that the config parses, and
that the state directory is writable. A config error names the offending key.

Secret files (`oauth_secret_file`, `api_key_file`, `token_file`, HiBoss keys) hold one nonempty
line, live outside any repository, and must not be group- or world-readable (`chmod 600`). Paths
expand `~`. Secrets and raw API response bodies are never printed.

## `[[box]]`

At least one box is required, and names must be unique. Unknown box keys are ignored.

| Key | Type | Default | Meaning |
|---|---|---|---|
| `name` | string | required | Tailscale hostname prefix, or a local label for other transports. Letters, digits, `_`, `.`, `-`. Never an IP address. |
| `via` | string | `"tailscale"` | Transport: `tailscale`, `instabox`, `simular` or `colab`. |
| `machine` | string | `""` | Provider machine name or ID. Required for `instabox`, `simular` and `colab`. |
| `trust` | string | `"full"` | `full` or `low`. `instabox` and `simular` require `low`. See [Low-trust boxes](low-trust-boxes.md). |
| `distro` | string | `"debian"` | `debian` (Debian/Ubuntu) or `arch`. Selects the base bootstrap script. |
| `host_key` | string | `"pinned"` | `pinned` or `follow` (Tailscale boxes only). `follow` reaches a box whose provider regenerates SSH host keys; see [Resolution](resolution.md). |
| `admin` | string | `"root"` | Account used only by `ensure`. Must be root on the box. |
| `user` | string | `"builder"` | Non-root build account for every other command. Created by `ensure` if missing. |
| `jobs` | integer ≥ 1 | `4` | Parallelism passed to a job. |
| `slots` | integer ≥ 1 | `1` | Jobs the box runs at once. |
| `repo_slots` | integer, 1…`slots` | `1` | Durable tasks per repository at once, each in its own checkout. |
| `priority` | integer | `0` | Lower wins in `pick` after lock and ensure state. |
| `packages` | list of strings | `[]` | Distro packages `ensure` installs, in native package names. |
| `tools` | table | `{}` | Tool name → version. See [Tools](#tools). |
| `min_free_gib` | integer ≥ 0 | fleet value | Overrides `scheduling.min_free_gib` for this box. |
| `repos` | list of strings | `[]` | Repository names allowed on a low-trust box. Required and nonempty when `trust = "low"`. |
| `exclude_repos` | list of strings | `[]` | Repository names the box refuses at every trust level. May not overlap `repos`. |
| `env_allow` | list of strings | `[]` | `--env` names a low-trust box accepts. |
| `gpu` | string | `""` | Colab accelerator: `T4`, `L4`, `G4`, `A100` or `H100`. Other transports reject it. |
| `wake` | table | none | Optional HTTPS wake. See [Wake](#wake). |
| `devin` | table | none | Devin session wake for a Tailscale box. A box takes `devin` or `wake`, not both. |
| `after_ensure` | list of strings | none | Local command (argv) run after every successful `ensure`. |

Size parallelism so that `slots × jobs` is about the number of cores.

`exclude_repos` is checked before work is frozen or sent, including when an existing task is
resumed. Automatic selection skips excluded boxes; for `pick`, the repository is `--repo` or the
current checkout. `list` and `status` display the configured exclusions.

`after_ensure` runs on the client, not on the box, with a 600-second timeout. Each `{node}` in an
argument is replaced by the box's current Tailscale node name (`box-a-1` after a re-registration).
A failing hook warns and never fails `ensure`.

Low-trust boxes reject `after_ensure` and `wake`, and never receive a HiBoss node.

### Tools

`tools` maps a tool name to a version string. An absent or empty table gives a base-only box.
Unknown names and missing dependencies are config errors.

| Tool | Version | Notes |
|---|---|---|
| `rust` | rustup channel or pinned toolchain (`stable`, `1.83.0`) | Also installs ziglang and cargo-zigbuild. |
| `foundry` | channel or tag (`stable`, `v1.3.5`) | Installs Forge, Cast and Anvil. |
| `node` | major or exact version (`22`, `22.11.0`) | Verified against `SHASUMS256.txt`. |
| `playwright` | exact version, prerelease allowed, or `latest` | Requires `node`. Not supported with `distro = "arch"`. |

Installer behaviour is described in [Environment restore](ensure.md#tools).

### Wake

```toml
[[box]]
name = "box-a"
wake = { url = "https://example.com/hooks/box-a", token_file = "~/.config/rbox/wake/box-a.token", min_interval = 600 }
```

| Key | Type | Default | Meaning |
|---|---|---|---|
| `url` | string | required | HTTPS URL without userinfo. |
| `token_file` | string | required | Secret file with the bearer token. |
| `min_interval` | integer ≥ 0 | `600` | Seconds between wake requests; `0` sends on every eligible command. |

Unknown wake keys are rejected. Colab boxes reject `wake`. See [Optional box wake](../WAKE.md).

### Devin session

```toml
[[box]]
name = "box-d"
devin = { session = "0123456789abcdef0123456789abcdef", awake_hours = 2 }
```

| Key | Type | Default | Meaning |
|---|---|---|---|
| `session` | string | required | Devin session ID: 32 hex digits, optional `devin-` prefix. |
| `awake_hours` | integer, 1…12 | `2` | How long a stay-awake request keeps the session running. |

Requires `via = "tailscale"` and a top-level `[devin]` table. See
[Devin session boxes](devin-boxes.md).

## `[scheduling]`

Fleet-wide; every key is optional.

| Key | Type | Default | Meaning |
|---|---|---|---|
| `wait_budget` | integer ≥ 0 | `1200` | A busy box keeps its repository affinity in `pick` only while its expected wait is within this many seconds. |
| `min_free_gib` | integer ≥ 0 | `10` | Free-disk floor for admission and reclamation; free inodes cap free blocks at the filesystem's average file size. |
| `cache_ttl` | string | `"1d"` | Build target lifetime after completion: `<N>d` or `<N>h`, zero allowed. |
| `target_cap_gib` | integer > 0 | `60` | Size cap applied to each repository's shared target on every box. |
| `[scheduling.target_caps]` | table | `{}` | Repository name → cap in GiB, overriding `target_cap_gib`. |
| `[scheduling.preferred]` | table | `{}` | Repository name → box name tried first by automatic selection. |

Repository names are the final path component of the checkout. See
[Running and cleanup](../RUNNING.md) for how these values drive selection and reclamation.

## `[tailscale]`

Optional. Enables stale-device cleanup (`prune-stale`, and after every successful `ensure`).

| Key | Type | Meaning |
|---|---|---|
| `tailnet` | string | Tailnet the credential belongs to; `"-"` means the credential's own tailnet. |
| `oauth_client_id` | string | OAuth client with `devices:core` write scope. |
| `oauth_secret_file` | string | Secret file with the client secret. |

All three keys are required when the table is present. See
[Stable names](resolution.md#stable-names).

## Provider tables

Each table is required only when a box uses that provider.

| Table | Keys | Details |
|---|---|---|
| `[instabox]` | `api_key_file` | [Low-trust boxes](low-trust-boxes.md) |
| `[simular]` | `api_key_file` (one `cb_` key, mode exactly 0600), `cli` (path to the vendor CLI; needs `node` on PATH) | [Low-trust boxes](low-trust-boxes.md) |
| `[colab]` | `cli` (path to the Colab CLI executable) | [Colab boxes](colab-boxes.md) |
| `[devin]` | `api_key_file` (one `cog_` key, mode exactly 0600), `org` (`org-` plus 32 hex digits) | [Devin session boxes](devin-boxes.md) |

## `[hiboss]`

Optional integration with a HiBoss status server; rbox works without it.

| Key | Type | Meaning |
|---|---|---|
| `server` | string | HTTP(S) URL without credentials. |
| `binary` | string | Local path of a Linux x86_64 HiBoss binary to ship to boxes. |

Per-box keys live in `~/.config/rbox/hiboss/<box>.key`. See
[Per-box HiBoss node](hiboss-node.md).
