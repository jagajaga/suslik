# Secrets & payments in the Suslik app

Settings → Secrets & payments in the owner's Suslik app does what the web panel does:

- **Secrets**: set or rotate a key (values are write-only; the app shows only "set" / "not set").
- **Logins**: linked Google accounts (unlink), and the standing "always allow" permissions (remove).
- **Payment card**: add, replace, delete. Typed in the app, sent once, stored encrypted on this
  host as from the panel (`selfadmin/payments.py`); never shown again, never logged.
- **Limits and on/off**, the month's spending, and the attempt log.
- **Approvals**: what the assistant asks to do, with the diff of a code change; approve or deny.

Limits and on/off can also be changed in chat, by the owner's own words (`pay.settings`).

## How a change is proven

```
phone ──(device token)──▶ Suslik gateway ──file──▶ ~/suslik-gateway/data/secure/requests/<id>.json
                                                     │ selfadmin.path → selfadmin.service
                                                     ▼
                                    selfadmin/appops.py verifies, applies, writes results/<id>.json
```

- Once per phone, the owner enters the 6-digit code of his authenticator (the same as the web
  panel's). The phone makes a P-256 key in its keystore that can only sign right after a strong
  biometric check; the host keeps its public key (`~/.local/state/suslik/selfadmin/app-devices.json`).
- Every change is a JSON payload signed by that key: what to do, a timestamp, a nonce. The host
  checks the signature with openssl, the age (5 minutes) and that the nonce is new, then applies it.
  The gateway only carries the file: it cannot make or alter a change.
- Turning payments off and denying a request take power away and need no signature.
- A waiting request also comes as an Inbox item with a push that has **Approve** and **Deny** on it (`suslik/src/approvals.js`).
  One tap in a signed-in device of the owner decides, without the phone's signature, for the verbs in `selfadmin/appops.py` `TAP`
  only: a tested code change, a restart, a job, a switch or a setting, an update, an undo. So whoever holds a signed-in,
  unlocked device can approve these, and the host trusts the gateway for them. Purchases, payments, sign-ins and the approval rules still need the
  signature; their item opens Settings, Secrets. The assistant cannot tap: a decision comes from `/api/v1` only, never from the bot
  listener or a card's Telegram copy, and it has no token for the panel's internal API.
- Secret changes go to `scripts/apply-staged-secrets.py` through a host-only file
  (`app-staged-secrets.json`). Changes staged by the web panel now need the owner's code too: the
  panel is reachable from other containers on its network, so a staged file proves nothing alone.
  The panel also answers only its proxy (Caddy).

`scripts/selfadmin devices` lists the phones; `scripts/selfadmin devices forget ID` removes one
(the app can also forget itself); `scripts/selfadmin devices add NAME KEY` sets a key up from the host's
shell (being there is the proof; used for end-to-end checks with a throwaway key).

## Through the web panel (2026-11-19: Settings → Secrets, gateway `/api/v1/secrets`)

The apps' newer screens mirror the whole panel (keys with last 4 and hints, Google, Slack, card, limits,
approvals with diffs and screenshots, lock) through the panel's **internal JSON API**
(`secrets-panel/app.py` `InternalHandler`, port 8001, not routed by Caddy):

```
app ──(session + signed payload)──▶ Suslik gateway ──(bearer token)──▶ panel :8001 /internal/v1/...
                                     checks the signature,               reads the redacted files;
                                     rate limits, tripwire               stages data/app/requests/<id>.json
                                                                           │ selfadmin.path → appops (channel "panel")
                                                                           ▼
                                   data/app/results/<id>.json  ·  data/app/apply/<id>.json (staged → applying → applied|failed)
```

- The API answers only the container named by `PANEL_INTERNAL_CLIENT` (`suslik-gateway`) and only with the
  token in `data/internal-api.token`, which `scripts/refresh-secrets-status.py` makes once and copies to
  `~/suslik-gateway/keys/secrets-panel.token`. No token, no answer.
- Same checks as above, plus: the payload names the gateway device that carries it (`"device"`), so a
  signed request cannot be sent through another signed-in device.
- More ops: `slack.unlink`, `pay.save` (the panel's whole Change form), `approval.always`,
  `selfadmin.lock` (unsigned: takes power away) and `selfadmin.unlock` (refused after five wrong codes, as on
  the panel). `secret.set` may make a new Slack workspace's keys; it may not set a Google refresh token.
- `scripts/apply-staged-secrets.py` reports each app request's apply in `data/app/apply/<id>.json`, and writes
  `data/changes.json` (KEY → when and by whom it last changed) and `data/apply-last.json`. `TEST_DUMMY_*` keys,
  like Slack's, restart nothing: a whole apply cycle can be checked without touching the assistant.
- `data/app/devices.json`: the set-up keys (public) for the gateway's own signature check.

The contract for the apps is the "Secrets" section of the API description in the gateway's repository
(suslik-gateway).
