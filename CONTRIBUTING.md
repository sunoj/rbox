# Contributing

## Rules

- Python 3.11+ standard library only: no third-party packages and no build step.
- `bin/rbox` is the entry point and modules live in `rbox/`. Each file is at most 300 lines, each
  function at most 50, and every file opens with a 2–4 line header comment saying what it does.
- Anything that shells out (`tailscale`, `ssh`, `git`) goes through `rbox/runner.py`, so tests can
  substitute it.
- Never commit a real hostname, IP address, tailnet name or node key. Fixtures and examples use
  `box-a`, `box-b` and `example.ts.net`.
- User-visible changes get a `CHANGELOG.md` entry and, where behaviour is documented, a doc update.
  A new config key is added to `docs/configuration.md` and `examples/boxes.toml`.

## Tests

```sh
python3 tests/parallel.py            # every module in parallel, slowest first: about 1.5 min
python3 tests/parallel.py test_pick  # only the modules a change can break
python3 tests/check-task-layout.py
```

The serial `python3 -m unittest discover -s tests` runs the same tests in 10 minutes or more,
because many of them wait on real processes. A module that fails only under parallel load has a
timing assumption to fix: wait on a condition with a generous ceiling, never a tight fixed window.

The suite needs no box and no network: the resolver and reset detector run against
`tests/fixtures/tailscale-status.json`, and remote scripts run against local fixtures. Scripts
under `tests/e2e/` are acceptance tests that execute on a Linux box and are not part of the local
suite. A bug fix comes with the test that fails without it.

Type checking is optional and uses the strict settings in `pyproject.toml`: `mypy rbox`.
