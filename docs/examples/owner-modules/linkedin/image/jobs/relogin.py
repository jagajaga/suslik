# SPDX-License-Identifier: AGPL-3.0-only
"""Keep the LinkedIn module signed in without asking the owner: the module's jobs (module.json) run this.

    relogin.py check   ask linkedin-mcp for the owner's own profile (read-only). Signed out: ask for a login (the file
                       state/login-wanted, which the `login` job waits for), unless one failed less than 12 hours ago.
                       Right after a login (state/check-now) it says how that went.
    relogin.py login   with linkedin-mcp stopped (the job says stop), run the tool's own --login with the saved
                       credentials typed in (autologin.py), then ask for a check (state/check-now).

The jobs: `check` every 6 hours, `watch` (the same check) within 10 minutes of linkedin-mcp logging an auth failure
or of a login, and `login` when a check asked for one. A verification code or captcha cannot be passed automatically:
the owner is told to sign in by hand (README.md, "Sign in"), and no further automatic attempt is made for 12 hours, so
LinkedIn does not see a loop of failed logins. A line starting `notify: ` reaches the owner on Telegram (the scheduler
sends it). The credentials (secrets/linkedin-cred.json in the module's folder) are mounted only into the login job,
never into the server, and never printed.

Runs in a container of the module's own image: Python's standard library only.
"""
import glob
import json
import os
import subprocess
import sys
import time
import urllib.request

# linkedin-mcp's name on the modules network alone (this job's container is on egress too, where the plain name may
# answer with an address it cannot reach); the Host is the one the server accepts (FASTMCP_HTTP_ALLOWED_HOSTS).
URL = "http://linkedin-mcp.modules:8000/mcp"
HOST = "linkedin-mcp:8000"
TOKEN = "/run/linkedin-token"
STATE = "/module-state"
CRED = "/run/li-secrets/linkedin-cred.json"
PROFILE = os.path.expanduser("~/.linkedin-mcp/profile")
AUTH_MARKERS = ("Session expired", "Authentication failed", "Authentication not found", "--login")
BACKOFF_S = 12 * 3600
LOGIN_TIMEOUT_S = int(os.environ.get("LI_LOGIN_TIMEOUT", "180"))


def probe() -> str:
    """ok | auth | error:<why>, from one read-only call (the owner's own profile)."""
    headers = {"host": HOST, "authorization": "Bearer " + open(TOKEN).read().strip(), "content-type": "application/json",
               "accept": "application/json, text/event-stream"}

    def call(body, sid=None):
        h = dict(headers)
        if sid:
            h["mcp-session-id"] = sid
        r = urllib.request.urlopen(urllib.request.Request(URL, data=json.dumps(body).encode(), headers=h), timeout=240)
        text = r.read().decode()
        for line in text.splitlines():
            if line.startswith("data:"):
                text = line[5:]
        return r.headers.get("mcp-session-id"), text

    try:
        sid, _ = call({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "relogin-probe", "version": "1"}}})
        call({"jsonrpc": "2.0", "method": "notifications/initialized"}, sid)
        _, text = call({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                        "params": {"name": "get_my_profile", "arguments": {}}}, sid)
    except Exception as e:  # network, server down: never a reason to sign in again
        return f"error:{type(e).__name__}"
    if any(m in text for m in AUTH_MARKERS):
        return "auth"
    if "linkedin.com/in/" in text:
        return "ok"
    return "error:unexpected " + text[:120].replace("\n", " ")


def _path(name: str) -> str:
    return os.path.join(STATE, name)


def _read() -> dict:
    try:
        with open(_path("relogin.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save(state: dict) -> None:
    tmp = _path("relogin.json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f)
    os.replace(tmp, _path("relogin.json"))


def _take(name: str) -> dict | None:
    """The marker `name` (its JSON, {} when it has none), removed; None when there is none."""
    try:
        with open(_path(name), encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return None
    os.remove(_path(name))
    try:
        return json.loads(text) if text.strip() else {}
    except ValueError:
        return {}


def check() -> int:
    state, now = _read(), int(time.time())
    after = _take("check-now")
    r = probe()
    state["last_check"] = now
    print(f"check: {r}" + (" (after a login)" if after is not None else ""))
    if r == "ok":
        if after and after.get("saved"):
            print("notify: LinkedIn had signed Suslik out; it signed in again by itself and LinkedIn works again.")
        elif after is not None:
            print("the new login failed but the old session still works")
    elif r == "auth" and after is not None:
        state["last_fail"] = now
        print("notify: LinkedIn signed Suslik out and the automatic sign-in did not work (LinkedIn probably wants a "
              "verification code or captcha). Sign in by hand: the LinkedIn module's README, \"Sign in\".")
    elif r == "auth" and now - int(state.get("last_fail") or 0) < BACKOFF_S:
        print("a login failed less than 12h ago; waiting for the owner")
    elif r == "auth":
        open(_path("login-wanted"), "w").close()
        print("signed out: the login job signs in again")
    _save(state)
    return 0


def login() -> int:
    state, now = _read(), int(time.time())
    _take("login-wanted")
    if not os.access(CRED, os.R_OK):
        state["last_fail"] = now
        _save(state)
        print("notify: LinkedIn signed Suslik out and there are no saved credentials to sign in again. Sign in by "
              "hand: the LinkedIn module's README, \"Sign in\".")
        return 0
    # Chromium's lock names the stopped container, which this one cannot check; it is stale now.
    for lock in glob.glob(os.path.join(PROFILE, "Singleton*")):
        os.remove(lock)
    print("signing in again")
    p = subprocess.run(["linkedin-mcp-entrypoint", "python", "/opt/suslik-module/autologin.py", str(LOGIN_TIMEOUT_S)],
                       capture_output=True, text=True, timeout=LOGIN_TIMEOUT_S + 120)
    lines = ((p.stdout or "") + (p.stderr or "")).splitlines()
    for line in lines[-40:]:
        print(line[:300])
    saved = any("Profile saved" in line for line in lines)
    with open(_path("check-now"), "w", encoding="utf-8") as f:
        json.dump({"saved": saved}, f)
    return 0


if __name__ == "__main__":
    sys.exit({"check": check, "login": login}[sys.argv[1]]())
