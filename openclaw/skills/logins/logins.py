#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Logins and payments go through the host's self-administration service, like every other
request: this runs that skill's client (`../self-admin/selfadmin.py`) with the same arguments.

    logins.py logins.sites [--site example.com]
    logins.py login https://www.example.com [--account 'j***e'] --reason "..."
    logins.py purchase.confirm --origin ... --selector ... --button-text ... --what ... --amount ... --currency ... --reason "..."
    logins.py site.logout https://www.example.com
    logins.py result <id>
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ALLOWED = {"logins.sites", "login", "purchase.confirm", "site.logout", "result"}

if len(sys.argv) < 2 or sys.argv[1] not in ALLOWED:
    print(__doc__)
    sys.exit(2)
for client in (os.path.join(HERE, "..", "self-admin", "selfadmin.py"), os.path.join(HERE, "selfadmin.py")):
    if os.path.isfile(client):
        os.execv(sys.executable, [sys.executable, client, *sys.argv[1:]])
print('{"state": "client_error", "ok": false, "message": "the self-admin skill is not installed; tell the owner"}')
sys.exit(2)
