#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Headless Google OAuth -> refresh token for the Contacts sync, fully over SSH.

No browser on the server needed. Run it on the server; it prints a URL you open in
YOUR browser, you approve, then paste the redirected localhost URL back here. It writes
the new GOOGLE_REFRESH_TOKEN into config/google.env (chmod 600). Stdlib only.

  python3 telegram-backup/bin/google-auth-headless.py
"""
import json, os, sys, urllib.error, urllib.parse, urllib.request
from pathlib import Path

sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or str(Path(__file__).resolve().parents[2] / "config"))
import instance_settings as settings  # noqa: E402

SCOPE = "https://www.googleapis.com/auth/contacts"
AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN = "https://oauth2.googleapis.com/token"
REDIRECT = "http://localhost:8765/"   # loopback; nothing needs to listen — you copy the code

ROOT = settings.get("TELEGRAM_BACKUP_DIR")   # the data home (config/ lives there)
if not ROOT:
    sys.exit("google-auth-headless: TELEGRAM_BACKUP_DIR is not set (config/instance.env)")
ENVF = os.path.join(ROOT, "config", "google.env")

def load_env():
    env = {}
    for line in open(ENVF):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k] = v
    return env

def main():
    env = load_env()
    cid, csec = env["GOOGLE_CLIENT_ID"], env["GOOGLE_CLIENT_SECRET"]

    url = AUTH + "?" + urllib.parse.urlencode({
        "client_id": cid, "redirect_uri": REDIRECT, "response_type": "code",
        "scope": SCOPE, "access_type": "offline", "prompt": "consent",
    })
    print("\n1) Open this URL in YOUR browser (Mac), sign in, and approve 'see/edit your contacts':\n")
    print(url + "\n")
    print("2) Your browser will then try to load  http://localhost:8765/?code=...  and show")
    print("   'site can't be reached' — THAT IS EXPECTED. Copy the FULL address-bar URL.\n")
    resp = input("3) Paste that URL (or just the code) here: ").strip()

    if "code=" in resp:
        q = urllib.parse.urlparse(resp).query or resp
        code = urllib.parse.parse_qs(q).get("code", [None])[0]
        if not code:
            code = resp.split("code=", 1)[1].split("&")[0]
    else:
        code = resp
    code = urllib.parse.unquote(code)

    data = urllib.parse.urlencode({
        "code": code, "client_id": cid, "client_secret": csec,
        "redirect_uri": REDIRECT, "grant_type": "authorization_code",
    }).encode()
    try:
        res = json.loads(urllib.request.urlopen(urllib.request.Request(TOKEN, data=data), timeout=60).read())
    except urllib.error.HTTPError as e:
        raise SystemExit("token exchange failed: HTTP %s: %s" % (e.code, e.read().decode("utf-8", "replace")[:300]))
    rt = res.get("refresh_token")
    if not rt:
        raise SystemExit("no refresh_token returned (re-run; the consent screen must show, prompt=consent): " + json.dumps(res))

    lines, seen = [], False
    for line in open(ENVF):
        if line.startswith("GOOGLE_REFRESH_TOKEN="):
            lines.append("GOOGLE_REFRESH_TOKEN=" + rt + "\n"); seen = True
        else:
            lines.append(line)
    if not seen:
        lines.append("GOOGLE_REFRESH_TOKEN=" + rt + "\n")
    open(ENVF, "w").writelines(lines)
    os.chmod(ENVF, 0o600)
    print("\n✅ SUCCESS — config/google.env updated (chmod 600).")
    print("   Test it now:  python3 bin/sync-google-contacts.py")

if __name__ == "__main__":
    main()
