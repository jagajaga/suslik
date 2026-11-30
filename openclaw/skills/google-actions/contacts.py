# SPDX-License-Identifier: AGPL-3.0-only
"""Google Contacts for the Telegram backup's contact sync (telegram-backup/bin/sync-google-contacts.py).

The backup reaches google-actions over its own network (`contacts`, stack/compose.yml) and there may use these
three operations and nothing else; nobody else may use them (sidecar.handle):

    POST /contacts/list       {account}                      every contact's name and phone numbers
    POST /contacts/create     {account, contacts: [{given, family, phone, telegram}]}   new contacts, at most 200
    POST /contacts/add-phone  {account, resource, phone}     append one number to one existing contact

Add only: nothing is deleted or renamed, and add-phone reads the contact's numbers here and appends, so a caller
cannot drop one. No token or credential ever leaves this service.
"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request

import gactions

PEOPLE = "https://people.googleapis.com/v1/"
MAX_CREATE = 200
RESOURCE = re.compile(r"people/c?[0-9]{1,30}")
PHONE = re.compile(r"\+?[0-9][0-9 ()-]{3,30}")
TEXT = re.compile(r"[^\x00-\x1f\x7f]{0,100}")
USERNAME = re.compile(r"[A-Za-z0-9_]{0,64}")
# a contact the sync may create: field -> (its form, whether it must be given, what it is)
CONTACT = {
    "given": (TEXT, True, "a given name of up to 100 characters"),
    "family": (TEXT, False, "a family name of up to 100 characters"),
    "phone": (PHONE, True, "a phone number"),
    "telegram": (USERNAME, False, "a Telegram username without @"),
}


def _account(payload) -> str:
    if not isinstance(payload, dict):
        gactions.fail("the request body must be a JSON object")
    account = payload.get("account")
    if not isinstance(account, str) or not re.fullmatch(r"[a-z0-9_]{1,40}", account):
        gactions.fail("account must be a label such as 'personal'")
    return account


def _fields(payload, allowed: set[str]) -> None:
    unknown = set(payload) - allowed
    if unknown:
        gactions.fail(f"unknown field(s): {', '.join(sorted(unknown))}")


def people(method: str, path: str, tok: str, params: dict | None = None, body: dict | None = None) -> dict:
    """One People API call. `path` is always built here, never taken from a caller."""
    url = PEOPLE + path + ("?" + urllib.parse.urlencode(params) if params else "")
    req = urllib.request.Request(url, method=method, data=None if body is None else json.dumps(body).encode(),
                                 headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        gactions.fail(f"HTTP {e.code}: {e.read()[:300].decode('utf-8', 'replace')}")
    except (urllib.error.URLError, OSError, json.JSONDecodeError) as e:
        gactions.fail(f"request failed: {e}")
    raise AssertionError  # unreachable


def list_contacts(payload) -> list[dict]:
    account = _account(payload)
    _fields(payload, {"account"})
    tok = gactions.access_token(account)
    out, page = [], None
    while True:
        params = {"personFields": "names,phoneNumbers", "pageSize": "1000"}
        if page:
            params["pageToken"] = page
        res = people("GET", "people/me/connections", tok, params)
        for c in res.get("connections", []):
            out.append({"resource": c.get("resourceName", ""),
                        "name": (c.get("names") or [{}])[0].get("displayName") or "",
                        "phones": [p["value"] for p in c.get("phoneNumbers", []) if p.get("value")]})
        page = res.get("nextPageToken")
        if not page:
            return out


def create_contacts(payload) -> dict:
    account = _account(payload)
    _fields(payload, {"account", "contacts"})
    contacts = payload.get("contacts")
    if not isinstance(contacts, list) or not 0 < len(contacts) <= MAX_CREATE:
        gactions.fail(f"contacts must be a list of 1 to {MAX_CREATE}")
    persons = []
    for c in contacts:
        if not isinstance(c, dict) or set(c) - set(CONTACT):
            gactions.fail(f"each contact has only {', '.join(CONTACT)}")
        values = {key: c.get(key, "") for key in CONTACT}
        for key, (pattern, needed, what) in CONTACT.items():
            value = values[key]
            if not isinstance(value, str) or not pattern.fullmatch(value) or (needed and not value):
                gactions.fail(f"{key} must be {what}")
        given, family, phone, telegram = values.values()
        person = {"names": [{"givenName": given, "familyName": family}],
                  "phoneNumbers": [{"value": phone, "type": "mobile"}]}
        if telegram:
            person["biographies"] = [{"value": "Telegram: @" + telegram, "contentType": "TEXT_PLAIN"}]
        persons.append({"contactPerson": person})
    res = people("POST", "people:batchCreateContacts", gactions.access_token(account),
                 body={"contacts": persons, "readMask": "names"})
    return {"created": len(res.get("createdPeople", []))}


def add_phone(payload) -> dict:
    account = _account(payload)
    _fields(payload, {"account", "resource", "phone"})
    resource, phone = payload.get("resource"), payload.get("phone")
    if not isinstance(resource, str) or not RESOURCE.fullmatch(resource):
        gactions.fail("resource must be a contact's resource name, such as people/c123")
    if not isinstance(phone, str) or not PHONE.fullmatch(phone):
        gactions.fail("phone must be a phone number")
    tok = gactions.access_token(account)
    # the contact's numbers as Google has them now: the new one is appended, none is dropped
    current = people("GET", resource, tok, {"personFields": "phoneNumbers"})
    phones = [p for p in current.get("phoneNumbers", []) if p.get("value")]
    digits = re.sub(r"\D", "", phone)
    if any(re.sub(r"\D", "", p["value"]) == digits for p in phones):
        return {"added": False}
    phones.append({"value": phone, "type": "mobile"})
    people("PATCH", f"{resource}:updateContact", tok, {"updatePersonFields": "phoneNumbers"},
           body={"etag": current.get("etag", ""), "phoneNumbers": phones})
    return {"added": True}


OPERATIONS = {"/contacts/list": list_contacts, "/contacts/create": create_contacts, "/contacts/add-phone": add_phone}
