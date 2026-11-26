#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Sign garmin-sync in to the owner's Garmin Connect account, for the apps (Settings ▸ Connections ▸ Garmin,
through scripts/connectors_more.py). Run by the connector, never by hand:

    login.py --state DIR       DIR = where sync.py reads the login (GARMIN_STATE_DIR)

stdin, one JSON line: {"email": ..., "password": ...}; then, only when Garmin emails a code, one more line: the code.
stdout, one JSON line per step: {"state": "code"} (waiting for the emailed code), {"state": "done"} or
{"state": "failed", "message": ...}. The password and the code are never printed. On success the login is kept the way
sync.py reads it: DIR/credentials.json (mode 600: Garmin's saved session expires, and the password signs it in again)
and the session in DIR/tokens/.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import sys


def say(**step) -> None:
    sys.stdout.write(json.dumps(step) + "\n")
    sys.stdout.flush()


def write_private(path: str, data: str) -> None:
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(data)
    os.replace(tmp, path)


def failure(e: Exception) -> str:
    """One sentence for the owner, from the library's exception class only (its text may quote the account)."""
    name = e.__class__.__name__
    if name == "GarminConnectAuthenticationError":
        return "Garmin did not accept this email and password (or the code)"
    if name == "GarminConnectTooManyRequestsError":
        return "Garmin asks to wait before signing in again; try in an hour"
    if name == "GarminConnectConnectionError":
        return "Could not reach Garmin; try again in a few minutes"
    return f"The Garmin sign-in failed ({name})"


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--state", required=True)
    a = p.parse_args(argv)
    logging.disable(logging.CRITICAL)            # the library logs the account name at debug level and up
    try:
        creds = json.loads(sys.stdin.readline())
        email, password = str(creds["email"]), str(creds["password"])
    except (ValueError, KeyError, TypeError):
        say(state="failed", message="bad request")
        return 2
    os.makedirs(a.state, mode=0o700, exist_ok=True)
    tokens = os.path.join(a.state, "tokens")
    shutil.rmtree(tokens, ignore_errors=True)      # always a fresh sign-in: an old session would be taken as is
    os.makedirs(tokens, mode=0o700)

    def ask_code() -> str:
        say(state="code")
        return sys.stdin.readline().strip()

    try:
        from garminconnect import Garmin
        client = Garmin(email=email, password=password, prompt_mfa=ask_code)
        # a fresh tokens directory: the library signs in with the password (and the code) and keeps the session there
        client.login(tokens)
    except Exception as e:  # noqa: BLE001
        say(state="failed", message=failure(e))
        return 1
    write_private(os.path.join(a.state, "credentials.json"), json.dumps({"email": email, "password": password}))
    say(state="done")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
