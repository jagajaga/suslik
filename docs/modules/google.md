# Modules `gmail` and `calendar`: Google

| Module | Adds |
|---|---|
| `calendar` | hourly export of your calendars and a daily export of contacts into the vault and the people registry; a daily check that the tokens still work |
| `gmail` | daily import of new mail into `vault/Gmail/` and the graph |
| either | the `google-actions` service, through which two skills work: `google-actions` (create calendar events and mail drafts, and send a draft if you allow it) and `gmail` (read, search and count mail, read a thread, archive, mark read) |

## Where the credentials live

In `secrets.env` on the server, read by the scheduler's export jobs and by one small
service, `google-actions`. The assistant's container holds no Google credentials by default.
Older installations with `GATEWAY_GOOGLE_ACTIONS=on` keep an extra copy in the assistant's
environment. The two Google skills use the built-in service even on those installations,
so adding an account to the running service refreshes access without restarting the assistant.
Replacing or removing existing credentials still refreshes every service that holds them.

The Google service offers:

| Operation | For | Limits |
|---|---|---|
| list the linked account labels | both skills | labels only |
| create a calendar event | `google-actions` | guests are refused unless `GOOGLE_ACTIONS_INVITES=on`, because Google mails every guest an invitation — a way for a manipulated assistant to send text to an address of its choice. A Google Meet link is attached unless the skill passes `--no-meet` |
| create a mail draft | `google-actions` | not sent. A reply can go into the original thread (`--thread-id`, `--in-reply-to`) |
| delete one mail draft | `google-actions` | drafts only: the id is checked against the drafts first, so a message (sent or received) is never deleted. Gmail deletes a draft at once. The skill deletes only a draft the owner asks for |
| send a mail draft | `google-actions` | refused unless `GOOGLE_ACTIONS_SEND=on`. Takes only the id of a draft that already exists, so nothing is composed and sent in one step; the skill sends only when you ask it to send that message. It also names the Suslik card that showed you the email: the draft's text must be the card's word for word, the card must be open or answered with Send (not closed, not answered otherwise), and an email with the same text already in Sent (in its thread, or to the same address and subject in 30 days) is refused, so nothing is sent twice. After sending, the card is closed. `gactions.py can-send` (and `canSend` on every new draft) tells the assistant whether sending is on, so it never tells you it cannot send while it can |
| Drive writes: create a Doc, Sheet, Slides or folder; write or append Sheet cells, add a tab; append or replace Doc text; rename, move, trash, restore, delete, share, unshare; any other Drive/Docs/Sheets/Slides API call | `google-actions` | the gate below; tokens only to those four APIs |
| find Drive files by name or content (My Drive, shared with him, shared drives, every allowed account); read one by id or pasted link: a Sheet (one tab or all) as CSV, a Doc or Slides as text, a PDF's text, Word/Excel/PowerPoint as text, text files | `google-actions` | read-only (`drive.readonly`, `spreadsheets.readonly`), and only for an account the owner allowed in the app (below), which sets `GOOGLE_DRIVE_READ_<LABEL>=on`; at most 1 MB of text |
| one Gmail, Calendar or People API call | `gmail` | passes the `gmail` skill's own gate: only those three API hosts (matched exactly, so a token cannot be sent elsewhere), and never send, import, insert or permanent delete. Calendar writes are refused here (use the event operation). `GOOGLE_MAIL_TOOL=off` removes this operation |

No operation returns a token. What the last row means in practice: **with the `gmail` skill
the assistant can read your mail**, as far as the linked account's scopes go. That is its
purpose, and it is also the largest thing an injected instruction could abuse: mail it reads
can be quoted to you, and, with web access on, leaked (docs/SECURITY.md). If you want events
and drafts but not mail reading, turn off "Read and sort my mail" (`GOOGLE_MAIL_TOOL`).

These three settings are switches in the apps, on the row **Gmail and Calendar for the assistant**
(Settings ▸ Connections, once Google is set up): reading mail (`GOOGLE_MAIL_TOOL`, on by default), sending a
draft (`GOOGLE_ACTIONS_SEND`, off) and inviting guests (`GOOGLE_ACTIONS_INVITES`, off). A switch writes
`config/instance.env` and recreates only `google-actions` (and, on the older layout, the gateway for sending);
`PUT /v1/ext/google-assistant {"settings": {"KEY": "true"|"false"}}`.

The built-in Google service enforces the guest switch even on older installations that
still have credentials in the gateway. If invitations used to work through a direct
connection, check **Invite guests to events** after upgrading. The switch applies to
all linked accounts. Gmail sending has its own switch.

Before proposing an event with guests, the assistant checks `gactions.py can-invite`.
When disabled, it points to the app setting and keeps the requested guest list.
When enabled, the assistant asks for approval with the event details and guest addresses.
The result lists the guests Google returned. Check the existing event if anyone is missing
to avoid sending duplicate invitations.

## The guided setup in the apps

On a server set up from the setup page, **Settings ▸ Connections ▸ Google** (also Data health rows that need Google,
and first-run setup) walks through all of the below with one button per Google Cloud page, then links accounts with
no address to copy: Google's answer goes to the server itself (`https://<your server>/api/v1/connect/google/callback`)
and the app only waits. It offers two ways:

- **One Google account** (shortest): Google's *Personal mode* page (`console.cloud.google.com/auth/overview/personal`)
  makes the project, the app and the client in one go. Only the account that made it can link; there is no
  unverified-app warning and no 7-day limit. Then one page turns the three APIs on, and the client is pasted (or its
  downloaded JSON file picked).
- **Several accounts** (e.g. personal and work): the steps below, with the app published as External.

It ends with a live check per account (Google takes the token; Gmail, Calendar and Contacts answer with a count) and
says how to fix what does not (a disabled API opens the console page that turns it on). The API: suslik/docs/API.md
"Google setup".

## Google Drive (full access), from the apps

**Add account** requests Gmail, Calendar, Contacts, drafts, events, mail management and full Drive together by default.
Google lets you decline permissions. Only a granted Drive scope turns on the Drive tools.
Use the account controls to remove individual services or add Drive separately later.

**Settings ▸ Connections ▸ Google Drive** (listed once the Google client is saved) ▸ **Allow with Google** opens
Google's page in the browser. It asks for the `drive` scope (full access to every file the account can open; it also
covers the Docs, Sheets and Slides APIs), added to what the account already allows (incremental consent,
`include_granted_scopes`), so mail and calendar keep working. Google answers to the server's own callback, or, when the
client was set up through the secrets panel and only knows the panel's address, to the panel, which hands the answer
on. The server stores the account's new refresh token and sets `GOOGLE_DRIVE_READ_<LABEL>=on`, and google-actions
restarts with both. Picking an account that is not linked yet links it. Accounts allowed when the row was read-only
show "read-only: Allow with Google again for full access" until they do.

With it the assistant finds, reads, creates, edits, renames, moves, shares, trashes and deletes files when the owner
asks in chat (the owner's choice: no operation is held back). **Remove** on that page clears the gate: google-actions
refuses Drive for the account from then on. Google still lists the grant at myaccount.google.com/permissions;
removing it there ends the whole link.

The assistant, when it lacks this access, shows a button to `suslik://settings/ext-google-drive`.

## One-time setup in Google Cloud

1. https://console.cloud.google.com/projectcreate > create a project.
2. https://console.cloud.google.com/flows/enableapi?apiid=gmail.googleapis.com,calendar-json.googleapis.com,people.googleapis.com,drive.googleapis.com,sheets.googleapis.com
   enables **Gmail API**, **Google Calendar API** and **People API** at once.
3. Google Auth Platform (https://console.cloud.google.com/auth/overview) > **Get started**: app name and your
   address, Audience **External**, contact address, agree.
4. Audience (https://console.cloud.google.com/auth/audience) > **Publish app** (status "In production"). In
   "Testing" Google expires every refresh token after 7 days. An unverified app in production shows a warning
   screen ("Google hasn't verified this app": Advanced > Go to … (unsafe)); that is fine for your own use.
5. Clients (https://console.cloud.google.com/auth/clients/create) > **Web application**. Authorised redirect URIs:
   - `http://localhost:8765/` (terminal flow, works in every mode)
   - `https://DOMAIN/secure/secrets/oauth/google/callback` (button in the secrets form; domain mode)
   - `https://SUSLIK_PUBLIC_NAME/api/v1/connect/google/callback` (Link account in the apps)

   Copy the secret or download the JSON now: Google shows the full secret only once.
6. Store the client:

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

`gmail.compose` technically allows sending; the service sends only an existing draft, and only
with `GOOGLE_ACTIONS_SEND=on`.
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
look-alike hosts), the invitation, send and mail switches, the scope sets. **Not proven**:
a real consent round trip, and the export jobs running in the scheduler with the read-only
scopes (only the wider set has run them so far).
