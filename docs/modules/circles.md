# Module `circles`: the front desk

People you invite ask your Suslik through a web page, signed in with a passkey on their own phone or laptop. Your
Suslik drafts an answer from what you allowed for that person's circles, and an answer leaves only after the rules
you signed in the app allow it. A circle is some of your data and some people, and circles are independent: someone in
two circles gets what each allows, and someone in none gets nothing until you place them. The first time you open
Circles, Suslik proposes one circle per job, hobby and family group it finds in your parts of data, each with only that
part on and the people your facts in it name; you accept, rename or delete each. The wire format, the chains and what each side checks:
[frontdesk/PROTOCOL.md](../../frontdesk/PROTOCOL.md).

Needs module `suslik`, and refuses to start without these:

- `STACK_LAYOUT=hardened` (the legacy layout is not supported);
- `GATEWAY_GOOGLE_ACTIONS` not `on`;
- a Docker daemon that keeps `internal` networks from resolving names through the host (26.0.0, 25.0.5 or 23.0.11
  and later, CVE-2024-29018). Otherwise a front-desk container could send data out in DNS names.

```bash
./install module add circles
```

Questions are read on your Claude subscription, the one the rest of Suslik already uses, when Suslik runs on it
(`AI_PROVIDER=claude-subscription`): there is no key to make or paste. desk-llm-proxy alone reads its token, from the
assistant's own state, read-only, and every question it reads counts toward the same week as everything else and stops
with it (the same hard stop, and no question is sent while the subscription says 429). An API key of its own is the
subscription's fallback: set one, and each request the subscription refuses (its cap holds, a 429, the hard stop, a
rejected status, no token) goes to the key instead, once; its log names which of the two answered, never the key. Any
other error (an expired sign-in, a fault, a timeout) does not switch, so a broken subscription shows in the log rather
than quietly costing the key. An installation not on the subscription reads on the key alone:

```bash
./install secret DESK_LLM_API_KEY      # optional on a Claude subscription (its fallback); desk-llm-proxy holds it
                                       # (and the automatic parts, with CONTOUR_PARTS_KEY_FALLBACK=1 only)
```

How much each fact matters (graph-tools/fact_importance.py) decides which facts a circle can have at all: facts scored
1 (nobody would ever ask about it) or 2 (passing chatter, or a fact about the world he has nothing to do with) are in
no circle, whatever is ticked, unless he ticks that one fact by itself; facts not scored yet are in. The daily parts
pass scores the new facts; `contour_label.py importance` (on an experimental instance `scripts/experimental.py
importance`) scores the rest, under a budget over all runs (`FACT_IMPORTANCE_TOTAL_USD`, $5). With
`FACT_IMPORTANCE_KEY=1` its calls go to DESK_LLM_API_KEY alone, never to the subscription your drafts use first.

The facts the parts leave in no part are sorted by hand once (graph-tools/fact_sorting.py: `contour_label.py sort`, on
an experimental instance `scripts/experimental.py sort`): each goes into the part it is about where that is also its
nearest part, else into one more part, Everything else, which no circle ticks until you do; with a score and the
private categories it touches. A fact not sorted is in no part. Afterwards the daily parts pass sorts the new ones.
Its calls go to DESK_LLM_API_KEY alone, under a budget of its own over all runs (`FACT_SORT_TOTAL_USD`, $3.50).

Set `ASKER_PUBLIC_NAME` to a host name of its own (not `SUSLIK_PUBLIC_NAME`) and point it at this machine: the
public edge then serves the asker page there, with its own headers on `/v1/*`. Without the name there is no asker
site.

What it adds: desk-gate (passkeys, asks, the last check before an answer leaves), desk-core (policy and cards),
desk-llm (reads a question; no data, no key), desk-llm-proxy (adds the model key: your subscription, then its own key where the subscription refuses), desk-egress (the only way out: Web Push
hosts and the model's API host), on four internal networks of their own, and the day signer. The day signer is a
long-running service with no network at all: it signs the day table, trips and flags from your calendar into `days/`,
and co-signs each automatic answer it rendered itself (it reads `check-in/` and writes `days/`, which desk-core reads;
desk-gate never does). desk-gate reads both signed export heads, `days-head/` and `release-head/`, read-only: sequence
numbers, log heads and validity times, nothing about people. The run-on-demand job desk-export runs in
the `jobs` profile. Their directories live under `DATA_DIR/circles/`, one writer each; backups leave out what is rebuilt,
the open asks' clear text, the marks and the component keys (`connectors/platform/circles`), and keep the day
signer's own state (`day-signer/`: the automatic answers' ledger) and desk-export's (`desk-export/`: its sequence
counters, which must never go back).

## Turn it on in the app

`./install module add circles` also sets `CIRCLES_ENROL=app`. Then, in the app, Settings ▸ Circles ▸ **Turn on
circles** is one tap: you save the recovery code, and the app takes this server's keys as it finds them (trust on first
use) and writes the set-up once. Nobody can set it up a second time over it, and no app tap undoes it.

What this does not protect against: a server that someone had already broken into before you turned circles on. The
code and the number in the terminal guarded against that; your sign-in to the app does not. So compare the
**set-up number**: the app shows it in Settings ▸ Circles, and

```bash
./install module status circles
```

prints it on the server. Different numbers: someone else set circles up first. Your app also refuses a set-up that is
not its own and says so.

To set it up by comparing a code and a number in the terminal instead, run `./install module login circles` (it works
with either setting). While it runs, the app meets only its code; if it ends with circles still not set up (the code
expired, or Ctrl-C) and the setting is still `app`, it says that the one-tap path is open again.
`./install set CIRCLES_ENROL=terminal` takes the one-tap path away at once, and `./install set CIRCLES_ENROL=app` gives it
back. The setup page cannot set `CIRCLES_ENROL`. Servers made by the setup page's cloud path and the Mac app take the
one-tap path unless `CIRCLES_ENROL=terminal`.

## Keep the recovery code, and add a second device

The app shows a recovery code once, when you set circles up. It is the way back in when you lose a device.

- **You still have the code:** you can make a new one in the app, Settings ▸ Circles ▸ Recovery code.
- **You lost the code, but still have an approving device:** that device keeps working. Nothing can replace the code,
  so add a second device now (Settings ▸ Circles ▸ Approving devices). Then losing one doesn't lock you out.
- **You lost the code and every approving device:** circles starts from scratch. Run
  `./install module login circles --reset-approvers` on the server. It first closes the one-tap path for good
  (`CIRCLES_ENROL=terminal`): a lost phone may still be signed in to this server, and with the path open it could set
  circles up as its only approver. So sign the lost phone out (the app's list of signed-in devices, on another phone)
  before anything else; only `./install set CIRCLES_ENROL=app` opens the one tap again. Approving devices, invite links, your circles and
  what each may get, the names of circles, contours and people, limits, wording, automatic answers, quote marks, trips,
  calendar answers and home hours are not carried over: you set them up again. The contours themselves stay in Memory.

## When nothing goes out

`./install doctor circles` says what holds it up.

- **A part waits for your signature, or refuses the signed changes:** every part that checks your signatures has a line.
  One that waits after a restore goes on once you have signed the current state in the app.
- **A part looks again by itself:** the device you set circles up on has a clock slightly ahead of the server's. Nothing to
  do: it goes on within two minutes.
- **A scheduled job failed, is late or has never run:** each job has a line with its last success. A job that cannot start
  at all shows only by its age. Look at the scheduler (on an experimental instance: at cron's lines) and at the log,
  `data/circles-jobs.log` (there: `DATA_DIR/experimental/circles-jobs.log` and `circles-cron.log`).
- **A calendar or an account is missing from the main instance's export** (on an experimental instance): docs/CHANNELS.md,
  "The scheduled jobs", says what happens meanwhile, and how to accept one you removed on purpose.

## On an experimental instance

There public-edge is off: the machine's own Caddy terminates TLS for the asker name and proxies it to desk-edge on the
loopback, port `EXPERIMENTAL_ASKER_PORT` (default 18794). `scripts/experimental.py asker-block` prints this
block with the instance's own name and port; with `ask.example.org` and the default port it is:

```caddyfile
ask.example.org {
	request_body {
		max_size 64KB
	}
	reverse_proxy 127.0.0.1:18794
	log {
		output file /run/caddy-asker/asker-access.log {
			roll_at 00:00
			roll_interval 24h
			roll_keep_for 120h
			roll_keep 7
			roll_size 6MiB
		}
		format filter {
			request>uri regexp [?#].*$ ""
			request>headers>Cookie delete
			request>headers>Referer delete
			request>headers>Authorization delete
			resp_headers>Set-Cookie delete
		}
	}
}
```

- It passes the client's address on as Caddy does by default and never sets or trusts X-Forwarded-For itself:
  desk-edge believes that header from this one hop only, so the edge's rate limit counts each asker.
- The access log is kept by time, as public-edge keeps its own: a new file every midnight, rolled files deleted after
  120 hours, so no entry is older than 7 days. Never a query string, a fragment, a cookie, a referrer or a credential.
- It lives on `/run`, a tmpfs, so it never reaches a disk or a backup. Make its directory exist after every boot:
  put `d /run/caddy-asker 0750 caddy caddy -` in `/etc/tmpfiles.d/caddy-asker.conf`, then run
  `sudo systemd-tmpfiles --create /etc/tmpfiles.d/caddy-asker.conf`.

**State: experimental.** Checked by the tests: passkeys and the page in Chromium with a virtual authenticator, the
gate's checks against stand-ins for desk-core and the senders, the holding reply's timing, and the compose wiring.
Not checked: a real asker on a real phone, a live model, and Web Push to a real browser.
