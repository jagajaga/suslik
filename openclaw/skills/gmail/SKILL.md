---
name: gmail
description: "Read, search, count, archive and triage mail, and read the calendar, across ALL the user's linked Google accounts at once. Use for ANY Gmail or Google Calendar read ('how many emails from X', 'what did Y write', 'what's on my calendar', 'archive the newsletters', 'unsubscribe') instead of calling Google with curl."
user-invocable: true
metadata:
  {
    "openclaw":
      {
        "requires": { "bins": ["python3"] }
      }
  }
---

# gmail

**Always use this script for Gmail. Never build `curl` calls to `oauth2.googleapis.com` or put
`GOOGLE_OAUTH_CLIENT_SECRET` / refresh tokens in a command** - that is what caused the intermittent
`invalid_client` errors (secrets are masked in what you see, so the mask got sent). The script reads
the credentials itself, refreshes and caches the token, retries, and backs off on Gmail's rate limit.

**Every linked Google account is the default** (owner, 2026-11-27: "emails calendars all Google must be
from all Google connected accounts"). Leave `--account` out unless the user names one account; never pick
one yourself and never list labels by hand (the set changes when he links another). Results are merged:
mail newest first, events by start, each item tagged with its `account` (`accounts` when the same mail or
event reached several). Say which account something came from when it matters.

```bash
python3 {baseDir}/gmail.py accounts                                   # labels of every linked account
python3 {baseDir}/gmail.py search  --q "from:someone@x.io newer_than:30d" --max 50
python3 {baseDir}/gmail.py count   --q "from:someone@x.io"            # exact, all accounts + by_account
python3 {baseDir}/gmail.py thread  --id <threadId> [--body]           # found in whichever account has it
python3 {baseDir}/gmail.py get     --id <messageId> --body
python3 {baseDir}/gmail.py calendar [--from 2026-11-28] [--to 2026-11-30] [--tz Europe/Madrid] [--q "text"]
                                     # every calendar of every account; default: now .. 7 days ahead
python3 {baseDir}/gmail.py archive --q "category:promotions older_than:30d" --dry-run
python3 {baseDir}/gmail.py archive --ids id1,id2
python3 {baseDir}/gmail.py mark-read --q "..."
python3 {baseDir}/gmail.py unsubscribe-info --id <messageId>
python3 {baseDir}/gmail.py api --account <label> --method GET --path "/gmail/v1/users/me/labels"
```

- `--account <label>` (or `a,b`) narrows any command to those accounts; `api` without it runs a GET on
  every account (`{label: answer}`); anything but GET needs one `--account`.
- `calendar`: a bare date is that whole day in `--tz` (pass the zone where the user is now; default UTC);
  ISO times with an offset are taken as given; with `--tz` each timed event also has `local` (its start
  in that zone). Declined invitations have `self_response: "declined"`.
- A `⚠️ account <label>: …` line on stderr means that one account failed; the others still answered —
  say so, don't present partial results as complete.

- `--q` is normal Gmail search syntax. Filter people by address (`from:a@b.c OR to:a@b.c`), not by name text.
- Run `archive`/`mark-read` with `--dry-run` first and tell the user how many messages it would touch.
- `api` is for anything else in the Gmail/Calendar/People APIs (labels, filters, history…). It does not
  send mail or delete for good ("delete" = archive). Drafts **and sending** are the `google-actions` skill:
  `gactions.py send --account <label> --draft-id <id>` sends a draft when `gactions.py can-send` says
  `canSend: true`. That this tool cannot send never means you cannot: check `can-send` before saying so.
- A line starting with `⚠️` is a failure - say so plainly. `must be linked again` means the user has to
  link that Google account again in the Suslik app (below); anything else is temporary - do not ask them to re-link.

## When Google access is broken or missing

Everything about Google access is done by the user **in the Suslik app**. Never send them to the
server, a web panel, a terminal or a code change, and never say an access "needs the host".

- **Link an account again** (`must be linked again`, `invalid_grant`): Settings ▸ Connections ▸
  Google ▸ the account ▸ **Link it again** ([open it](suslik://settings/google-setup)). Google asks
  them to approve; you are restarted with the new token within a few minutes.
- **A new OAuth client** (`the Google OAuth client changed`): the same Google page walks them
  through saving the new client, then linking each account again.
- **An access the account lacks** (Gmail, Calendar, Contacts, drafts and events): the same page,
  **Link it again** with that part ticked. **Google Drive** (full access): Settings ▸ Connections ▸
  Google Drive ▸ Allow with Google ([open it](suslik://settings/ext-google-drive)).
- To see what is wrong first, the `self-admin` skill's `health` / `explain gtoken:<label>` helps.

Say what is missing in one sentence and show a `suslik_card` with a link button to that page
(`{"kind": "buttons", "title": "Link your Google account again?", "options": [{"label": "Open Google",
"style": "primary", "url": "suslik://settings/google-setup"}, {"label": "Done"}]}`); when they tap
Done, try again. Where cards can't be shown, give the place in words and the link. You
cannot change these values yourself and must not ask for them in chat; never send the user to
OAuth Playground or ask them to paste refresh tokens or secrets.
