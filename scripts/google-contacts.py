#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Pull the user's Google Contacts (People API) across ALL linked Google accounts into a
phone→name map, so WhatsApp (and later Telegram) senders can show real names instead of numbers.

Reads GOOGLE_OAUTH_CLIENT_ID/SECRET + every GOOGLE_REFRESH_TOKEN_<LABEL> from secrets.env (the
`contacts` scope was granted at link time). Writes whatsapp-importer/data/google-contacts.json:
  {"by_digits": {"79005550101": "Misha", ...}, "count": N, "accounts": [...]}
Numbers are normalized to digits-only; a last-10-digits key is also stored for country-code-agnostic
fallback matching. Stdlib only. Read-only against Google.

A temporary failure (no network, DNS, timeout, connection or TLS, HTTP 429/5xx; see is_temporary) does not
empty an account's contacts: its last good rows in data/contacts.json are kept, but only while they were
fetched with the very same refresh token (sources[label].account, a hash) and are at most KEEP_DAYS old.
A new, changed or removed token, or any other failure (refused or revoked access, 401/403), drops them at
once. When something was kept, both files say so ("kept") and the run exits EXIT_KEPT, so the scheduler
tells the owner that contacts couldn't be refreshed. With no linked account left, both files are emptied.
"""
import errno
import hashlib
import json
import os
import re
import socket
import ssl
import sys
import time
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
KEEP_DAYS = 7
EXIT_KEPT = 75                                      # EX_TEMPFAIL: the files were written, but not all fresh
# Network errors that Python raises as a plain OSError.
NO_NETWORK = (errno.ENETDOWN, errno.ENETUNREACH, errno.ENETRESET, errno.EHOSTDOWN, errno.EHOSTUNREACH,
              errno.EADDRNOTAVAIL)


def is_temporary(e: object) -> bool:
    """Whether a failed request says nothing about the account's access: no network, DNS, a timeout, a
    connection or TLS failure, HTTP 429 or 5xx. By type, status or errno, never by the error's text.
    Everything else is not, also what cannot be told apart."""
    if isinstance(e, urllib.error.HTTPError):       # first: it is a URLError too
        return e.code == 429 or 500 <= e.code <= 599
    if isinstance(e, urllib.error.URLError):
        e = e.reason
    return (isinstance(e, (socket.gaierror, TimeoutError, ConnectionError, ssl.SSLError))
            or (isinstance(e, OSError) and e.errno in NO_NETWORK))


def account_key(label: str, refresh: str) -> str:
    """Which link a list was fetched with: relinking (maybe another Google account) or unlinking changes it."""
    return hashlib.sha256(f"suslik-contacts-v1\0{label}\0{refresh}".encode()).hexdigest()


def last_good(label: str, key: str, now: float) -> tuple[list[dict], float] | None:
    """(this account's rows, when they were fetched) from the last data/contacts.json, only if they were
    fetched with the same link `key` within KEEP_DAYS; else None."""
    try:
        with open(OUT_PEOPLE, encoding="utf-8") as f:
            old = json.load(f)
        src = old["sources"][label]
        at = float(src["fetched_at"])
        if src["account"] != key or not 0 <= now - at <= KEEP_DAYS * 86400:
            return None
        return [p for p in old["people"] if isinstance(p, dict) and p.get("account") == label
                and isinstance(p.get("name"), str) and p["name"]
                and all(isinstance(p.get(k), list) and all(isinstance(x, str) for x in p[k])
                        for k in ("emails", "phones"))], at
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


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


def person(label: str, p: dict) -> dict | None:
    """One contact as a data/contacts.json row, or None when it has no name."""
    name = next((nm.get("displayName") for nm in p.get("names", []) if nm.get("displayName")), None)
    if not name:
        return None
    return {"id": f"{label}/{p.get('resourceName', '')}", "name": name, "account": label,
            "emails": sorted({(e.get("value") or "").strip().lower() for e in p.get("emailAddresses", [])
                              if e.get("value")}),
            "phones": sorted({d for d in (normalize(ph.get("canonicalForm") or ph.get("value"))
                                          for ph in p.get("phoneNumbers", [])) if len(d) >= 10}),
            "nicknames": sorted({x.get("value") for x in p.get("nicknames", []) if x.get("value")}),
            "other_names": sorted({nm.get("displayName") for nm in p.get("names", [])
                                   if nm.get("displayName") and nm.get("displayName") != name})}


def known_people() -> int:
    """How many people the last sync wrote (0 when there is no readable file yet)."""
    try:
        with open(OUT_PEOPLE, encoding="utf-8") as f:
            people = json.load(f).get("people")
    except (OSError, ValueError, AttributeError):
        return 0
    return len(people) if isinstance(people, list) else 0


def write_json(path: str, content: dict, indent: int | None) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(content, f, ensure_ascii=False, indent=indent)
    os.replace(tmp, path)


def main() -> int:
    sec = read_secrets()
    tokens = {k[len(TOKEN_PREFIX):].lower(): v for k, v in sec.items()
              if k.startswith(TOKEN_PREFIX) and v}
    if not tokens:
        # The last account was unlinked: its contacts must not stay behind.
        write_json(OUT, {"by_digits": {}, "by_last10": {}, "count": 0, "accounts": []}, 2)
        write_json(OUT_PEOPLE, {"by_email": {}, "people": [], "accounts": [], "sources": {}}, None)
        sys.exit("no linked Google accounts (GOOGLE_REFRESH_TOKEN_* in secrets.env); contacts emptied")

    now = time.time()
    by_digits: dict[str, str] = {}
    by_last10: dict[str, str] = {}
    by_email: dict[str, str] = {}
    people_out: list[dict] = []
    sources: dict[str, dict] = {}
    kept: list[dict] = []
    used = []
    temporary = False
    for label, refresh in sorted(tokens.items()):
        key = account_key(label, refresh)
        try:
            found = [(person(label, p), p) for p in fetch_contacts(access_token(sec, refresh))]
            rows = [(r, [normalize(ph.get("canonicalForm") or ph.get("value")) for ph in p.get("phoneNumbers", [])])
                    for r, p in found if r]
            sources[label] = {"account": key, "fetched_at": now}
        except (urllib.error.URLError, OSError, KeyError, json.JSONDecodeError) as e:
            print(f"  ✗ {label}: {type(e).__name__}", file=sys.stderr)
            if not is_temporary(e):
                continue                            # refused or revoked: its contacts go, as before
            temporary = True
            old = last_good(label, key, now)
            if old is None:
                continue
            rows, at = [(r, r["phones"]) for r in old[0]], old[1]
            sources[label] = {"account": key, "fetched_at": at}
            kept.append({"account": label, "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))})
            print(f"  {label}: couldn't refresh; kept {len(rows)} contacts from {kept[-1]['fetched_at']}",
                  file=sys.stderr)
        n = 0
        for r, phones in rows:                     # a kept row has only its numbers of 10 digits or more
            for em in r["emails"]:
                by_email.setdefault(em, r["name"])
            people_out.append(r)
            for digits in phones:
                if len(digits) < 7:
                    continue
                by_digits.setdefault(digits, r["name"])          # first writer wins (stable across runs)
                if len(digits) >= 10:
                    by_last10.setdefault(digits[-10:], r["name"])
                n += 1
        used.append(f"{label}:{n}")
        print(f"  {label}: {len(rows)} contacts, {n} phone entries", file=sys.stderr)

    write_json(OUT, {"by_digits": by_digits, "by_last10": by_last10,
                     "count": len(by_digits), "accounts": used, "kept": kept}, 2)
    print(f"wrote {OUT}: {len(by_digits)} numbers → names ({', '.join(used)})")
    before = known_people()
    write_json(OUT_PEOPLE, {"by_email": by_email, "people": people_out, "accounts": used,
                            "sources": sources, "kept": kept}, None)
    print(f"wrote {OUT_PEOPLE}: {len(people_out)} people, {len(by_email)} emails")
    # the apps' "Sync now" line (scripts/action_outcome.py): the contacts this sync added
    print(f"RESULT {max(0, len(people_out) - before)} contact")
    if temporary:
        print(f"couldn't refresh contacts of {len(kept) or 'some'} account(s) (a temporary error); "
              "the next run tries again", file=sys.stderr)
        return EXIT_KEPT
    return 0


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
        sys.exit(main())
