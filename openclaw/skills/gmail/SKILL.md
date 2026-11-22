---
name: gmail
description: "Read, search, count, archive and triage the user's Gmail accounts reliably. Use for ANY Gmail access ('how many emails from X', 'what did Y write', 'archive the newsletters', 'unsubscribe') instead of calling Google with curl."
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

```bash
python3 {baseDir}/gmail.py accounts
python3 {baseDir}/gmail.py search  --account <label> --q "from:someone@x.io newer_than:30d" --max 50
python3 {baseDir}/gmail.py count   --account <label> --q "from:someone@x.io"        # exact, pages through all
python3 {baseDir}/gmail.py thread  --account <label> --id <threadId> [--body]       # exact message count + items
python3 {baseDir}/gmail.py get     --account <label> --id <messageId> --body
python3 {baseDir}/gmail.py archive --account <label> --q "category:promotions older_than:30d" --dry-run
python3 {baseDir}/gmail.py archive --account <label> --ids id1,id2
python3 {baseDir}/gmail.py mark-read --account <label> --q "..."
python3 {baseDir}/gmail.py unsubscribe-info --account <label> --id <messageId>
python3 {baseDir}/gmail.py api --account <label> --method GET --path "/gmail/v1/users/me/labels"
```

- `--q` is normal Gmail search syntax. Filter people by address (`from:a@b.c OR to:a@b.c`), not by name text.
- Run `archive`/`mark-read` with `--dry-run` first and tell the user how many messages it would touch.
- `api` is for anything else in the Gmail/Calendar/People APIs (labels, filters, history…). Sending mail
  and permanent deletion are refused by design: write drafts with the `google-actions` skill; "delete" = archive.
- A line starting with `⚠️` is a failure - say so plainly. `must be linked again` means the user has to
  re-link that Google account in the secrets panel; anything else is temporary - do not ask them to re-link.

## When Google access is broken

Use the `self-admin` skill first: `health` / `explain gtoken:<label>`, then `secret.request
GOOGLE_OAUTH_CLIENT_ID` and `secret.request GOOGLE_OAUTH_CLIENT_SECRET` if the OAuth client was
replaced, then `google.relink <label>` for each account. The host sends the user the right
panel links. If self-administration answers `disabled`, tell them the manual way:

Re-linking is done by the user in their own secrets panel (the web page under `/secure/secrets` on
their domain, behind their login): section "Google accounts" → Link, once per account. The panel
exchanges the code on the server and restarts you with the new token (allow ~3 minutes per account).
The OAuth client id and secret are two fields on that same page - if the user created a NEW OAuth
client, they paste both there first (the client must allow the redirect URI shown on the page),
then link every account again. You cannot change these values yourself and must not ask for them
in chat; never send the user to OAuth Playground or ask them to paste refresh tokens or secrets.
