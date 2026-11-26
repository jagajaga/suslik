#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Pull the user's Google Contacts (People API) across ALL linked Google accounts into a
phone→name map, so WhatsApp (and later Telegram) senders can show real names instead of numbers.

Reads GOOGLE_OAUTH_CLIENT_ID/SECRET + every GOOGLE_REFRESH_TOKEN_<LABEL> from secrets.env (the
`contacts` scope was granted at link time). Writes whatsapp-importer/data/google-contacts.json:
  {"by_digits": {"79005550101": "Misha", ...}, "count": N, "accounts": [...]}
Numbers are normalized to digits-only; a last-10-digits key is also stored for country-code-agnostic
fallback matching. Stdlib only. Read-only against Google.
"""
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SECRETS = os.path.join(ROOT, "secrets.env")
OUT = os.path.join(ROOT, "whatsapp-importer", "data", "google-contacts.json")
# Names by email and a people list (names, nicknames, emails) for meeting-sync's speaker suggestions.
OUT_PEOPLE = os.path.join(ROOT, "data", "contacts.json")
TOKEN_URL = "https://oauth2.googleapis.com/token"
CONNECTIONS = "https://people.googleapis.com/v1/people/me/connections"
TOKEN_PREFIX = "GOOGLE_REFRESH_TOKEN_"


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


def normalize(phone: str) -> str:
    return re.sub(r"\D", "", phone or "")


def access_token(sec: dict, refresh: str) -> str:
    body = urllib.parse.urlencode({
        "grant_type": "refresh_token", "refresh_token": refresh,
        "client_id": sec.get("GOOGLE_OAUTH_CLIENT_ID", ""),
        "client_secret": sec.get("GOOGLE_OAUTH_CLIENT_SECRET", "")}).encode()
    with urllib.request.urlopen(urllib.request.Request(TOKEN_URL, data=body), timeout=30) as r:
        return str(json.load(r)["access_token"])


def fetch_contacts(tok: str) -> list[dict]:
    people, page = [], None
    while True:
        q = {"personFields": "names,nicknames,phoneNumbers,emailAddresses", "pageSize": 1000,
             **({"pageToken": page} if page else {})}
        req = urllib.request.Request(f"{CONNECTIONS}?{urllib.parse.urlencode(q)}",
                                     headers={"Authorization": f"Bearer {tok}"})
        with urllib.request.urlopen(req, timeout=60) as r:
            resp = json.load(r)
        people += resp.get("connections", [])
        page = resp.get("nextPageToken")
        if not page:
            return people


def main() -> None:
    sec = read_secrets()
    tokens = {k[len(TOKEN_PREFIX):].lower(): v for k, v in sec.items()
              if k.startswith(TOKEN_PREFIX) and v}
    if not tokens:
        sys.exit("no linked Google accounts (GOOGLE_REFRESH_TOKEN_* in secrets.env)")

    by_digits: dict[str, str] = {}
    by_last10: dict[str, str] = {}
    by_email: dict[str, str] = {}
    people_out: list[dict] = []
    used = []
    for label, refresh in sorted(tokens.items()):
        try:
            people = fetch_contacts(access_token(sec, refresh))
        except (urllib.error.URLError, OSError, KeyError, json.JSONDecodeError) as e:
            print(f"  ✗ {label}: {e}", file=sys.stderr)
            continue
        n = 0
        for p in people:
            name = next((nm.get("displayName") for nm in p.get("names", []) if nm.get("displayName")), None)
            if not name:
                continue
            emails = sorted({(e.get("value") or "").strip().lower() for e in p.get("emailAddresses", []) if e.get("value")})
            for em in emails:
                by_email.setdefault(em, name)
            people_out.append({"id": f"{label}/{p.get('resourceName', '')}", "name": name, "account": label, "emails": emails,
                               "phones": sorted({d for d in (normalize(ph.get("canonicalForm") or ph.get("value"))
                                                             for ph in p.get("phoneNumbers", [])) if len(d) >= 10}),
                               "nicknames": sorted({x.get("value") for x in p.get("nicknames", []) if x.get("value")}),
                               "other_names": sorted({nm.get("displayName") for nm in p.get("names", [])
                                                      if nm.get("displayName") and nm.get("displayName") != name})})
            for ph in p.get("phoneNumbers", []):
                digits = normalize(ph.get("canonicalForm") or ph.get("value"))
                if len(digits) < 7:
                    continue
                by_digits.setdefault(digits, name)          # first writer wins (stable across runs)
                if len(digits) >= 10:
                    by_last10.setdefault(digits[-10:], name)
                n += 1
        used.append(f"{label}:{n}")
        print(f"  {label}: {len(people)} contacts, {n} phone entries", file=sys.stderr)

    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    tmp = OUT + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"by_digits": by_digits, "by_last10": by_last10,
                   "count": len(by_digits), "accounts": used}, f, ensure_ascii=False, indent=2)
    os.replace(tmp, OUT)
    print(f"wrote {OUT}: {len(by_digits)} numbers → names ({', '.join(used)})")
    os.makedirs(os.path.dirname(OUT_PEOPLE), exist_ok=True)
    tmp = OUT_PEOPLE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"by_email": by_email, "people": people_out, "accounts": used}, f, ensure_ascii=False)
    os.replace(tmp, OUT_PEOPLE)
    print(f"wrote {OUT_PEOPLE}: {len(people_out)} people, {len(by_email)} emails")


def _paused_in_app(source: str) -> bool:
    """The owner paused this sync in the apps (Memory ▸ contacts; scripts/sources.py)."""
    try:
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "."))
        import sources
        ok, why = sources.allowed("backup", source)
    except Exception:  # noqa: BLE001 - a broken settings file is no reason to stop
        return False
    if not ok:
        print(f"skipped: {why}")
    return not ok


if __name__ == "__main__":
    if not _paused_in_app("contacts"):
        main()
