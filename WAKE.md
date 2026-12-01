<!-- Optional per-box HTTPS wake configuration and command behavior. -->
<!-- Companion to README and RUNNING; examples use synthetic endpoints. -->
# Optional box wake

Inside a `[[box]]` entry in `~/.config/rbox/boxes.toml`, add:

```toml
wake = { url = "https://example.com/hooks/box-a", token_file = "~/.config/rbox/wake/box-a.token", min_interval = 600 }
```

A box on a Devin session VM uses `devin = {...}` instead ([Devin session boxes](docs/devin-boxes.md)).
Omitting `wake` disables it. `url` must use HTTPS without userinfo. `token_file` is required,
expands `~`, and is read at config load using the same permission rules as Tailscale secrets.
Keep one nonempty token line outside the repository; use `chmod 600` (group/world-readable files
are rejected). `min_interval` defaults to 600 nonnegative integer seconds; 0 disables debounce.
Unknown wake keys are rejected.

`ensure`, `ssh`, `sync`, `run`, `exec`, `wait`, `log`, `fetch`, box-targeted `clean`, `submit`,
`resume`, `task` and `task-log` send a best-effort POST before work. `auto` wakes only the box
selected by ranking; task commands use the saved box or the `resume --box` destination.
`task` and `task-log` wake the box even when the task has already finished; the debounce bounds
this to one request per `min_interval`.
The request uses bearer authorization, `Content-Type: application/json`, and only
`{"source": "rbox", "box": "box-a", "action": "ensure"}` with the actual box and subcommand.

Only HTTP 2xx records a timestamp under `$XDG_STATE_HOME/rbox/wake/<box>` (default
`~/.local/state/rbox/wake/<box>`), using an atomic write, directory mode 0700 and file mode 0600.
Successful requests print `rbox: woke <box>` on stderr; recent successes silently skip the POST.
Requests time out after 10 seconds and refuse redirects. Failures are not recorded and print
`rbox: wake <box> failed: <short reason>; continuing` on stderr without changing the exit code.
Tokens and response bodies are never printed. Submit IDs and resume JSON remain unchanged on stdout.
There is no wait for the box to come online; existing reachability handling continues immediately.

`list`, `status`, `doctor`, `pick`, `prune-stale`, `tasks`, `task-discard`, `results` and internal
transport probes never wake boxes. Submission stays local apart from the optional HTTPS request.
