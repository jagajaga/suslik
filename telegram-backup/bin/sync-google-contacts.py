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
  - config/google.env : switches the sync on; GOOGLE_ACCOUNT=<label> picks the linked Google account
                        (default: the instance's GOOGLE_PRIMARY_ACCOUNT). It holds no credential.
  - <contacts.json>   : output of bin/getcontacts  [{first,last,phone,username}]
Google is reached through the google-actions service (GOOGLE_ACTIONS_URL; its contacts operations,
openclaw/skills/google-actions/contacts.py), which holds the Google link: this container has no Google
credential, and the service only lists contacts, creates them and appends a number.
Usage:
  bin/sync-google-contacts.py <contacts.json> [--dry-run] [--limit N]
"""
import sys, os, re, json, time, urllib.request, urllib.error
from pathlib import Path

sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or str(Path(__file__).resolve().parents[2] / "config"))
import instance_settings as settings  # noqa: E402

# Settings of the older, self-held Google link: no longer read (the service holds the link).
OLD_CREDENTIALS = ("GOOGLE_SECRETS_FILE", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "GOOGLE_REFRESH_TOKEN")

def die(msg, code=1):
    sys.stderr.write(msg + "\n"); sys.exit(code)

def load_env(path):
    """The sync's settings: {"account": label}. Credentials in the file are ignored, with a note."""
    if not os.path.exists(path):
        die(f"google contacts sync: {path} missing -> skipping", 0)
    env = {}
    for line in open(path):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    old = [k for k in OLD_CREDENTIALS if k in env]
    if old:
        sys.stderr.write(f"  google: {', '.join(old)} in {path} is no longer used (google-actions holds the "
                         "Google link); remove the line(s)\n")
    account = (env.get("GOOGLE_ACCOUNT") or settings.get("GOOGLE_PRIMARY_ACCOUNT") or "").lower()
    if not account:
        die(f"google contacts sync: set GOOGLE_ACCOUNT in {path} or GOOGLE_PRIMARY_ACCOUNT in config/instance.env")
    return {"account": account}

def service(op, payload):
    """One contacts operation of the google-actions service; a refusal or an outage stops the sync."""
    base = (os.environ.get("GOOGLE_ACTIONS_URL") or "").rstrip("/")
    if not base:
        die("google contacts sync: GOOGLE_ACTIONS_URL is not set -> skipping", 0)
    req = urllib.request.Request(f"{base}/contacts/{op}", data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=300) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        try:
            msg = json.load(e).get("error")
        except (ValueError, AttributeError):
            msg = None
        raise RuntimeError(f"google-actions /contacts/{op}: {msg or f'HTTP {e.code}'}")
    except (urllib.error.URLError, OSError, ValueError) as e:
        die(f"google contacts sync: google-actions is not reachable ({e.__class__.__name__}); is a Google module "
            "(gmail, calendar) switched on? -> skipping", 0)

def norm_phone(p):
    d = re.sub(r"\D", "", p or "")
    return d[-10:] if len(d) >= 10 else d

def norm_name(name):
    # drop emoji/punctuation, lowercase, collapse spaces; keep word order (conservative)
    n = re.sub(r"[^\w\s]", " ", name or "", flags=re.UNICODE)
    return " ".join(n.lower().split())

def fetch_existing(account):
    phone_keys, by_name = set(), {}
    for c in service("list", {"account": account}):
        for v in c.get("phones", []):
            k = norm_phone(v)
            if k: phone_keys.add(k)
        nkey = norm_name(c.get("name") or "")
        if nkey:
            by_name.setdefault(nkey, []).append({"resource": c["resource"]})
    return phone_keys, by_name

def make_person(c):
    name = ((c.get("first") or "") + " " + (c.get("last") or "")).strip()
    given = c.get("first") or name or (("@" + c["username"]) if c.get("username") else (c.get("phone") or ""))
    return {"given": given, "family": c.get("last") or "", "phone": c.get("phone") or "",
            "telegram": c.get("username") or ""}, (name or given)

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

    account = env["account"]
    try:
        phone_keys, by_name = fetch_existing(account)
    except RuntimeError as e:
        die(f"google contacts sync: {e}")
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
            to_update.append((matches[0]["resource"], c.get("phone"), label))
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
        for _, _, label in to_update[:12]:
            sys.stderr.write(f"    ~ append new number to existing: {label}\n")
        sys.stderr.write("  DRY RUN -> nothing changed\n")
        return

    created = 0
    for i in range(0, len(to_create), 200):
        chunk = to_create[i:i+200]
        try:
            created += service("create", {"account": account, "contacts": [p for _, p in chunk]}).get("created", 0)
        except RuntimeError as e:
            sys.stderr.write(f"    create failed for {len(chunk)} contact(s): {e}\n")
        time.sleep(1)
    updated = 0
    for rn, phone, label in to_update:
        try:
            if service("add-phone", {"account": account, "resource": rn, "phone": phone}).get("added"):
                updated += 1
        except RuntimeError as e:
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
