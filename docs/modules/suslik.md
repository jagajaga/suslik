<!-- SPDX-License-Identifier: AGPL-3.0-only -->
# Module `suslik`: the Suslik server

The apps' gateway: chats, the inbox and pairing. It runs as the service `suslik-gateway` in
`stack/compose.yml`, built from `suslik/`, on its own internal network `suslik` (shared only with
the assistant, the graph tools and the meetings service). It publishes no port itself. It is public
over HTTPS when `SUSLIK_PUBLIC_NAME` is set, and only it is: the secrets panel, the graph viewer and the rest of the stack
stay bound to the machine.

```
./install module add suslik
./install module login suslik
```

**State: experimental.** Pairing and the gateway are tested; Google push is off on
self-built servers (no Firebase key).

## Pairing an app

`./install module login suslik` asks the running server for a pairing code and prints two links that
carry it, with the time it runs out: a link to open on the phone (`https://<name>/pair?code=...`) and
the app link (`suslik://pair?server=<name>&code=...`). On a Mac, paste the app link into the sign-in
screen's server field. The code is not printed on its own: neither app has a field to type it into. A code is
valid for 15 minutes, works once per device and for up to five devices. Ten wrong attempts in ten
minutes from one address are refused for a while. Run the command again for a fresh code.

## Signing in again

The owner can always sign back in on a new phone without a code: user name `owner`, the password
and the authenticator (TOTP) shown once on the setup page's done screen. The server stores neither
in the clear.

## Keys and settings

The server reads its keys as files in `<data>/suslik/keys` (mode 600), written by
`scripts/stack-init.py` from `secrets.env`: `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`,
`TELEGRAM_BOT_TOKEN` and `UPLOAD_TOKEN`. The secret it shares with the assistant's notify skill is made
once and copied into the assistant's `credentials/`. A changed key file restarts only `suslik-gateway`.

It follows `AI_PROVIDER`, `AI_MONTHLY_LIMIT_USD` and `GRAPH_STATE` from `config/instance.env`, and
reads the assistant's spend ledgers to warn before the monthly limit.

## Meetings

Meetings start off: they need an ElevenLabs key. `./install module add meetings` (with
`ELEVENLABS_API_KEY` set) turns them on and the installer points the server at the meetings service
(`SUSLIK_MEETINGS_URL=http://meeting-sync:8000`); the setup shows an Inbox item until then.

## Subscription sign-in

The setup page can sign the assistant in with a Claude Pro or Max subscription instead of an API key.
It shows a link to Claude; open it, sign in, and paste the code Claude shows back into the page. The
sign-in is stored only in the assistant, never in the setup answers or a log. A subscription token
lasts a year; Claude's weekly limits apply to it, so heavy use can pause the assistant until the limit
resets.

A ChatGPT Plus or Pro sign-in is not available in this version of the assistant: it can save a ChatGPT
login only through an interactive terminal. Choose an OpenAI API key instead.

## No Google push

A self-built server has no Firebase key, so there is no push through Google. The apps fetch new
messages in the background instead, by asking the server for what is new.

## Hosts outside the stack

`suslik/deploy/deploy.sh` remains the way to run the same server on a host that does not use this
stack.

Not checked: push notifications through Google.
