#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""One-time Google OAuth -> refresh token for the Contacts sync.

Run this LOCALLY (a machine with a browser), NOT on the headless server.
Prerequisite: a Google Cloud project with the People API enabled and an OAuth client of
type 'Desktop app' (download its client_secret JSON).

  python3 google-auth.py /path/to/client_secret_XXXX.json

It opens your browser, you approve 'See, edit, download… your contacts', and it prints the
three lines to paste into the server's config/google.env (chmod 600). Stdlib only.
"""
import sys, json, webbrowser, urllib.parse, urllib.request, http.server, secrets

SCOPE = "https://www.googleapis.com/auth/contacts"
AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN = "https://oauth2.googleapis.com/token"

def main():
    if len(sys.argv) < 2:
        sys.exit("usage: google-auth.py <client_secret.json>")
    cfg = json.load(open(sys.argv[1]))
    cfg = cfg.get("installed") or cfg.get("web") or cfg
    cid, csec = cfg["client_id"], cfg["client_secret"]

    got = {}
    state = secrets.token_urlsafe(16)

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            p = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            got.update(code=p.get("code", [None])[0], state=p.get("state", [None])[0])
            self.send_response(200); self.end_headers()
            self.wfile.write(b"Authorized. Close this tab and return to the terminal.")
        def log_message(self, *a): pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    redirect = f"http://localhost:{srv.server_address[1]}/"
    url = AUTH + "?" + urllib.parse.urlencode({
        "client_id": cid, "redirect_uri": redirect, "response_type": "code",
        "scope": SCOPE, "access_type": "offline", "prompt": "consent", "state": state,
    })
    print("Opening browser to authorize. If it doesn't open, paste this URL:\n\n" + url + "\n")
    webbrowser.open(url)
    srv.handle_request()
    if not got.get("code") or got.get("state") != state:
        sys.exit("auth failed (no code / state mismatch)")

    data = urllib.parse.urlencode({
        "code": got["code"], "client_id": cid, "client_secret": csec,
        "redirect_uri": redirect, "grant_type": "authorization_code",
    }).encode()
    res = json.loads(urllib.request.urlopen(urllib.request.Request(TOKEN, data=data), timeout=60).read())
    rt = res.get("refresh_token")
    if not rt:
        sys.exit(f"no refresh_token returned (re-run; ensure prompt=consent): {res}")
    print("\n=== SUCCESS — put these 3 lines in the server's config/google.env (chmod 600) ===\n")
    print(f"GOOGLE_CLIENT_ID={cid}")
    print(f"GOOGLE_CLIENT_SECRET={csec}")
    print(f"GOOGLE_REFRESH_TOKEN={rt}")

if __name__ == "__main__":
    main()
