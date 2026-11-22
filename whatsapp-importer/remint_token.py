#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Exchange a browser oauth_token cookie for a durable gpsoauth MASTER token (aas_et/...).

Runs INSIDE the importer container (driven by remint-token.sh). Reads the cookie from stdin so
it never appears in argv or the environment. Writes /wa/tokens/<email>_master.txt (0600, the
filename convention import.sh expects), keeping a timestamped backup of the previous token.

Needed when Google revokes the master token — the importer then fails every run with
"AuthException: Login failed" / BadAuthentication (typically after a password change or a
Google security "sign out of all devices" event). wabdd's own `token` command does the same
exchange but is interactive-only; this is the headless equivalent.
"""
import os
import pathlib
import shutil
import sys
import time

import gpsoauth
from wabdd import gpsoauth_helper
from wabdd.utils import generate_android_uid


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit("usage: remint_token.py <email>   (oauth_token cookie on stdin)")
    email = sys.argv[1]
    cookie = sys.stdin.read().strip()
    if not cookie:
        sys.exit("no oauth_token cookie on stdin")

    # android_id is not bound to the token — wabdd generates a fresh random one per download too
    android_id = generate_android_uid()
    resp = gpsoauth.exchange_token(email, cookie, android_id)
    if "Token" not in resp:
        sys.exit(f"exchange failed: {resp.get('Error', 'no Token in response')} "
                 "(cookie expired? it is single-use and short-lived — grab a fresh one)")
    master = resp["Token"]

    path = pathlib.Path(f"/wa/tokens/{email}_master.txt")
    if path.exists():
        backup = path.with_name(path.name + "." + time.strftime("%Y%m%d-%H%M%S") + ".bak")
        shutil.copy2(path, backup)
        print(f"previous token backed up to tokens/{backup.name}")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(master)
    print(f"master token written to {path}")

    # prove the new token refreshes: mint a short-lived access token exactly like the importer does
    try:
        gpsoauth_helper.get_auth_token(master, android_id)
    except gpsoauth_helper.AuthException as e:
        sys.exit(f"minted token FAILED verification: {e} {e.get_extra()}")
    print("verified: master token successfully refreshes an access token")


if __name__ == "__main__":
    main()
