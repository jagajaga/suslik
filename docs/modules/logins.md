# Logins and guarded payments

The assistant can do real-world tasks end to end ("find me a tennis court in SF tomorrow around
12 and book it"): sign in to sites with **your saved logins from your password manager**
(Proton Pass; others can be added, in core or as an add-on:
[LOGIN_PROVIDERS.md](../LOGIN_PROVIDERS.md)), and pay or book
only after **you approve with a code, every time**. It never sees a password, user name or
one-time code; it never presses a final Pay / Book / Reserve button itself.

Status: **experimental, off by default.** Proven end to end with a fake
vault and a local test site (below); not yet with a real Proton account.

Code: `selfadmin/logins.py` (the verbs), `selfadmin/domains.py` (which site an address belongs
to), `selfadmin/passvault.py` (the one vault, the same for every password manager),
`selfadmin/vaults/` (one file per password manager), `selfadmin/browser.py` + `selfadmin/cdpfill.py`
(filling and clicking), `openclaw/skills/logins/` and `openclaw/skills/concierge/` (what the
assistant is taught), `scripts/logins` (your command). Built on self-administration
([SELF_ADMIN.md](../SELF_ADMIN.md)): the same request files, the same host service, the same
approval page and code.

## How it works

```
assistant: "login https://www.rec.us"  ──request file──▶  host service (selfadmin)
                                                            │ site = rec.us (public suffix list)
                                                            │ one item in the Bot vault for rec.us?
                                                            │   (the manager lists addresses; the host decides sites)
                                                            │ a browser tab open on that origin?
                                       first time: you approve with a code (+ "always allow rec.us")
                                                            │
          the manager's CLI (host only) ──secrets──▶ filler container ──DevTools──▶ the tab
                                                            │ checks page site + form target, fills, submits
assistant  ◀── "logged in as j***@e***.com"  ────────────────┘   (or why not; never a value)
```

**Where the secrets live.** In your password manager, in one vault (default `Bot`, a Proton
Pass vault). `LOGINS_PROVIDER` says which manager. The
host reads it with the manager's official CLI; its session lives under
`~/.local/state/suslik/logins/` (mode 700) or in the worker’s private Proton Pass mount. Each secret
is read only when a login runs, held in the service's memory in an object that cannot be
printed or serialised, handed to the filler on its standard input, and dropped. The
non-secret index (item ids, sites, a masked user name) is cached for ten minutes in
`logins/index.json`.

**The same for every password manager.** The manager's code only lists the vault's login
items with their stored addresses and reads one item's values. Which site an address belongs
to, one login per site, the approvals, the filler, redaction and the audit are shared code
and do not change with the manager. Every manager passes the same conformance suite
(`tests/test_vault_providers.py`) against a fake of its CLI.

**How filling works.** The browser runs inside the gateway container and listens for the
DevTools protocol on that container's loopback only. Compose starts a separate
`browser-helper` with the selfadmin profile. It shares only the gateway's network namespace, and is put back on it when the gateway was made again or restarted.
Its only mount is the read-only script. It runs unprivileged with no capabilities or open
listener. Each request starts a fresh process over stdin through the project's Docker proxy.
The process exits after one reply. The standalone host still uses a temporary container.
The helper attaches to the one tab on the requested origin
and runs its checks and actions in an **isolated JavaScript world** (the page's scripts cannot
replace the functions it uses), each check in the same synchronous call as the action it
guards:

- the page is https and on the vault item's site (same registrable domain); otherwise
  nothing is typed;
- the login form does not post to another site, and does not use GET;
- it fills user name and password (or user name first, then password, on two-step forms),
  submits, waits, then the one-time code if the site asks and the item has one; a form shown
  again after a submit means "not accepted" and nothing is typed twice;
- fields it filled are cleared if it stops before the end;
- if the site redirects the login to another site (single sign-on), it stops there.

**Domain checks** (`selfadmin/domains.py`). A login belongs to the site (eTLD+1, by the public
suffix list from the `publicsuffix` package; without it nothing matches) of the addresses
stored with the vault item. A page gets it only if its own site is identical: `www.rec.us`,
`book.rec.us` → `rec.us`; `rec.us.evil.com` → `evil.com` (refused); `me.github.io` is its own
site. Refused before anything else: anything but https on port 443, user info in the address
(`https://rec.us@evil.com`), IP addresses, single-label hosts, a public suffix itself, and any
internationalised name (non-ASCII characters or an `xn--` label), which is how look-alikes
such as `rес.us` with Cyrillic letters arrive. A vault item for a site whose real name is
internationalised therefore cannot be used. When a site has several accounts, the request names one (`--account`, the masked user name of the site list) and the approval shows it.

**Approval points.**

| Verb | Approval | Notes |
|---|---|---|
| `logins.sites` | none (read) | sites and masked user names; no secrets |
| `login <origin>` | your code the first time per site; **"Always allow this site"** offered | later logins to an allowed site run at once and you get a one-line FYI; every login is audited (site, time, result) |
| `purchase.confirm` | your code **every time**; "always" is never offered and never accepted | see below |
| `site.logout <origin>` | none (only reduces) | clears the site's cookies and storage |

**`purchase.confirm`.** Before any final Pay / Book / Place order / Reserve, the assistant names
the button (a CSS selector matching only it, and its exact text), what, when, amount and
currency. The host looks at the page itself: the selector must match exactly one visible
element with exactly that text, on the named site. It takes its own screenshot with the button
outlined in red, finds the amounts printed on the page, and sends you one Telegram message (the
screenshot, then the site **as the host saw it**, the button, the assistant's description marked
as its words, whether its amount is printed on the page) with Approve / Deny links to the
approval page, which shows the same screenshot. The request expires after 15 minutes at most.
After you approve, **the host presses the button**, only if the page is still the same
address and the button's markup is byte-for-byte what you saw; otherwise nothing is clicked.
It returns the resulting page text to the assistant, keeps both screenshots in
`~/.local/state/suslik/selfadmin/purchases/`, and logs the browser out of the site
(`LOGINS_LOGOUT_AFTER_PURCHASE=on`, the default).

**Small amounts without a code (optional, off).** `scripts/selfadmin purchase-limit rec.us 30
USD` lets purchases on that one site up to that amount and currency run without asking, and
only when the amount the assistant gave is printed on the page the host saw.
`scripts/selfadmin purchase-limit rec.us off` removes it; `purchase-limits` lists them. The
assistant cannot set or change a limit. Default: none, every purchase asks.

## Setting it up

### 1. Choose the password manager

```bash
scripts/logins providers              # the managers, their capabilities and how each is restricted to one vault
scripts/logins providers protonpass   # one manager's steps, in order
scripts/logins use protonpass         # LOGINS_PROVIDER=protonpass (the default)
```

On the packaged layout `./install module add logins` asks the same question and prints the
steps; `./install module login logins` runs `scripts/logins login`; `./install doctor logins`
runs `scripts/logins doctor` (the CLI, the session, the vault, one line each).

| | Proton Pass (`protonpass`) |
|---|---|
| CLI | Proton's `pass-cli` (`scripts/logins install-cli`) |
| Plan | Pass Plus, Family, Professional or a bundle |
| The one vault | a vault, default `Bot` |
| Who limits the host to it | Proton's server (shared vault, or a token for that vault) |
| Session on the host | `logins/pass-cli/` (file key provider); tokens re-login on their own |
| One-time codes | computed by `pass-cli` |

Bitwarden / Vaultwarden was removed from the core in 2026-12; it can come back as an add-on.
An `instance.env` that still says `LOGINS_PROVIDER=bitwarden` gets an error saying so.

### 2. Proton Pass

**The plan and the vault.** The CLI needs Pass Plus, Pass Family, Pass Professional or a Proton
bundle. In your own Proton Pass create a vault named **`Bot`** and put in it only the logins
the assistant may use (each with the site's address; add the 2FA secret to the item if the
site uses one). Keep cards out of it.

**Give the server access to that vault only — choose one.**

*A. A separate Proton account for the server (recommended).* Create a Proton account for the
server (it needs a plan that includes the CLI; check before paying). From your account share
the `Bot` vault with it as **Viewer** (Proton Pass → vault → Share, or
`pass-cli vault share --vault-name Bot <server-account-email> --role viewer`). The server account
accepts the invitation. That account can then read only what you shared; your other vaults are
not visible to it at all. On the server:

```bash
scripts/logins install-cli          # Proton's binary to ~/.local/bin, SHA-256 checked against Proton's list
scripts/logins login                # interactive: the server account's e-mail, password, 2FA (once)
scripts/logins check                # lists the vault's sites and masked user names
```

The session stays on the host (`PROTON_PASS_KEY_PROVIDER=fs`, key and session in
`~/.local/state/suslik/logins/pass-cli/`, mode 700).

*B. Same account, one vault, with an access token.* In your own account (on a computer where
`pass-cli` is logged in):

```bash
pass-cli pat create --name suslik --expiration 1y
pass-cli pat access grant --pat-name suslik --vault-name Bot --role viewer
```

The token is shown once. On the server: `scripts/logins install-cli`, then
`scripts/logins set-pat` (paste it; input hidden; stored mode 600 in
`~/.local/state/suslik/logins/pat`), then `scripts/logins check`. The token sees only the
`Bot` vault, read-only. Proton limits token sessions to two hours; the host logs in again with
the token when needed (the token goes into the environment of that one `pass-cli login`
call, never into its arguments). Renew before it expires (`pass-cli pat renew`, then `set-pat`).

In both cases the vault name is `LOGINS_VAULT` (default `Bot`) in `config/instance.env`.

### 3. Switch it on

Self-administration must be on and enrolled ([modules/selfadmin.md](selfadmin.md)). Then:

```bash
scripts/logins enable     # checks the vault, sets LOGINS=on, turns on the logins and concierge skills
                          # (skills.entries.*.enabled in the gateway) and adds a short section to the workspace instructions (backup beside it)
scripts/logins status
```

`scripts/logins disable` reverses all three. The skills are gated on
`skills.entries.<name>.enabled` in the gateway config, so they stay invisible until enabled.

Settings (`config/instance.env`, none writable by the assistant):

| Key | Default | |
|---|---|---|
| `LOGINS` | `off` | the switch for `login`, `purchase.confirm`, `logins.sites` |
| `LOGINS_PROVIDER` | `protonpass` | the password manager: `protonpass` (`scripts/logins use`) |
| `LOGINS_VAULT` | `Bot` | the only vault read |
| `LOGINS_NOTIFY_ALWAYS` | `on` | FYI message when a login runs on an "always" grant |
| `LOGINS_LOGOUT_AFTER_PURCHASE` | `on` | clear the site's cookies after the host pressed Pay |
| `LOGINS_FILLER_IMAGE` | `python:3.11-slim` | standalone host only. Compose uses the stack's pinned Python image |
| `LOGINS_PASS_CLI` | `pass-cli` on PATH, else `~/.local/bin/pass-cli` | Proton Pass: the CLI binary |

## What the assistant can and cannot do

Can: list the sites it has logins for (masked user names), ask the host to sign in on a tab it
opened, ask you to approve a purchase, read the page that results, log out of a site.

Cannot: see or print a password, user name or code (the host never returns one; results,
records, the audit log, your messages and the approval page are additionally redacted against
the values it just used); get a login filled on any site but the one the vault item names;
approve anything; make "always" cover a purchase; set a purchase limit.

## Revoking

| | |
|---|---|
| One site's "always allow" | the approval page (Revoke), or `scripts/selfadmin grants` / `revoke <id>` |
| Everything at once | `scripts/logins disable` (or `scripts/selfadmin lock`) |
| The server's vault access | Proton option A: remove the server account from the vault's members (Proton Pass → Bot → Manage access); option B: `pass-cli pat delete` in your account. Then `scripts/logins logout` on the server |
| A login | remove or move the item out of the `Bot` vault (the index refreshes within ten minutes, at once on a miss) |
| Logged-in browser sessions | `site.logout` (the assistant), or ask it to; the browser profile is `openclaw/browser/` |

Audit: `scripts/selfadmin audit` (`login_result site=… result=…`, `purchase_click site=… amount=…
result=…`, approvals, grants).

## Honest limits

- **On the older layout the assistant has a shell in the gateway container** (`EXEC_MODE=full`).
  From there it can reach the browser's DevTools port itself, like the filler does. A hijacked
  assistant could therefore, while a login is being filled, read the password field or the
  request carrying it, and it can click any button on a page that is already logged in,
  including Pay, without `purchase.confirm`. The design keeps the secrets out of its prompt,
  files and results and makes the honest path the only one it is taught; it is not a wall
  against code execution in that container. Mitigations: `EXEC_MODE=ask`; payment-capable sites
  stay logged out after each purchase; no card is ever stored in the assistant's browser
  profile (never type one there; let 3-D Secure go to your phone, so a card payment it started
  alone still needs you); keep "always allow" for sites where a hijacked session costs little.
- **OpenClaw has no per-button policy.** Nothing in the gateway config can forbid clicking a
  "Pay" button with the browser tool. `browser.evaluateEnabled: false` removes the browser
  tool's arbitrary JavaScript (which could read a filled field) at some cost to scraping;
  it does not stop the shell path above.
- **Scripts already in the page see what is typed**, as with any password manager's autofill:
  the site's own, or anything the assistant injected into that tab earlier. The isolated world
  protects the filler's code, not the field's value.
- **The amount is the assistant's word.** The host shows whether it is printed on the page and
  lists the amounts it found; compare with the screenshot. The limit feature relies on that
  check and on a per-site maximum.
- **The screenshot shows the viewport**, scrolled to the button. Terms below the fold are not
  in it.
- **Forms the filler does not understand** (login inside an iframe, CAPTCHAs, passkeys, magic
  links, single sign-on to another site) are refused with a reason; the assistant tells you.
- **Approvals are as good as your reading.** The site in the message is the host's; the
  description is the assistant's.
- `pass-cli`'s JSON item format is not a documented interface; the parser looks for the field
  names (`urls`, `username`, `email`, `totp_uri`). `scripts/logins check` shows whether it
  reads your vault.
- Proton token sessions expire every two hours. Log the host out when you stop using logins.
- The packaged layout supports the personal Proton Pass add-on through the isolated browser helper.
  The add-on only handles logins. Existing payment settings are independent.

## Connect from Suslik on a packaged server

The owner prepares a private directory outside the checkout and shared data tree. Put the official
executable at `pass-cli` inside it and create `state/` there with mode 700, owned by the worker user.
Set `PROTON_PASS_ADDON_DIR` to that absolute directory and `LOGINS=on`, with the Proton Pass provider.
Recreate selfadmin with the browser helper and updated secrets panel. Only selfadmin mounts this directory.

In **Settings → Connections → Add a service → Proton Pass**, choose **Sign in with Proton**.
By default use a separate Proton account with Viewer access to the shared Bot vault.

For a personal installation, set `PROTON_PASS_PRIMARY=on` and use your main account.
Complete the [browser login](https://developer.proton.me/pass-cli/reference/login) on
Proton's site, then return to the same device in Suslik. Tap **Choose a vault**,
select one vault, and tap **Connect vault** within five minutes. To change vaults,
disconnect and sign in again. Sign out of the add-on before changing modes.

The temporary session has account access during setup. Suslik reads vault metadata
and waits for the owner's choice before requesting Viewer access by share ID.
The picker uses a short-lived link issued to the device that started sign-in.
Keep that link private. The browser sends the ticket in a POST body and removes
it from the address bar. Normal connection status never contains vault names or
selection links. Cancelling or letting the selection expire ends the session.
The worker rejects tokens that can see multiple vaults in this mode.

The owner starts sign-in through the authenticated Connections API. Only that start response
contains the Proton URL. The temporary account session runs inside selfadmin in memory-backed
storage. It creates a three-month Viewer token for the configured vault. The worker verifies
that token before saving it and drops the temporary session. Suslik does not renew the token
on its own. Disconnect and sign in again when it expires.

If the account cannot grant Viewer access or needs a separate Pass password, use the signed
**Secrets → API keys & secrets → Proton Pass** field to save a
[personal access token](https://developer.proton.me/pass-cli/reference/pat) with Viewer access
only to Bot. Never send the token, password or browser sign-in URL in chat.

Disconnect clears local access, the site index and login grants. Revoke the token in Proton to
invalidate it elsewhere. Existing website sessions need their own logout.

## Tests

- `tests/test_vault_providers.py`: the conformance suite every password manager passes
  against a fake of its CLI (`tests/fixtures/fake-pass-cli`):
  listing only the vault's logins, credentials and codes, the not-signed-in and unknown-vault
  errors, an item of another vault never returned whatever its id, and no secret in any
  error, traceback, log, output, argument list, index, audit, result or written file, even
  when the CLI prints every secret it has to stderr. Its guards are mutation-checked.
- `tests/test_logins.py`: site matching (subdomains, public suffixes, look-alikes, IDN, http,
  ports, user info, IPs), the gate (switched off, no approval → nothing read or typed, forged
  approvals, decisions written where the assistant writes), "always" only for one site and
  never for purchases, purchase limits, the panel page, and that no test secret reaches any
  written file or result. Its guards are mutation-checked.
- `tests/e2e/logins_e2e.py` (run on a host with the stack; touches nothing live except opening
  and closing test tabs in the browser): the real assistant, browser and host service, a fake
  `pass-cli` with random test credentials, a local https test site with a password + one-time
  code login and a checkout, served on the gateway's loopback under `shop.bot-e2e.localhost`
  and the look-alike `shop.bot-e2e.localhost.evil.localhost` (it runs through the
  Proton Pass provider). It proves: login only after the
  code; the right password reaches only the right host; purchase.confirm with the host's
  screenshot; exactly one reservation, pressed by the host after approval; logout afterwards;
  the look-alike refused by the host even when requested directly; the "always" grant; and that
  the test password, code key, token and user name are in no result, record, message,
  transcript or gateway log.
