#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Link a Google account from a terminal: no domain, no browser on this machine.

    scripts/google-link.py --account personal                 read-only: mail, calendar, contacts
    scripts/google-link.py --account work --only calendar     fewer scopes
    scripts/google-link.py --account personal --actions       also lets the assistant create
                                                              calendar events and mail drafts
    scripts/google-link.py --account personal --triage        also lets it archive, label and
                                                              mark mail read (gmail.modify)
    scripts/google-link.py --list                             labels linked so far (no values)

It prints a Google address. Open it in a browser anywhere, approve, and the browser lands on
http://localhost:8765/?code=... — a page that does not load, which is expected. Copy that
address from the address bar and paste it here. The refresh token is written to secrets.env
as GOOGLE_REFRESH_TOKEN_<LABEL> (never printed) and the account is added to GMAIL_ACCOUNTS.

Before the first run, once (docs/modules/google.md has the click path):
  1. Google Cloud console: a project; enable the Gmail, Calendar and People APIs.
  2. OAuth consent screen: External, then PUBLISH to production. In "testing" Google
     expires every refresh token after 7 days.
  3. Credentials: an OAuth client of type "Web application" with the redirect URI
     http://localhost:8765/  (for domain mode add https://DOMAIN/secure/secrets/oauth/google/callback).
  4. ./install secret GOOGLE_OAUTH_CLIENT_ID  and  ./install secret GOOGLE_OAUTH_CLIENT_SECRET

With a domain (AUTH_MODE=domain) you can instead press "Connect Google account" in the
secrets form; that flow asks for the full scope set the form was written for.
Stdlib only.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import secrets as pysecrets
import sys
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or os.path.join(ROOT, "config"))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import instance_settings as settings  # noqa: E402

AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN = "https://oauth2.googleapis.com/token"
REDIRECT = "http://localhost:8765/"
G = "https://www.googleapis.com/auth/"
# The least each part needs. The exporters only read; the assistant's two verbs only add.
READ_SCOPES = {"gmail": [G + "gmail.readonly"], "calendar": [G + "calendar.readonly"],
               "contacts": [G + "contacts.readonly"]}
ACTION_SCOPES = {"gmail": [G + "gmail.compose"], "calendar": [G + "calendar.events"]}
# Full access to his Google Drive for the assistant (google-actions' drive verbs: read, create, edit, move, share,
# delete), asked on its own and added to what the account already allows (incremental consent): Settings ▸ Connections
# ▸ Google Drive. The one `drive` scope covers the Drive, Docs, Sheets and Slides APIs on every file he can open.
DRIVE_SCOPES = {"full": G + "drive"}
# what earlier grants of the Drive row asked: read-only (an upgrade asks DRIVE_SCOPES again)
DRIVE_READ_SCOPES = (G + "drive.readonly", G + "spreadsheets.readonly")
SECRETS_ENV = os.path.join(ROOT, "secrets.env")
INSTANCE_ENV = os.path.join(ROOT, "config", "instance.env")


def scopes_for(only: list[str], actions: bool, triage: bool = False) -> list[str]:
    parts = only or list(READ_SCOPES)
    unknown = set(parts) - set(READ_SCOPES)
    if unknown:
        raise SystemExit(f"google-link: unknown part(s) {', '.join(sorted(unknown))}; choose from gmail, calendar, contacts")
    out = ["openid", "email"]
    for part in parts:
        out += READ_SCOPES[part]
        if actions:
            out += ACTION_SCOPES.get(part, [])
    if triage and "gmail" in parts:
        # Google has no narrower scope for "remove a label": this one also allows sending.
        # The gmail skill and the Google service refuse the send calls.
        out.append(G + "gmail.modify")
    return out


def consent_url(client_id: str, scopes: list[str], state: str, challenge: str, hint: str = "",
                redirect: str = REDIRECT, incremental: bool = False) -> str:
    """incremental: Google keeps what the account allowed before and adds these, so the new refresh token covers
    both (include_granted_scopes)."""
    params = {"client_id": client_id, "redirect_uri": redirect, "response_type": "code",
              "scope": " ".join(scopes), "access_type": "offline", "prompt": "consent",
              "state": state, "code_challenge": challenge, "code_challenge_method": "S256"}
    if incremental:
        params["include_granted_scopes"] = "true"
    if hint:
        params["login_hint"] = hint
    return AUTH + "?" + urllib.parse.urlencode(params)


def code_from(pasted: str, state: str) -> str:
    """The authorisation code out of the pasted address; refuses an answer to another request."""
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(pasted.strip()).query)
    if "error" in query:
        raise SystemExit(f"google-link: Google answered: {query['error'][0]}")
    if query.get("state", [""])[0] != state:
        raise SystemExit("google-link: that address belongs to a different attempt; start again")
    code = query.get("code", [""])[0]
    if not code:
        raise SystemExit("google-link: no code in that address; paste the whole address bar")
    return code


def add_account(accounts: str, label: str, address: str) -> str:
    pairs = [p.strip() for p in accounts.split(",") if p.strip()]
    pairs = [p for p in pairs if p.split("=")[0].strip() != label]
    return ",".join(pairs + [f"{label}={address}"])


def exchange(client_id: str, client_secret: str, code: str, verifier: str, redirect: str = REDIRECT) -> dict:
    body = urllib.parse.urlencode({"code": code, "client_id": client_id, "client_secret": client_secret,
                                   "redirect_uri": redirect, "grant_type": "authorization_code",
                                   "code_verifier": verifier}).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(TOKEN, data=body), timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        try:
            detail = json.load(e).get("error_description") or ""
        except ValueError:
            detail = ""
        raise SystemExit(f"google-link: Google refused the code (HTTP {e.code}) {detail}".rstrip())
    except (urllib.error.URLError, OSError) as e:
        raise SystemExit(f"google-link: cannot reach Google ({e.__class__.__name__})")


def email_of(id_token: str) -> str:
    try:
        payload = id_token.split(".")[1]
        return str(json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))).get("email") or "")
    except (IndexError, ValueError):
        return ""


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--account", help="a short label for this account: personal, work, ...")
    ap.add_argument("--only", default="", help="comma-separated: gmail, calendar, contacts (default: all three)")
    ap.add_argument("--actions", action="store_true", help="also allow creating events and drafts")
    ap.add_argument("--triage", action="store_true", help="also allow archiving and marking mail read")
    ap.add_argument("--list", action="store_true")
    args = ap.parse_args()
    import installer                                    # the settings-file helpers
    have = installer.parse_env(installer.read_file(SECRETS_ENV))
    if args.list:
        labels = sorted(k[len("GOOGLE_REFRESH_TOKEN_"):].lower() for k, v in have.items()
                        if k.startswith("GOOGLE_REFRESH_TOKEN_") and v)
        print("linked: " + (", ".join(labels) or "none"))
        return 0
    if not args.account or not re.fullmatch(r"[a-z][a-z0-9_]{0,30}", args.account):
        raise SystemExit("google-link: --account needs a label of lower-case letters, e.g. --account personal")
    client_id, client_secret = have.get("GOOGLE_OAUTH_CLIENT_ID", ""), have.get("GOOGLE_OAUTH_CLIENT_SECRET", "")
    if not client_id or not client_secret:
        raise SystemExit("google-link: set the OAuth client first:\n  ./install secret GOOGLE_OAUTH_CLIENT_ID\n"
                         "  ./install secret GOOGLE_OAUTH_CLIENT_SECRET\n(docs/modules/google.md says where they come from)")
    scopes = scopes_for([p.strip() for p in args.only.split(",") if p.strip()], args.actions, args.triage)
    state, verifier = pysecrets.token_urlsafe(16), pysecrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    print("1) Open this address in a browser and approve:\n")
    print("   " + consent_url(client_id, scopes, state, challenge))
    print("\n   Asking for: " + ", ".join(s.rsplit("/", 1)[-1] for s in scopes[2:]))
    print(f"\n2) The browser then tries to open {REDIRECT}?code=... and fails to load. That is expected.")
    pasted = input("3) Paste the full address from the address bar here: ")
    tokens = exchange(client_id, client_secret, code_from(pasted, state), verifier)
    refresh = tokens.get("refresh_token")
    if not refresh:
        raise SystemExit("google-link: Google sent no refresh token. Remove the app's access at "
                         "https://myaccount.google.com/permissions and try again")
    address = email_of(tokens.get("id_token", ""))
    installer.set_secrets({f"GOOGLE_REFRESH_TOKEN_{args.account.upper()}": refresh})
    updates = {"GMAIL_ACCOUNTS": add_account(settings.get("GMAIL_ACCOUNTS"), args.account, address or args.account)}
    if not settings.get("GOOGLE_PRIMARY_ACCOUNT"):
        updates["GOOGLE_PRIMARY_ACCOUNT"] = args.account
    if address and address not in settings.get_list("OWNER_EMAILS"):
        updates["OWNER_EMAILS"] = ",".join(settings.get_list("OWNER_EMAILS") + [address])
    installer.set_settings(updates)
    print(f"\nLinked '{args.account}'" + (f" ({address})" if address else "") + ". Applying...")
    os.execv("/bin/bash", ["bash", os.path.join(ROOT, "scripts", "sync-secrets.sh")])


if __name__ == "__main__":
    sys.exit(main())
