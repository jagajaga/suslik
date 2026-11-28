#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Sign garmin-sync in to the owner's Garmin Connect account, for the apps (Settings ▸ Connections ▸ Garmin,
through scripts/connectors_more.py). Run by the connector, never by hand:

    login.py --state DIR       DIR = the Garmin connector's state directory (MYBOT_STATE_DIR/connectors/garmin/state)

stdin, one JSON line: {"email": ..., "password": ...}; then, only when Garmin emails a code, one more line: the code.
stdout, one JSON line per step: {"state": "code"} (waiting for the emailed code), {"state": "done"} or
{"state": "failed", "message": ...}. The password and the code are never printed.

Only Garmin's saved session is written, to DIR/tokens/ (readable and writable by the connector's sandbox, which
refreshes it). No file holds the email or the password: the caller has them from its own request and seals them in
the connector vault once this says "done" (connectors spec §7).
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


def open_to_sandbox(root: str) -> None:
    """The session as the sandbox's user must find it: it reads it and writes the refreshed one back. state/ is 777
    behind a 700 parent, so the session is 777/666 inside it; nothing is followed through a link."""
    os.chmod(root, 0o777)
    for d, subdirs, files in os.walk(root, followlinks=False):
        for name in subdirs:
            os.chmod(os.path.join(d, name), 0o777)
        for name in files:
            if not os.path.islink(os.path.join(d, name)):
                os.chmod(os.path.join(d, name), 0o666)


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
    final = os.path.join(a.state, "tokens")
    tokens = f"{final}.new"                        # a fresh sign-in: an old session would be taken as is; the old
    shutil.rmtree(tokens, ignore_errors=True)      # one stays until the new one works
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
        shutil.rmtree(tokens, ignore_errors=True)
        say(state="failed", message=failure(e))
        return 1
    try:
        open_to_sandbox(tokens)
        shutil.rmtree(final, ignore_errors=True)
        os.rename(tokens, final)
    except OSError:
        shutil.rmtree(tokens, ignore_errors=True)
        say(state="failed", message="The Garmin session could not be saved; try again")
        return 1
    say(state="done")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
