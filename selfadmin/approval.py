# SPDX-License-Identifier: AGPL-3.0-only
"""The approval gate: who may say yes, and how this process knows it was them.

A request that changes anything runs only after the owner approves it. The approval is checked
here, in the host-side service, and never by the assistant or by the gateway:

  * the owner opens the approval page of the web panel (behind their login) and types the
    current 6-digit code from their authenticator app;
  * the panel, which holds no secret, stages {request, decision, code};
  * this module checks the code against a secret that lives only in the state directory, which
    no container of the assistant mounts.

So a decision file is only a claim. Whoever can write one - the panel, or a process that
reached the panel around its login - still needs a code that only the owner's phone and this
host can compute. Each code is accepted once. Five wrong codes in a row stop approvals
altogether until the owner resets them from the host's shell: guessing gets a handful of
tries per reset, not a handful per quarter of an hour.

`SELFADMIN_APPROVAL=session` trusts the panel's login instead of asking for a code. It is
refused on the older layout, where the assistant's container shares a network with the panel.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets as pysecrets
import struct
import time
import urllib.parse

from . import store

STEP = 30
WINDOW = 1                 # codes of the previous and the next step are accepted (clock skew)
MAX_FAILS = 5              # wrong codes in a row, counted until a right one or a reset


def totp(secret_b32: str, counter: int) -> str:
    key = base64.b32decode(secret_b32.upper() + "=" * (-len(secret_b32) % 8))
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    off = digest[-1] & 0x0F
    return f"{(struct.unpack('>I', digest[off:off + 4])[0] & 0x7FFFFFFF) % 1_000_000:06d}"


def secret_path() -> str:
    return store.spath("approval.secret")


def enrolled() -> bool:
    return bool(_secret())


def _secret() -> str:
    try:
        with open(secret_path(), encoding="ascii") as f:
            return f.read().strip()
    except OSError:
        return ""


def enroll(label: str, issuer: str = "self-admin", force: bool = False) -> str:
    """Create the approval secret and return the path of a mode-600 file holding the otpauth
    address to add to an authenticator app. The secret itself is never printed."""
    import os
    store.ensure_dirs()
    if enrolled() and not force:
        raise RuntimeError("already enrolled; use --force to replace the secret (old codes stop working)")
    secret = base64.b32encode(pysecrets.token_bytes(20)).decode("ascii").rstrip("=")
    for path, text in ((secret_path(), secret + "\n"),
                       (store.spath("enroll.txt"),
                        "Add this to your authenticator app, then delete this file:\n\n"
                        f"otpauth://totp/{urllib.parse.quote(issuer)}:{urllib.parse.quote(label)}"
                        f"?secret={secret}&issuer={urllib.parse.quote(issuer)}&digits=6&period={STEP}\n\n"
                        f"Manual entry: key {secret}, time-based, 6 digits, 30 seconds.\n")):
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="ascii") as f:
            f.write(text)
    store.save_json(store.spath("approval-state.json"), {"last": 0, "fails": 0})
    return store.spath("enroll.txt")


def _state() -> dict:
    st = store.load_json(store.spath("approval-state.json"), {})
    fails = st.get("fails", 0)
    return {"last": int(st.get("last", 0)), "fails": int(fails) if isinstance(fails, int) else 0}


def blocked() -> bool:
    """True after MAX_FAILS wrong codes in a row; only reset() ends it."""
    return _state()["fails"] >= MAX_FAILS


def reset() -> None:
    """The owner, from the host's shell: codes are accepted again."""
    st = _state()
    st["fails"] = 0
    store.save_json(store.spath("approval-state.json"), st)


def mode() -> str:
    """totp, or session where the layout allows it."""
    if store.cfg("SELFADMIN_APPROVAL", "totp") == "session" and store.cfg("STACK_LAYOUT", "legacy") == "hardened":
        return "session"
    return "totp"


def verify(code, now: float | None = None) -> tuple[bool, str]:
    """(True, how) when `code` proves the owner, else (False, why). Constant-time compare, each
    time step accepted once, blocked after repeated failures."""
    now = time.time() if now is None else now
    path = store.spath("approval-state.json")
    st = _state()
    if st["fails"] >= MAX_FAILS:
        return False, "approvals are blocked after wrong codes; run `scripts/selfadmin unlock` on the host"
    if mode() == "session":
        return True, "session"
    secret = _secret()
    if not secret:
        return False, "no approval secret is enrolled on the host"
    code = str(code or "").strip().replace(" ", "")
    current = int(now // STEP)
    ok = False
    if len(code) == 6 and code.isdigit():
        # newest step first: a code two adjacent steps share (a few times a year) is then spent for both, not
        # accepted once for the older step and again for the newer one
        for counter in range(current + WINDOW, current - WINDOW - 1, -1):
            good = hmac.compare_digest(totp(secret, counter), code)
            if good and counter > st["last"]:
                st["last"] = counter
                ok = True
                break
    if ok:
        st["fails"] = 0
        store.save_json(path, st)
        return True, "totp"
    st["fails"] += 1
    store.save_json(path, st)
    if st["fails"] >= MAX_FAILS:
        return False, "wrong code; approvals are now blocked until `scripts/selfadmin unlock` on the host"
    return False, "wrong or already used code"


# ----------------------------------------------------------------------------- standing grants

def grants() -> list[dict]:
    return store.load_json(store.spath("grants.json"), [])


def find_grant(kind: str) -> dict | None:
    for g in grants():
        if g.get("kind") == kind:
            return g
    return None


def add_grant(kind: str, by: str, request_id: str) -> dict:
    items = [g for g in grants() if g.get("kind") != kind]
    g = {"id": pysecrets.token_hex(4), "kind": kind, "created": int(time.time()), "by": by,
         "request": request_id, "uses": 0}
    store.save_json(store.spath("grants.json"), items + [g])
    return g


def use_grant(gid: str) -> None:
    items = grants()
    for g in items:
        if g.get("id") == gid:
            g["uses"] = int(g.get("uses", 0)) + 1
    store.save_json(store.spath("grants.json"), items)


def revoke_grant(gid: str) -> bool:
    items = grants()
    left = [g for g in items if g.get("id") != gid]
    store.save_json(store.spath("grants.json"), left)
    return len(left) != len(items)


def expires_in(at: float, now: float | None = None) -> str:
    """'Expires in 30 minutes': how long a request waits, never a clock time (the server's zone is not his)."""
    left = max(0, int(at - (time.time() if now is None else now)))
    if left < 60:
        return "Expires in less than a minute"
    mins = round(left / 60)
    if mins < 90:
        return f"Expires in {mins} minute{'' if mins == 1 else 's'}"
    hours = round(left / 3600)
    return f"Expires in {hours} hours"
