# Low-trust boxes

A low-trust box is reached without Tailscale. It receives only inputs that are allowed to leave the
client: allowlisted repositories, a scanned HEAD snapshot, and allowlisted environment names. The first
provider is instabox, a hosted Firecracker VM reached through the vendor's SSH gateway.
Simular is a second provider reached through its configured local CLI.

## Colab

Colab supports full trust (the default) or these same low-trust input rules. It uses CPU
runtimes on demand and one multiplexed SSH connection. See [Colab boxes](colab-boxes.md)
for configuration, authentication, measured performance and runtime reclamation behavior.

## Configuration

```toml
[instabox]
api_key_file = "~/.config/rbox/instabox-api-key"   # one line, mode 0600, outside the repository

[[box]]
name = "box-c"
via = "instabox"            # default "tailscale"
machine = "m_example"       # instabox machine ID
trust = "low"               # required with via = "instabox"
user = "user"               # the gateway's login account
repos = ["web-app"]         # repository names allowed to reach this box; required, nonempty
env_allow = ["CI"]          # --env names allowed; default none
tools = { playwright = "1.56.1" }
```

Config validation rejects `hiboss`, `after_ensure` and `wake` on a low-trust box. Each of them
would ship a credential or a tailnet address to it. `trust = "low"` on a Tailscale box is valid
and applies the same input rules. A box's `devin = {...}` wake is allowed: its key goes only to
Devin's API ([Devin session boxes](devin-boxes.md)).

## Transport (instabox)

- Identity is `(machine ID, createdAt)` from `GET /v1/machines/{id}`. A different `createdAt`
  for the same configured ID is a reset: the ensure stamp is invalidated, as for a new node key.
- `running`, `starting`, `resuming`, `suspending`, `suspended` and `paused` count as online. The API refuses a
  certificate for a suspended machine with HTTP 409 ("start it first"); rbox then calls
  `POST /v1/machines/{id}/start` once and polls the machine until `running` (at most 180 s) before retrying.
  `stopped`, `failed` and `deleting` count as offline. A missing machine is a `dns` failure.
- rbox keeps one dedicated ed25519 key per box under the state directory, never a personal key.
  Each connection uses a certificate from `POST /v1/machines/{id}/connections`, cached until fifteen
  minutes before expiry, with a one-hour TTL. The gateway CA from `hostTrust` is written as
  `@cert-authority [host]:port` into a per-box known_hosts, and ssh runs with
  `StrictHostKeyChecking=yes`, `IdentitiesOnly=yes`, `IdentityAgent=none`, `ForwardAgent=no`
  and `-F /dev/null`. No local ssh configuration or agent key can reach the box.
- An HTTP 409 from either call is a provider lockout, not a box failure: a body that mentions a
  cooldown is `cooldown` (with its until-time), any other 409 is `busy`. The reported reason is
  the body's message field, with keys, certificates and control characters removed, at most 200
  characters. The body shape is not documented by the vendor; unknown shapes degrade to `busy`.
- The gateway logs in as one account. `admin` commands run through `sudo -n` on that account,
  so ensure needs no root SSH login.
- The API key stays on the client. It is read with the same 0600 check as other secrets and is
  never printed, put into argv, or sent to the box.

## Simular configuration and transport

```toml
[simular]
api_key_file = "~/.config/rbox/simular-api-key"  # one cb_ key, exact mode 0600
cli = "~/.local/share/rbox/simular-box/node_modules/@simular-ai/box/bin/simular-box.js"

[[box]]
name = "box-d"
via = "simular"
machine = "cb-000000000000"                    # replace with your box ID
trust = "low"
user = "builder"                             # never the desktop account user or root
repos = ["demo"]
```

Both paths expand `~`. Install the vendor CLI separately: rbox never installs it. Node must
be on PATH; a missing CLI produces an error naming the configured path. Simular rejects
`trust != "low"`, `hiboss`, `after_ensure`, and `wake`, and is excluded from `pick`/`auto`.

- Discovery uses urllib against the MCP endpoint, with redirects disabled: `initialize`,
  session header, `notifications/initialized`, then `tools/call` for `box_list`. JSON and
  SSE (last `data:` record) are accepted. Identity is `(box ID, "")`; no creation generation
  is available. `running`, `starting`, `hibernating`, `hibernated`, and `absent` are online
  because rsh wakes or creates the machine. `failed` is offline; an ID missing from the
  list is a `dns` failure. A fleet can still report Simular when Tailscale discovery fails.
- The key uses the shared exact-0600 secret-file validation. Only the local vendor child
  receives it as `BOX_TOKEN`; argv, remote payloads, and transport diagnostics contain no key.
  API errors omit response bodies and exception details. No redirect forwards the bearer key.
- A local Python bridge runs through the existing runner, including transfer pipelines with
  another working directory. It invokes `node <cli> rsh --box <id> -- <wrapper>`.
  Stdin carries command, binary data, EOF, and ACK frames. Each remote output stream is
  separately base64 framed with a random nonce, byte total, SHA-256 digest, and command exit
  code. The wrapper waits for ACK after both complete streams are received, keeping the
  channel open without sleeps. The bridge also checks the vendor exit code and stream EOF.
  Missing, malformed, extra, or mismatched output fails with exit 255 and `stream truncated`.
  Command output remains exact binary stdout/stderr; wake notices are not command errors.
- Every build command uses `sudo -n -u <configured-user> -H`; admin commands use
  `sudo -n -H`. A missing account reports `build user <user> is missing; run rbox ensure <box>`.
  Ensure creates it with `useradd -m -s /bin/bash -d /home/<user>` before the base script,
  without granting sudo rights. The desktop account `user` and root are rejected as build users.
- `ssh` without a command uses unframed `rsh -t` and the build user's login shell.
  `ssh` with a command remains framed even when its output is inherited by a terminal.
  Normal runner deadlines bound the bridge; a broken input channel stops the foreground
  wrapper command. Deliberately detached durable jobs retain their normal lifecycle.

## Simular measurements (2026-11-08)

- Live build observation (2026-11-08): no direct DNS is available. The vendor agent injects
  a local proxy at `http://127.0.0.1:3128` without credentials. Its `http_proxy`, `https_proxy`,
  `no_proxy`, `HTTP_PROXY`, `HTTPS_PROXY` and `NO_PROXY` survive sudo but are lost by `env -i`;
  rustup then fails resolving `sh.rustup.rs`. Bootstrap and builds preserve exactly these six
  variables from the remote environment when set, including empty values. Other inherited
  variables remain excluded; explicit build environment assignments take precedence.
  Bootstrap injection applies only to Simular; other providers retain their stamped bytes.
  Build runtime proxy pass-through applies to every provider.
- Ubuntu 24.04.5, 4 vCPU, 7 GiB RAM, 40 GB overlay filesystem. The vendor desktop account
  is `user`; its home contains browser sign-ins and agent history, so builds use `builder`.
  git, Python 3, rsync, curl, gcc, make, Node/npm and Chrome were present; Rust, clang and
  pkg-config were absent. No sshd, Tailscale or Docker was present.
- Measured `rsh -- true` round trips: 1.33, 1.36 and 1.99 seconds. A 50 MiB upload matched
  its SHA-256. Unframed downloads lost tails after command exit: 4 MiB produced only
  1.9–2.1 MiB in three attempts, while the vendor CLI still returned 0. The framing/ACK
  protocol addresses this observed failure, including stderr independently of stdout.
- Hibernation occurred about 21 minutes after last client contact despite a busy CPU loop.
  Jobs froze for 734 seconds and resumed on the next rsh. `task --wait` keeps contacting the
  box and therefore keeps it awake; no keepalive is added. MCP status alone does not wake it.
  Waking took 4–5 seconds and emitted `box: waking ...` / `box: ... is starting` on stderr.
- Hibernate/wake retained rootfs markers, boot ID and running processes. Rebase (image upgrade)
  loses the root filesystem while keeping the same box ID; the provider identity cannot detect
  that reset. `/home/user`, `/workspace`, and vendor user state persist, but `/home/builder`
  and installed packages are not guaranteed to survive. Run ensure again after Rebase.

## Input rules (`rbox/trust.py`)

Enforced at `sync`, `exec`, `submit`/`resume` and `run`, before anything is uploaded
(`run` ships no checkout, so rules 1, 3 and the command/env part of 6 apply):

1. The repository name must appear in `repos`.
2. `--untracked` is refused.
3. Each `--env` name must appear in `env_allow`.
4. Only HEAD goes out, never a history range: the bundle is always the depth-1 snapshot.
   `sync` skips its incremental `previous..HEAD` bundle on low-trust boxes.
5. No completion callback is frozen, so neither the client's tailnet URL nor a capability
   goes out.
6. A scan directory is built from the HEAD tree of the repository and every submodule,
   `index.patch`, `work.patch`, the HEAD commit message, and the command plus env values.
   `security-guard artifact <dir> --repo <checkout>` must pass. Exit 1 (findings) refuses with
   rule/file/line only. Any other exit refuses as "scan could not complete".

`pick` and `--box auto` never select a low-trust box. A caller names it explicitly.

Output from a low-trust box (logs, fetched files) is data from an untrusted host.
`fetch` keeps its existing confinement rules.
Terminal tasks without a result callback (low-trust boxes or submissions with no receiver configured) need no acknowledgement for retention or disk-pressure checkout cleanup; their records and logs are kept.
Eligible checkouts and frozen inputs expire after 24 hours in the hourly loop and safe manual
cleanup, including above the disk floor. Pressure can remove checkouts sooner. UNKNOWN, running
and log-locked tasks remain protected; callback tasks still require acknowledgement. Cache TTL
defaults to `1d`; longer age/TTL overrides need a stated reason. Runtimes and inbox logs/records
have no automatic TTL because services execute from task runtimes and records preserve outcomes.
The owner's full-trust measurement (2026-11-09) found 7.0 GiB of inputs, 0.5 GiB of runtimes and
27 MB of logs in 393 objects (8.0 GiB total), plus 4.2 GiB in 12 checkouts; see
[class ages and triggers](../RUNNING.md#reclaiming-disk).

## Known properties

- The scan view ignores the repository's `export-ignore` and `export-subst` attributes, so it
  holds every shipped file. A bundle is accepted only when its pack holds exactly one commit and
  no object outside that commit's tree; a shipped `shallow` file is not trusted for this.
- Lock-holder and archive metadata carry the client's short hostname and login name. They are not
  scanned.
- The API client follows no redirect, so the key cannot be forwarded to another host.
- `run` scans its command and env against the current repository. `resume` rescans against the
  checkout recorded at submit; if that checkout has moved, local secret values are not compared.
- Gitleaks does not scan binary bytes, so a secret inside a tracked binary file is not detected.
- The vendor can read everything on the VM. The input rules decide what goes there. They do not
  protect it once it is there.
- On the free plan, a machine pauses after 30 idle minutes, and the setting cannot be changed.
  A machine also stops after `maxRunMinutes` (480 on the free plan) of continuous running, and a stop
  ends every process. A task that outlives it is lost, and rbox reports it the same way as any lost box.
- `rbox ssh` is a manual shell and applies none of these rules.

## Measurements (2026-10-28)

- The gateway is `ssh.instabox.sh:2222`, the SSH user is the machine ID, and the certificate's
  principal is the machine ID. Extensions are `permit-pty` and `permit-port-forwarding`; agent
  forwarding is not offered.
- The login account is `user` (uid 1000, groups `sudo`, `docker`) with home `/data/home`;
  `sudo -n` works.
- Debian 13, Python 3.13, 4 vCPU, 7.9 GiB RAM. `/` is 16 GiB (11 GiB free) and `/data` is 20 GiB.
  git, node, cargo and chromium are present; rsync and tailscale are not.
- The ssh round trip is about 3 s, including the gateway handshake.
- A CPU-bound job (one busy loop plus a 10 s heartbeat file) ran 60 minutes with no SSH or API
  contact and was never paused: 360 of 360 heartbeats, no gap over 10 s, and no operation after
  `create`. A job that sleeps without using CPU was not measured.
- End to end through rbox: `ensure` installed Node 22 and Playwright 1.64.0 (Chromium 156) through
  `sudo -n` in 30 s. `exec` ran a Playwright click test (35 s with sync). `submit`/`resume` ran the
  rbox suite as a durable task, which reported `SUCCEEDED` exit 0 at the frozen HEAD
  (1095 tests in 312 s). A planted token in a worktree edit was refused by `exec` and by `submit`
  (`github-pat` in `work.patch`), and nothing reached the box.
- A bounded `task --wait` can end with `observation: unreachable` (timeout) while the box is fine.
  Its last poll gets half the remaining window, and each instabox poll costs about 3 s
  (an API call plus the gateway handshake).
- The environment holds no credentials. The vendor's `MACHINE.md` notes that an
  `INSTABOX_API_KEY` placed on the machine would control the account's other machines.
  rbox never places it there.
