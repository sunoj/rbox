<!-- How a box name becomes a reachable, authenticated peer, and how resets are detected. -->
<!-- Companion to README.md; examples use fixture box names. -->
# Resolution and identity

- A box is declared by its Tailscale **hostname prefix** (`name = "box-a"`). `rbox` reads
  `tailscale status --json`, matching `HostName` plus an optional numeric suffix (online first, then newest
  `Created`); SSH uses that peer's `DNSName`. Online=false first gets one SSH `true` probe (10 s max):
  failure reports `offline (tailnet-offline)`, success proceeds; Online=true adds no probe.
- A stopped Tailscale backend still answers `tailscale status --json` with its cached peer map
  and stale `Online` flags. `rbox` requires `BackendState` to be `Running`; otherwise every
  command reports the state and the remedy (`tailscale up`) and exits non-zero. `status --json`
  still prints an unprobed snapshot before failing so the panel keeps its shape.
- Agent sandboxes (macOS seatbelt, as used by coding-agent sandboxes): the standalone Tailscale app's CLI
  cannot run there (`The Tailscale CLI failed to start: Failed to load preferences.`, no JSON,
  exit 0). Every live, `Running`
  `tailscale status` saves the validated peers, including their advertised SSH host keys, to
  `$XDG_STATE_HOME/rbox/peers.json` (atomic, mode 0600). When the CLI exits 0 with that sandbox
  failure text, discovery reads that file if it is at most six hours old and says
  `peer map from cache, age Ns` on stderr. `list` shows the age beside `PROBE_AGE`, and
  `status --json` adds `peer_cache_age_s` (absent on live runs). A nonzero CLI exit (daemon
  unreachable), any other non-JSON body (including an empty one), a non-`Running` backend, and
  stale, future-dated or invalid caches are refused.
  Cached-peer mode supports only the durable task workflow: `status`, `list` and `pick`
  (read-only), `ensure` (verified no-op or refusal), `submit`, `resume`, `task`, `task-log` and
  `task-fetch`. Every other command that needs a peer, including the legacy job commands `run`,
  `exec`, `sync`, `wait`, `log`, `fetch`, `cancel`, `clean` and `ssh`, is refused at its first
  discovery, before any remote command or job recovery, with exit **75** and
  `rbox: <cmd> needs a live Tailscale peer map; inside a sandbox use rbox submit/resume`.
  A cached peer is only an address. rbox reaches it with OpenSSH at its tailnet IP,
  `StrictHostKeyChecking=yes` against the cached host keys, because `tailscale ssh` needs the
  same blocked CLI. A cached run never records identity or contact, never detects or heals a
  reset, never prunes or renames devices and never bootstraps or writes an ensure stamp. It
  refuses unless the recorded identity matches, the box has an ensure stamp and no reset is
  pending. `ensure` succeeds only as a verified no-op: it confirms the current stamp and skips
  the bootstrap, the stamp write, device pruning and the `after_ensure` hook. A cached peer's
  `tailnet policy does not permit` SSH failure is returned as is, with no reset detection or
  heal. The sandbox also
  needs network access and write access to `$XDG_STATE_HOME/rbox`.
- An offline plain-name peer plus an online `<name>-N` replacement also means **RESET**,
  even without saved identity. A policy-denied SSH probe on a suffixed replacement has the
  same classification. `status`, `pick` and `doctor` show `auto-ensure on next use`. A replacement
  already ensured under its current identity remains healthy if stale-name cleanup is unavailable.
- The peer's `ID` + `PublicKey` (node key) is the box's identity. It is stored in the state file
  after every successful contact. A different identity for the same name means **the VM was
  reset**: `rbox` says so, invalidates the ensure stamp, forgets any per-box OpenSSH host key, and
  carries on.
- Transport is `tailscale ssh user@<DNSName>`: the control plane vouches for the host, so there is
  no `known_hosts` prompt and nothing to accept. OpenSSH is a fallback only, used when
  `tailscale ssh` is unavailable, with a per-box `UserKnownHostsFile` under the state directory and
  `StrictHostKeyChecking=accept-new`; that file is deleted whenever a reset is detected, which is
  what makes "accept the new signature automatically" safe — the acceptance is tied to a node key
  the control plane already authenticated, not to a blind prompt.
- `host_key = "follow"` (per box, `via = "tailscale"` only; default `"pinned"`) is for a provider
  that regenerates a box's SSH host keys on upgrade, which leaves the tailnet's advertised keys
  stale and `tailscale ssh` refusing the box. Whenever rbox builds the box's transport (also on
  first contact, and after a detected reset for quiet prepares and a heal's admin prepares), it
  runs `ssh-keyscan` against the box's tailnet IP; a successful scan is reused for the rest of the
  process, a failed one is retried at the next transport. If every live key is advertised,
  the `tailscale ssh` transport is kept. Otherwise rbox prints one notice with both fingerprints
  (`<box>: SSH host key changed (host_key = follow); tailnet advertises …; following the live key
  …`, never quieted) and reaches the box with OpenSSH at its tailnet IP,
  `StrictHostKeyChecking=yes` against exactly the scanned keys. An empty or failed scan, or an
  address outside the tailnet ranges, keeps the strict `tailscale ssh` path; cached peers keep
  their advertised keys. The anchor is the control plane's entry for the resolved node plus
  Tailscale routing of its tailnet IP to that node. The advertised keys are reported by the node
  itself, so they vouched for that path, not for the node. The followed OpenSSH runs with
  `BatchMode=yes`, so an interactive `rbox ssh` cannot complete a Tailscale SSH check-mode login.

## Stable names

A reset VM rejoins with the same hostname, but its old Tailscale device record can keep
the clean MagicDNS name occupied. The new device then receives `box-a-1`, `box-a-2`, etc.
Resolution already uses `HostName`; optional API cleanup makes the clean name available again.

Add this top-level table to `~/.config/rbox/boxes.toml`:

```toml
[tailscale]
tailnet = "-" # The tailnet the credential belongs to
oauth_client_id = "k000example"
oauth_secret_file = "~/.config/rbox/ts-oauth-secret"
```

Create a Tailscale OAuth client with **`devices:core` write** scope and access to the
devices being managed. Store its client secret as one line in the indicated file,
**outside the repository**, with mode **0600** (`chmod 600 ~/.config/rbox/ts-oauth-secret`).
Loading refuses group- or world-readable secret files. Secrets and raw API response bodies
are never printed. API calls use the standard library with a 15-second timeout each.

Run `rbox prune-stale --dry-run` to preview every configured box, or
`rbox prune-stale box-a` to clean a particular box. The live device is identified by matching
the resolver-selected peer's `ID` to the API device's `nodeId`. All other devices whose
`hostname` exactly equals the configured box name are deleted; the live device is then
renamed if its DNS name's first label differs from the configured name. The command prints
each deletion and rename, including `would` during a dry run, which performs no mutations.
Unresolved boxes are skipped. Cleanup also skips a box when its live node is missing or
ambiguous in the API inventory, so it cannot delete devices without identifying the survivor.
An API failure returns exit 1; failures for one box do not prevent processing later boxes.

With credentials configured, successful `ensure` runs this cleanup even after a no-op;
cleanup failures only warn and preserve ensure's success. `list` remains read-only and
shows `STALE n` instead of `-` when stale API records exist, alongside `RESET` if applicable.
Without the table, `prune-stale` reports `no tailscale credentials configured` and exits 1
without contacting Tailscale; other commands continue without API access.
