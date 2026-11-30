#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Sync Telegram contacts -> Google Contacts. SAFE / non-destructive:
  - number already in Google      -> skip
  - person already in Google      -> APPEND the new number to that contact
                                     (keeps existing numbers + name; only the phone list
                                      grows, via updatePersonFields=phoneNumbers)
  - person not in Google          -> create a new contact
  - same name on >1 contact       -> create new (never risk editing the wrong person)
It NEVER deletes a number, never changes a name, never removes any other field.

Inputs:
  - config/google.env : GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, GOOGLE_REFRESH_TOKEN, or GOOGLE_SECRETS_FILE
                        (a file beside it with the bot's Google link) and GOOGLE_ACCOUNT
  - <contacts.json>   : output of bin/getcontacts  [{first,last,phone,username}]
Usage:
  bin/sync-google-contacts.py <contacts.json> [--dry-run] [--limit N]
"""
import sys, os, re, json, time, urllib.request, urllib.parse, urllib.error
from pathlib import Path

sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or str(Path(__file__).resolve().parents[2] / "config"))
import instance_settings as settings  # noqa: E402

TOKEN_URL = "https://oauth2.googleapis.com/token"
CONNECTIONS_URL = "https://people.googleapis.com/v1/people/me/connections"
BATCH_CREATE_URL = "https://people.googleapis.com/v1/people:batchCreateContacts"

def die(msg, code=1):
    sys.stderr.write(msg + "\n"); sys.exit(code)

def load_env(path):
    if not os.path.exists(path):
        die(f"google contacts sync: {path} missing -> skipping (set up Google OAuth first)", 0)
    env = {}
    for line in open(path):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    # Or a file with the bot's Google link (GOOGLE_OAUTH_CLIENT_ID/_SECRET, GOOGLE_REFRESH_TOKEN_<LABEL>):
    #   GOOGLE_SECRETS_FILE=google-link.env  GOOGLE_ACCOUNT=<label>
    # A relative name is beside google.env, in the data home's config/: the one place the backup's container
    # sees on every layout (the hardened stack mounts neither <PROJECT_ROOT>/secrets.env nor state/secrets).
    # (GOOGLE_ACCOUNT defaults to the instance's GOOGLE_PRIMARY_ACCOUNT)
    if env.get("GOOGLE_SECRETS_FILE"):
        secrets_file = os.path.join(os.path.dirname(os.path.abspath(path)), env["GOOGLE_SECRETS_FILE"])
        if not os.path.isfile(secrets_file):
            die(f"google contacts sync: GOOGLE_SECRETS_FILE in {path} names {secrets_file}, which this container "
                f"cannot read -> skipping. Put the file in {os.path.dirname(os.path.abspath(path))} and name it "
                "there (a relative name is enough).", 0)
        shared = {}
        for line in open(secrets_file):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                shared[k.strip()] = v.strip().strip('"').strip("'")
        acct = (env.get("GOOGLE_ACCOUNT") or settings.get("GOOGLE_PRIMARY_ACCOUNT")).upper()
        if not acct:
            die(f"google contacts sync: set GOOGLE_ACCOUNT in {path} or GOOGLE_PRIMARY_ACCOUNT in config/instance.env")
        env["GOOGLE_CLIENT_ID"] = shared.get("GOOGLE_OAUTH_CLIENT_ID", "")
        env["GOOGLE_CLIENT_SECRET"] = shared.get("GOOGLE_OAUTH_CLIENT_SECRET", "")
        env["GOOGLE_REFRESH_TOKEN"] = shared.get(f"GOOGLE_REFRESH_TOKEN_{acct}", "")
    for k in ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "GOOGLE_REFRESH_TOKEN"):
        if not env.get(k):
            die(f"google contacts sync: {k} not set in {path}")
    return env

def http_json(url, data=None, headers=None, method=None):
    h = {"Accept": "application/json"}
    if headers: h.update(headers)
    body = None
    if data is not None:
        if isinstance(data, dict) and h.get("Content-Type") == "application/x-www-form-urlencoded":
            body = urllib.parse.urlencode(data).encode()
        else:
            body = json.dumps(data).encode(); h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=h, method=method or ("POST" if body else "GET"))
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HTTP {e.code}: {e.read().decode('utf-8','replace')[:300]}")

def access_token(env):
    res = http_json(TOKEN_URL, data={
        "client_id": env["GOOGLE_CLIENT_ID"], "client_secret": env["GOOGLE_CLIENT_SECRET"],
        "refresh_token": env["GOOGLE_REFRESH_TOKEN"], "grant_type": "refresh_token",
    }, headers={"Content-Type": "application/x-www-form-urlencoded"})
    if "access_token" not in res:
        die(f"google contacts sync: token refresh failed: {res}")
    return res["access_token"]

def norm_phone(p):
    d = re.sub(r"\D", "", p or "")
    return d[-10:] if len(d) >= 10 else d

def norm_name(name):
    # drop emoji/punctuation, lowercase, collapse spaces; keep word order (conservative)
    n = re.sub(r"[^\w\s]", " ", name or "", flags=re.UNICODE)
    return " ".join(n.lower().split())

def fetch_existing(tok):
    phone_keys, by_name, page = set(), {}, None
    while True:
        q = {"personFields": "names,phoneNumbers", "pageSize": "1000"}
        if page: q["pageToken"] = page
        res = http_json(CONNECTIONS_URL + "?" + urllib.parse.urlencode(q),
                        headers={"Authorization": "Bearer " + tok})
        for c in res.get("connections", []):
            phones = []
            for ph in c.get("phoneNumbers", []):
                v = ph.get("value")
                if not v: continue
                phones.append({"value": v, "type": ph.get("type", "mobile")})
                k = norm_phone(v)
                if k: phone_keys.add(k)
            nm = (c.get("names") or [{}])[0].get("displayName") or ""
            nkey = norm_name(nm)
            if nkey:
                by_name.setdefault(nkey, []).append(
                    {"resourceName": c["resourceName"], "etag": c.get("etag", ""), "phones": phones})
        page = res.get("nextPageToken")
        if not page: break
    return phone_keys, by_name

def make_person(c):
    name = ((c.get("first") or "") + " " + (c.get("last") or "")).strip()
    given = c.get("first") or name or (("@" + c["username"]) if c.get("username") else (c.get("phone") or ""))
    p = {"names": [{"givenName": given, "familyName": c.get("last") or ""}],
         "phoneNumbers": [{"value": c.get("phone"), "type": "mobile"}]}
    if c.get("username"):
        p["biographies"] = [{"value": "Telegram: @" + c["username"], "contentType": "TEXT_PLAIN"}]
    return p, (name or given)

def main():
    args = sys.argv[1:]
    dry = "--dry-run" in args
    limit = int(args[args.index("--limit") + 1]) if "--limit" in args else 0
    contacts_path = next((a for a in args if a.endswith(".json")), None)
    if not contacts_path or not os.path.exists(contacts_path):
        die("usage: sync-google-contacts.py <contacts.json> [--dry-run] [--limit N]")

    root = settings.get("TELEGRAM_BACKUP_DIR")   # the data home (config/ lives there)
    if not root:
        die("google contacts sync: TELEGRAM_BACKUP_DIR is not set (config/instance.env)")
    env = load_env(os.path.join(root, "config", "google.env"))
    tg = json.load(open(contacts_path))

    tok = access_token(env)
    phone_keys, by_name = fetch_existing(tok)
    sys.stderr.write(f"  google: {len(phone_keys)} numbers across existing contacts\n")

    seen = set(phone_keys)
    to_create, to_update, ambiguous = [], [], 0
    for c in tg:
        k = norm_phone(c.get("phone"))
        if not k or k in seen:
            continue
        seen.add(k)
        person, label = make_person(c)
        matches = by_name.get(norm_name(label))
        if matches and len(matches) == 1:
            ex = matches[0]
            ex["phones"] = ex["phones"] + [{"value": c.get("phone"), "type": "mobile"}]
            to_update.append((ex["resourceName"], ex["etag"], ex["phones"], label))
        else:
            if matches and len(matches) > 1:
                ambiguous += 1
            to_create.append((label, person))
        if limit and (len(to_create) + len(to_update)) >= limit:
            break

    skipped = len(tg) - len(to_create) - len(to_update)
    amb = f", {ambiguous} ambiguous-name -> created new" if ambiguous else ""
    sys.stderr.write(f"  telegram: {len(tg)} contacts -> create {len(to_create)} new, "
                     f"append number to {len(to_update)} existing, skip {skipped} unchanged{amb}\n")

    if dry:
        for label, _ in to_create[:12]:
            sys.stderr.write(f"    + new contact: {label}\n")
        for _, _, _, label in to_update[:12]:
            sys.stderr.write(f"    ~ append new number to existing: {label}\n")
        sys.stderr.write("  DRY RUN -> nothing changed\n")
        return

    created = 0
    for i in range(0, len(to_create), 200):
        chunk = to_create[i:i+200]
        res = http_json(BATCH_CREATE_URL,
                        data={"contacts": [{"contactPerson": p} for _, p in chunk], "readMask": "names"},
                        headers={"Authorization": "Bearer " + tok})
        created += len(res.get("createdPeople", []))
        time.sleep(1)
    updated = 0
    for rn, et, phones, label in to_update:
        url = f"https://people.googleapis.com/v1/{rn}:updateContact?updatePersonFields=phoneNumbers"
        try:
            http_json(url, data={"etag": et, "phoneNumbers": phones},
                      headers={"Authorization": "Bearer " + tok}, method="PATCH")
            updated += 1
        except Exception as e:
            sys.stderr.write(f"    append failed for {label}: {e}\n")
        time.sleep(0.3)
    sys.stderr.write(f"  DONE: created {created} new, appended number to {updated} existing, "
                     f"skipped {skipped} unchanged\n")
    try:  # stats for the control bot's /status summary
        json.dump({"created": created, "appended": updated, "skipped": skipped,
                   "total": len(tg), "ts": time.time()},
                  open(os.path.join(root, "config", "contacts-stats.json"), "w"))
    except Exception:
        pass

if __name__ == "__main__":
    main()
