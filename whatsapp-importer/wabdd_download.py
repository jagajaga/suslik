#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Non-interactive wrapper around `wabdd download`.

Filter Drive's listing to the exact phone before wabdd handles it. When only one backup is
complete, wabdd skips its picker and downloads that backup even if it belongs to another phone.
LIST_ONLY=1 prints backup names and exits without downloading any files.

WHATSAPP_APP=business: the number is a WhatsApp Business account. wabdd asks Google for the ordinary
app's (com.whatsapp) backups only; this asks as the Business app (com.whatsapp.w4b) instead. Unproven
against a real Business backup (docs/modules/whatsapp.md).

All real CLI args (--token-file, --output, --decryption-key-file, --exclude, …) pass straight
through to the wrapped `wabdd download` command.
"""
import os
import sys

import gpsoauth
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


def for_phone(get_backups):
    def selected(*args, **kwargs):
        backups = list(get_backups(*args, **kwargs))
        if WANT:
            backups = [b for b in backups if b["name"].rsplit("/", 1)[-1] == WANT]
        if LIST_ONLY:
            for backup in backups:
                print(backup["name"])
            sys.exit(0)
        if WANT:
            if len(backups) != 1:
                sys.exit("Expected one matching WhatsApp backup")
            if "activeTransactionId" in backups[0]:
                sys.exit(f"Backup {backups[0]['name']} is still uploading, skipping")
        return backups

    return selected


_app = os.environ.get("WHATSAPP_APP", "").strip()
if _app not in APPS:
    sys.exit(f"WHATSAPP_APP must be empty or business, not {_app!r}")
if _app:
    gpsoauth._perform_auth_request = ask_as(APPS[_app])

if __name__ == "__main__":
    from wabdd.commands.download import WaBackup

    WaBackup.get_backups = for_phone(WaBackup.get_backups)
    download.main(sys.argv[1:], standalone_mode=False)
