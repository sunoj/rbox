# rbox — agent rules

- Python 3.11+ standard library only; no third-party packages, no build step. `bin/rbox` is the
  entry point; modules live in `rbox/`; each file ≤ 300 lines, each function ≤ 50, and every file
  opens with a 2–4 line header comment.
- Never commit a real hostname, IP, tailnet suffix or node key. Fixtures use `box-a`, `box-b`,
  `example.ts.net`. The user's real config lives outside the repo.
- Tests: `python3 tests/parallel.py [MODULE ...]`, the same suite as `python3 -m unittest discover
  -s tests` run in parallel. Anything that shells out (`tailscale`, `ssh`, `rsync`) goes through
  one small runner module so tests can substitute it; the resolver and reset detector are tested
  against `tests/fixtures/tailscale-status.json`.
- Working language is English for everything in this repo.
