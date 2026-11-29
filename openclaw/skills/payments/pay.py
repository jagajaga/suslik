#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Payments go through the host's self-administration service like every other request: this
runs that skill's client (`../self-admin/selfadmin.py`) with the same arguments.

    pay.py pay.status
    pay.py pay.summary --origin https://shop.example --merchant ... --items ... --delivery ... --amount 79.00 --currency EUR [--button-text "Pay now"]
    pay.py pay.fill PAY-XXXX       (types the card and pays; on a page with no card fields, presses the named button)
    pay.py pay.check PAY-XXXX
    pay.py pay.settings [--per-payment 200] [--monthly 400] [--enabled on|off]
    pay.py result <id>
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ALLOWED = {"pay.status", "pay.summary", "pay.fill", "pay.check", "pay.settings", "result"}

if len(sys.argv) < 2 or sys.argv[1] not in ALLOWED:
    print(__doc__)
    sys.exit(2)
for client in (os.path.join(HERE, "..", "self-admin", "selfadmin.py"), os.path.join(HERE, "selfadmin.py")):
    if os.path.isfile(client):
        os.execv(sys.executable, [sys.executable, client, *sys.argv[1:]])
print('{"state": "client_error", "ok": false, "message": "the self-admin skill is not installed; tell the owner"}')
sys.exit(2)
