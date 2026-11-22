# Module `auth`: the web panel

Adds the only published service, the auth proxy (`edge`), and behind it the assistant's
control UI, the secrets form and the people panel.

```
./install module add auth      # on by default
./install doctor auth
```

## Local mode (default)

Plain HTTP on `127.0.0.1:EDGE_HTTP_PORT` (8080), one user, password checked by the proxy.
Nothing is reachable from another machine. From your laptop:

```
ssh -L 8080:127.0.0.1:8080 <host>      # then open http://127.0.0.1:8080/secure/bot/admin/
```

| Path | What |
|---|---|
| `/secure/bot/admin/` | the assistant's control UI |
| `/secure/secrets/` | form to add or change API keys; applied within a minute |
| `/secure/people_merge/` | people panel: merge and curate identities in the graph |

The first login is written once to `STATE_DIR/auth/initial-password.txt` (mode 600; `STATE_DIR`
defaults to `state/` in the checkout). Store it in a password manager and delete the file;
`./install doctor auth` reminds you. To set a new password: delete
`STATE_DIR/auth/password.bcrypt`, run `scripts/stack-init.py`, then
`scripts/stack up -d --force-recreate edge`.

Local mode is one password over plain HTTP. The installer refuses `EDGE_BIND` other than
loopback in this mode.

## Domain mode: a portal and a second factor

Point a DNS name at the machine, open ports 80 and 443, then:

```
./install auth domain bot.example.org
./install auth totp
```

The first command sets `AUTH_MODE=domain`, binds the proxy to `0.0.0.0:80/443`, obtains a
certificate from Let's Encrypt, starts the Authelia portal, updates the allowed origins in
the gateway config (`render-openclaw.py --update`), and recreates the proxy and the
gateway. A separate first login is generated for the portal, in
`STATE_DIR/auth/initial-password-portal.txt`.

The second command enrols a time-based one-time password **without e-mail**: it asks the
portal's own command line for a new TOTP secret for `AUTH_USER` and prints the `otpauth://`
address once (and a QR code when `qrencode` is installed). Add it to an authenticator app;
the next login asks for the code. Running it again replaces the secret, which is also how you
recover a lost phone, so shell access to the server is equivalent to the second factor.

Options in `config/instance.env`:

| Setting | Meaning |
|---|---|
| `EDGE_TLS=auto` | Let's Encrypt (default). `internal`: Caddy's own CA (testing). `off`: another proxy terminates TLS |
| `AUTH_POLICY` | `two_factor` (default) or `one_factor` |
| `AUTH_USER` | the single user's name (`admin`) |

**Behind a web server you already run:** set `EDGE_TLS=off` before `./install auth domain`,
which then leaves the proxy on `127.0.0.1`. `scripts/host-caddy-snippet.sh` prints the block
for a host Caddy.

Back to local mode: `./install auth local` (stops and removes the portal container).

## Checked by the install test

Local mode: 401 without a password, 200 with the generated one for all three paths; only
the proxy publishes a port, on loopback. With `E2E_FULL=1`: the switch to domain mode
(`EDGE_TLS=internal`), TOTP enrolment through the command line, and the switch back.
Not checked: a Let's Encrypt certificate, a browser login with the code.
