# Modules `gmail` and `calendar`: Google

| Module | Adds |
|---|---|
| `calendar` | hourly export of your calendars and a daily export of contacts into the vault and the people registry; a daily check that the tokens still work |
| `gmail` | daily import of new mail into `vault/Gmail/` and the graph |
| either | the `google-actions` service, through which two skills work: `google-actions` (create calendar events and mail drafts) and `gmail` (read, search and count mail, read a thread, archive, mark read) |

## Where the credentials live

In `secrets.env` on the server, read by the scheduler's export jobs and by one small
service, `google-actions`. **The assistant's container never holds a Google credential.**
Its two Google skills call the `google-actions` service instead, which offers:

| Operation | For | Limits |
|---|---|---|
| list the linked account labels | both skills | labels only |
| create a calendar event | `google-actions` | guests are refused unless `GOOGLE_ACTIONS_INVITES=on`, because Google mails every guest an invitation — a way for a manipulated assistant to send text to an address of its choice |
| create a mail draft | `google-actions` | never sent |
| one Gmail, Calendar or People API call | `gmail` | passes the `gmail` skill's own gate: only those three API hosts (matched exactly, so a token cannot be sent elsewhere), and never send, import, insert or permanent delete. Calendar writes are refused here (use the event operation). `GOOGLE_MAIL_TOOL=off` removes this operation |

No operation returns a token. What the last row means in practice: **with the `gmail` skill
the assistant can read your mail**, as far as the linked account's scopes go. That is its
purpose, and it is also the largest thing an injected instruction could abuse: mail it reads
can be quoted to you, and, with web access on, leaked (docs/SECURITY.md). If you want events
and drafts but not mail reading, set `GOOGLE_MAIL_TOOL=off`.

On the older layout (credentials in the gateway's environment) both skills call Google
directly, with the same refusals; that path is unchanged.

## One-time setup in Google Cloud

1. https://console.cloud.google.com > create a project.
2. APIs & Services > Library > enable **Gmail API**, **Google Calendar API**, **People API**.
3. OAuth consent screen > User type **External** > fill in the name and your address >
   add yourself as a user > then **Publish app** (status "In production"). In "Testing"
   Google expires every refresh token after 7 days. An unverified app in production shows a
   warning screen you click through; that is fine for your own use.
4. Credentials > Create credentials > OAuth client ID > **Web application**. Authorised
   redirect URIs:
   - `http://localhost:8765/` (terminal flow, works in every mode)
   - `https://DOMAIN/secure/secrets/oauth/google/callback` (button in the secrets form; domain mode)
5. Store the client:

```
./install secret GOOGLE_OAUTH_CLIENT_ID
./install secret GOOGLE_OAUTH_CLIENT_SECRET
```

## Link an account

```
./install module add calendar            # and/or gmail
./install module login calendar --account personal
```

It prints a Google address. Open it in any browser and approve. The browser is sent to
`http://localhost:8765/?code=...`, which does not load; copy that address from the address
bar and paste it into the terminal. The refresh token is stored as
`GOOGLE_REFRESH_TOKEN_PERSONAL`, the account is added to `GMAIL_ACCOUNTS`, and the services
that read it are restarted. Repeat with another label (`--account work`) per account.

Scopes requested:

| Flags | Scopes |
|---|---|
| (default) | `gmail.readonly`, `calendar.readonly`, `contacts.readonly` |
| `--only calendar` | just that part (`gmail`, `calendar`, `contacts`) |
| `--actions` | adds `gmail.compose` (drafts) and `calendar.events` (create events) |
| `--triage` | adds `gmail.modify`, which the `gmail` skill's archive and mark-read need. Google has no narrower scope for removing a label; this one also covers sending, which the skill and the service refuse |

`gmail.compose` technically allows sending; the service has no send operation.
In domain mode the "Connect Google account" button in the secrets form does the same with
one click, but asks for the wider scope set that form was written for (including
`gmail.modify`); prefer the terminal flow.

## Check

```
./install doctor calendar        # service up, every listed account linked, Google accepts the tokens
scripts/google-link.py --list    # labels only
```

To unlink: remove the app at https://myaccount.google.com/permissions and clear the
`GOOGLE_REFRESH_TOKEN_<LABEL>` line (secrets form, or `secrets.env`).

## State on a new install

Proven by the install test (`E2E_FULL=1`): the service starts, the assistant's container
reaches it with both skills and has no Google variable in its environment. Proven by unit
tests: the operations, the refusal of everything else (send, permanent delete, other hosts,
look-alike hosts), the invitation and mail switches, the scope sets. **Not proven**:
a real consent round trip, and the export jobs running in the scheduler with the read-only
scopes (the author's own installation uses the wider set).
