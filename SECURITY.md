# Security policy

What this software defends, how, and where the defence ends is described in
[docs/SECURITY.md](docs/SECURITY.md). Read that first: several things that look like
vulnerabilities (the assistant can be steered by text it reads; anyone with a shell on the
server has everything) are stated limits of the design.

## Reporting a vulnerability

Please do not open a public issue for something that puts users' data at risk.

**Contact: a@jagajaga.me** (or GitHub's private vulnerability reporting on this repository, once it is public).

Include what you did, what happened, what you expected, the commit you tested, and whether
the installation used the defaults. Never include real messages, mail or keys; a description
or an invented example is enough.

## What to expect

This is a one-person project. There is no bounty and no guaranteed response time. Reports
that show a way around a default listed in docs/SECURITY.md ("Defaults that are on without
you doing anything") are treated as the most urgent.

## Supported versions

Pre-release: only the latest commit of the main branch.
