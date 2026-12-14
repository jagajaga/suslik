# Compose notes: the release path's jobs

For fd-gate to merge into `stack/compose.yml`, `config/jobs.toml` and the stack tests. All are run-on-demand jobs of
the front-desk image (profile `jobs`; started through `docker-proxy` by `scripts/circles-jobs.sh`), with no
healthcheck, `read_only: true`, `/tmp` as a `noexec` tmpfs, `cap_drop: [ALL]`, `no-new-privileges`, user
`${PUID}:${PGID}`, and no `ports`. `C` is `DATA_DIR/circles`. Every job writes only its own directories.

## The image

- `frontdesk/` (all of it, including `unicode/`, `lang/` and `vectors/`), Python 3.11 or newer.
- Python packages: `cryptography` (pinned as in `requirements-dev.txt`), `anyascii` (the registry's name folding),
  `neo4j` (desk-export and draft-check only use it; the day signer never imports it).
- `openclaw/skills/people-registry/people_names.py` copied in, with `PEOPLE_REGISTRY_CODE` pointing at it.
- `graph-tools/lexicon.py` copied in beside `frontdesk/` (draft-check's `CorpusStats`).

## day-signer (`python daysign.py --serve --heartbeat /tmp/heartbeat`)

A long-running service of the `circles` profile (`experimental-circles` on an experimental instance), not a job: the
circles design §7.5 "Two signers". Nothing starts it through `docker-proxy`.

| | |
|---|---|
| networks | **none** (`network_mode: none`) |
| env | `CIRCLES_DIR=/circles` |
| read-only | `C/anchor`, `C/log`, `C/labels`, `C/calendar`, `C/check-in/flags` (desk-core's flag requests) and `C/check-in/auto` (`<ask>.json`: the automatic answers it co-signs), never the rest of `C/check-in`; `C/pub` |
| read-write | `C/days` (with `days/auto/<ask>.json`), `C/days-head`, `C/digest/horizon`, `C/keys/day-signer`, `C/pub/day-signer`, `C/marks/day-signer`, `C/day-signer` (its private state: the auto ledger, the event versions it showed, its export sequence; backed up) |
| health | the loop touches `/tmp/heartbeat` (tmpfs, noexec); `daysign.py --check /tmp/heartbeat` passes while it is under 120 s old |
| limits | 512 MB, 1 CPU, 64 processes |
| who sees days/ | desk-core read-only; desk-gate never. desk-gate reads both signed export heads, `days-head/` and `release-head/`, read-only: sequence numbers, log heads and validity times, nothing about people |
| cost | about 5 s of one core per full recompute for a year of days and a dozen people; no money; days/ is about 1 KB per person per day |

## desk-export (`python export.py run`)

| | |
|---|---|
| networks | `graph` (Bolt) |
| env | `<<: *graph-env`, `CIRCLES_DIR=/circles`; phase 5: `KEYRING_SOCK=/keyring/kr.sock` |
| read-only | `C/anchor`, `C/log`, `C/registry`, `C/defs`, `C/labels`; phase 5: `C/keyring-sock/desk-export`; code the image does not carry: `openclaw/skills/people-registry/people_names.py` at `/people-registry/` (desk_people folds names with it; anyascii is in the image) |
| read-write | `C/release`, `C/release-head`, `C/digest/export`, `C/keys/desk-export`, `C/pub/desk-export`, `C/marks/desk-export`, `C/desk-export` (its private state) |
| limits | 256 MB, 1 CPU |
| when | every 15 minutes, and within a minute of a signed change (`desk-dirty`) |
| cost | seconds per run (one Bolt query for the marked facts, one for person nodes); no money |

## draft-check (`python draftcheck.py`)

| | |
|---|---|
| networks | `graph` (Bolt); no egress, no model |
| env | `<<: *graph-env`, `CIRCLES_DIR=/circles`, `VAULT_DIR=/vault` |
| read-only | `C/anchor`, `C/log`, `C/labels`, `C/registry`, `C/calendar`, `C/check-in`, the vault at `/vault`; code the image does not carry: `openclaw/skills/people-registry/people_names.py` at `/people-registry/`, `graph-tools/lexicon.py` at `/graph-tools/` (its CorpusStats tells a common word from a rare one) |
| read-write | `C/check-out`, `C/keys/draft-check`, `C/pub/draft-check`, `C/marks/draft-check` |
| limits | 512 MB (the vault's corpus statistics and notes), 1 CPU |
| when | `desk-dirty`, whenever `check-in/` holds a text with no verdict yet |
| cost | 10-30 s per run on a large vault (it reads every note once); no money |

## Scheduler jobs (`config/jobs.toml`)

- `desk-dirty`: every minute, `scripts/circles-jobs.sh dirty` (stdlib `frontdesk/dirty.py` on the host; it reads
  desk-core's published heads file `C/desk/heads.json` as an untrusted trigger, never the logs).
- `calendar-horizon`: hourly, `scripts/circles-jobs.sh horizon` (`scripts/calendar-export.py --horizon 366 --out
  C/calendar`; the day signer, a service, sees the new fetch itself). The fetch writes only `C/calendar/`.
- The registry snapshot runs as the last step of `link-people.sh` (`scripts/registry-snapshot.py`, writing
  `C/registry/names.json`).
- On the experimental instance (no scheduler, no Google token): `scripts/experimental.py horizon` hourly by cron; the
  day signer runs there as a service of `experimental-circles`.

## Directories to create (`scripts/stack-init.py`)

`days/`, `days-head/`, `digest/horizon/`, `digest/export/`, `release/`, `release-head/`, `check-out/`,
`check-in/auto/` and `check-in/flags/` (700: the day signer's two binds, made before Docker would make them as root),
`registry/`, `calendar/`, `day-signer/`, `desk-export/`, and `keys/`, `pub/`, `marks/` for `day-signer`,
`desk-export`, `draft-check`. Not backed up: `days/`, `days-head/`, `release/`, `release-head/`, `digest/`,
`check-out/`, `calendar/`, `registry/`, `marks/`, `keys/` (except as the stack already decides for keys). Backed up,
both 700: `day-signer/`, whose auto ledger must survive a restore, and `desk-export/`, whose `export_seq.json` and
`digest_seq.json` must never go back (a reset export sequence would have the senders refuse every new row as
`older_than_head` until it climbed back).

## The edges' rate limit (public-edge, desk-edge)

- Image: `stack/public-edge` (Caddy 2.11.9 and `github.com/mholt/caddy-ratelimit`, both pinned in its go.mod and
  go.sum; builder and runtime by digest), used by public-edge and by an experimental instance's desk-edge.
- Caddy upgrades: caddy is bumped via stack/public-edge; set compose's caddy lines to the same pin in that PR
  (test_only_the_two_proxies_publish_ports). Dependabot's docker-compose entry ignores caddy, so it never opens a
  compose-only Caddy pull request that could not pass.
- The limit: one `rate_limit` zone on `/v1/*` in the shared `asker_page` snippet, keyed on `{client_ip}`; 429 answers
  `{"error":"rate"}`, which the page words as `asker.rate`. `tests/test_public_edge_live.py` proves it on the built
  image (CI's image job).
- `trusted_proxies static <STACK_NET>.113/32` with `trusted_proxies_strict`: on desk-edge always, on public-edge only
  with `SUSLIK_TLS=external`, never when public-edge faces the internet itself. `<STACK_NET>.113` is the `public`
  network's gateway, the address a request from the host's loopback arrives from through Docker's port forward:
  measured on Docker 29.10 with the userland proxy on (the default). With `userland-proxy: false`: not measured.
- Any process on the host that can reach desk-edge's loopback port (`EXPERIMENTAL_ASKER_PORT`) can set
  X-Forwarded-For and so pick the address it is counted as. That is accepted: the host is trusted (§3).

## desk-llm's bearers (`keys/desk-core-desk-llm/bearer`, `keys/desk-llm-desk-llm-proxy/bearer`)

Each is 0640 in a 0750 directory, both the installation's user and group, rather than 0600: two processes read each
file, desk-core or desk-llm-proxy as `PUID` and desk-llm as nobody (65534, §13), so desk-llm gets the installation's
group (`group_add: ["${PGID}"]`). Its only mounts are those two files (`/keys/core.bearer`, `/keys/proxy.bearer`), so
the group reaches nothing else; no other service mounts them but desk-core and the proxy (read-only), and no other user
on the host can read them.
