#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Daily Google-token health check — DMs the owner via the bot if any linked refresh token is
EXPIRED/REVOKED. Tries a real token refresh per account; alerts only on a hard failure
(invalid_grant), never on transient network errors. One alert per expiry (a stamp prevents daily
spam; cleared when the token works again, so a re-expiry re-alerts). Stdlib only.
"""
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SECRETS = os.path.join(ROOT, "secrets.env")
ACCOUNTS = os.path.join(ROOT, "secrets-panel", "data", "google-accounts.json")
NOTIFY = os.path.join(ROOT, "scripts", "notify-telegram.sh")
MON = os.path.join(ROOT, ".monitor")
TOKEN_URL = "https://oauth2.googleapis.com/token"
PREFIX = "GOOGLE_REFRESH_TOKEN_"
sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config"))
import instance_settings as settings  # noqa: E402  (docs/PACKAGING.md)
PANEL_URL = f"https://{settings.get('DOMAIN')}/secure/secrets"


def read_secrets() -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        with open(SECRETS, encoding="utf-8") as f:
            for line in f.read().split("\n"):
                m = re.match(r"^([A-Z][A-Z0-9_]*)=(.*)$", line)
                if m:
                    out[m.group(1)] = m.group(2)
    except FileNotFoundError:
        sys.exit("secrets.env not found")
    return out


def emails() -> dict[str, str]:
    try:
        with open(ACCOUNTS, encoding="utf-8") as f:
            return {k: v.get("email", "") for k, v in json.load(f).items()}
    except (OSError, json.JSONDecodeError):
        return {}


def check(cid: str, csec: str, refresh: str) -> str:
    """'ok' | 'expired' | 'transient'."""
    body = urllib.parse.urlencode({
        "grant_type": "refresh_token", "refresh_token": refresh,
        "client_id": cid, "client_secret": csec}).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(TOKEN_URL, data=body), timeout=30) as r:
            return "ok" if json.load(r).get("access_token") else "transient"
    except urllib.error.HTTPError as e:
        detail = e.read()[:300].decode("utf-8", "replace")
        # 400 invalid_grant = refresh token revoked/expired (a hard, actionable failure)
        return "expired" if (e.code == 400 and "invalid_grant" in detail) else "transient"
    except (urllib.error.URLError, OSError, json.JSONDecodeError):
        return "transient"


def notify(msg: str) -> None:
    try:
        subprocess.run([NOTIFY, msg], cwd=ROOT, check=False, timeout=30)
    except (subprocess.TimeoutExpired, OSError) as e:
        print(f"notify failed: {e}", file=sys.stderr)


def main() -> None:
    os.makedirs(MON, exist_ok=True)
    sec = read_secrets()
    cid, csec = sec.get("GOOGLE_OAUTH_CLIENT_ID", ""), sec.get("GOOGLE_OAUTH_CLIENT_SECRET", "")
    if not cid or not csec:
        sys.exit("GOOGLE_OAUTH_CLIENT_ID/SECRET not set")
    em = emails()
    for key, refresh in sec.items():
        if not key.startswith(PREFIX) or not refresh:
            continue
        label = key[len(PREFIX):].lower()
        stamp = os.path.join(MON, f"gtoken-expired-{label}")
        state = check(cid, csec, refresh)
        who = f"{label}" + (f" ({em[label]})" if em.get(label) else "")
        print(f"{label}: {state}")
        if state == "expired" and not os.path.exists(stamp):
            notify(f"⚠️ Google token EXPIRED — account «{who}». Calendar export and event/draft "
                   f"creation will fail for it. Re-link: {PANEL_URL}")
            open(stamp, "w").close()
        elif state == "ok" and os.path.exists(stamp):
            os.remove(stamp)                     # recovered -> allow a fresh alert if it expires again
            notify(f"✅ Google token restored — account «{who}».")


if __name__ == "__main__":
    main()
