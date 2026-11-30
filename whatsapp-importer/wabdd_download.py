#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Non-interactive wrapper around `wabdd download`.

wabdd shows an interactive arrow-key picker when an account has >1 WhatsApp backup (multiple
numbers/devices) — which can't run headless. This monkeypatches inquirer.prompt to auto-select
the backup whose label contains WHATSAPP_BACKUP_NAME (a phone-number substring), so the import is
repeatable and scriptable. LIST_ONLY=1 just prints the available backups and exits.

WHATSAPP_APP=business: the number is a WhatsApp Business account. wabdd asks Google for the ordinary
app's (com.whatsapp) backups only; this asks as the Business app (com.whatsapp.w4b) instead. Unproven
against a real Business backup (docs/modules/whatsapp.md).

All real CLI args (--token-file, --output, --decryption-key-file, --exclude, …) pass straight
through to the wrapped `wabdd download` command.
"""
import os
import sys

import gpsoauth
import inquirer
from wabdd.commands.download import download

WANT = os.environ.get("WHATSAPP_BACKUP_NAME", "").strip()
LIST_ONLY = os.environ.get("LIST_ONLY") == "1"
APPS = {"": "com.whatsapp", "business": "com.whatsapp.w4b"}


def ask_as(app: str, perform=None):
    """gpsoauth's auth request, asking for `app`'s backups instead of the ordinary app's. wabdd's
    gpsoauth_helper builds the request inline with app=com.whatsapp; anything else is left alone."""
    perform = perform or gpsoauth._perform_auth_request

    def _perform(data, proxies=None):
        if data.get("app") == APPS[""] and "drive.appdata" in str(data.get("service", "")):
            data = {**data, "app": app}
        return perform(data, proxies)
    return _perform


def _norm_choice(c):
    # inquirer wraps choices in a TaggedValue(label, value); also tolerate raw tuples / scalars
    if hasattr(c, "value"):
        return str(getattr(c, "label", c.value)), c.value
    if isinstance(c, tuple):
        return str(c[0]), c[1]
    return str(c), c


def _auto_select(questions, *a, **k):
    answers = {}
    for q in questions:
        norm = [_norm_choice(c) for c in (getattr(q, "choices", []) or [])]
        print("Available WhatsApp backups:", file=sys.stderr)
        for label, _ in norm:
            print(f"  • {label}", file=sys.stderr)
        if LIST_ONLY:
            sys.exit(0)
        if WANT:
            match = next((v for label, v in norm if WANT in label), None)
            if match is None:
                sys.exit(f"No backup label contains WHATSAPP_BACKUP_NAME={WANT!r}")
            answers[q.name] = match
            print(f"-> auto-selected backup matching {WANT!r}", file=sys.stderr)
        else:
            answers[q.name] = norm[0][1]
            print(f"-> WHATSAPP_BACKUP_NAME unset; picking first: {norm[0][0]}", file=sys.stderr)
    return answers


inquirer.prompt = _auto_select
_app = os.environ.get("WHATSAPP_APP", "").strip()
if _app not in APPS:
    sys.exit(f"WHATSAPP_APP must be empty or business, not {_app!r}")
if _app:
    gpsoauth._perform_auth_request = ask_as(APPS[_app])

if __name__ == "__main__":
    download.main(sys.argv[1:], standalone_mode=False)
