# Security

## Reporting a vulnerability

Report vulnerabilities privately through GitHub's
[security advisory form](https://github.com/sunoj/rbox/security/advisories/new). Do not open a
public issue for a suspected vulnerability. Include the rbox revision, the box type (`via` and
`trust`) and the steps to reproduce.

## Trust model

- A full-trust box is trusted with the repositories and environment values sent to it, and
  everyone who can reach it shares its build user. `ensure` connects as root.
- Box identity is the Tailscale node key. The control plane authenticates the host; rbox does not
  accept an unknown SSH host key on a blind prompt.
- Low-trust boxes accept only allowlisted repositories and environment names and receive scanned
  depth-1 snapshots; see [Low-trust boxes](docs/low-trust-boxes.md).
- Credentials are read from one-line files outside the repository, refused when group- or
  world-readable, sent over SSH stdin rather than command arguments, and never printed.
