# Devin session boxes

Tailscale SSH is silently off when tailscaled keeps its state in memory, so the join script uses
`--statedir`.

A Devin session runs on its own VM. That VM can join the tailnet as an ordinary Tailscale box
(`via = "tailscale"`), usually with `trust = "low"`. A session sleeps after a few idle minutes, and
its VM freezes. rbox wakes it through the Devin v3 API before work.

## Configuration

```toml
[devin]
api_key_file = "~/.config/rbox/devin-api-key"   # one cog_ service-user key, exact mode 0600
org = "org-00000000000000000000000000000000"

[[box]]
name = "box-f"
trust = "low"
repos = ["web-app"]
devin = { session = "devin-00000000000000000000000000000000", awake_hours = 2 }
```

- `devin` is valid only with `via = "tailscale"`. A box takes `devin` or `wake`, not both.
- Low-trust boxes accept `devin` because the key goes only to Devin's API, never to the box.
- `awake_hours` (1–12, default 2) is the stay-awake window requested in each message.
- The service user needs `ViewOrgSessions` and `ManageOrgSessions`. Sessions it created itself
  need neither for reading. rbox never creates sessions.
- The key is read only when a wake runs. A client without the key still loads the config and
  reports `wake <box> failed: ...; continuing`.
- The session ID is not part of the environment stamp or config hash. A new session is a new
  VM, which reset detection already handles.

## The session VM

The session joins once, with the box's name as its Tailscale hostname:

```bash
sudo tailscale up --ssh --hostname=box-f --advertise-tags=tag:example \
  --authkey="${TS_AUTHKEY}?ephemeral=true&preauthorized=true"
```

The resolver picks the newest online peer named `box-f` or `box-f-N`. Only the configured session
should join under that hostname; another session that joins under it can take over the name.

Ubuntu 22.04 ships Python 3.10, so base bootstrap refuses the VM until `python3` is 3.11 or newer
(see [Environment restore](ensure.md)).

## Wake flow (`rbox/devin/wake.py`)

The commands that wake a `wake = {...}` box call this flow instead, except:
- `submit` stays local;
- `rbox task <id>` and `rbox resume <id>` on a completed task answer from the local record.

`list`, `status`, `pick` and fleet probes never contact Devin.

| Session status (`status_detail`) | Action |
|---|---|
| `running` (`working`, or any detail not listed below) | none |
| `running` (`waiting_for_user`, `waiting_for_approval`, `finished`, none) | send the stay-awake message, at most once per 120 s |
| `suspended` (`inactivity`, `user_request`, none) | send the message, then poll every 3 s until `running`, at most 90 s |
| `new`, `claimed`, `resuming` | poll until `running`, at most 90 s |
| `suspended` for any other reason (quota, credits, limits) | report it; no message |
| `exit`, `error` | report that the session ended; no message |
| any other status | poll while it reads `new`, `claimed`, `resuming` or `suspended`, else `not running yet; continuing` |

Status and detail values are printed only as `[a-z_]{1,64}` identifiers; anything else from the
response body becomes `other`.

The message is fixed text. It asks the agent to stay awake for `awake_hours` using its wait
tool, and to touch nothing on the machine. It carries no repository, address or credential.

- Failures print `rbox: wake <box> failed: <reason>; continuing` and never change an exit code.
  Reasons are the HTTP status and a fixed label only; response bodies are never printed.
- The client follows no redirect, so the bearer key cannot be forwarded to another host.
- For 180 s after this client woke a suspended session, any command's offline probe for that box,
  task observation included, retries every 5 s for up to 60 s. Otherwise, and for every other
  box, the probe keeps its single 10-second attempt.

A task that outlives the awake window freezes with its VM. It resumes on the next command
that wakes the session, `rbox task --wait` included.

## Measurements (2026-11-19)

- VM: 8 vCPU, 31 GiB RAM, 124 GiB disk, Ubuntu 22.04 with systemd.
- `rbox ensure` with Rust took 70 s on a fresh VM.
- Uploads went through a DERP relay at about 270 KB/s.
- Idle to sleep: `running`/`waiting_for_user` at 11:56:28 turned into `suspended`/`inactivity`
  at 12:01:42, about five minutes later.
- Build load on the VM did not keep a session awake; a durable task froze mid-run.
- Freeze: a 5-second heartbeat process showed one 122 s gap, exactly the suspended period, and
  then continued. Boot time, Tailscale node ID and node key were unchanged after the wake.
- Wake: the message returned with status `claimed`, and the API reported `running` 2 s later.
  The VM resumed within 1 s. tailscaled re-registered after 8 s (`RegisterReq: got response`),
  and another client connected over Tailscale SSH 20 s after the message.
- The client's `tailscale status` showed the peer offline for about five minutes after the VM
  was reachable. rbox therefore probes the box instead of trusting the Online flag.
- An ephemeral node survived a two-minute freeze. Longer freezes have not been measured.
