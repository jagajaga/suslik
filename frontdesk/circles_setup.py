# SPDX-License-Identifier: AGPL-3.0-only
"""The way the app's genesis bundle reaches this server on an installation without suslik-connect (an experimental
instance: stack/optional/suslik/EXPERIMENTAL_OF_DATA_DIR.yml), as two services of one code, on the same address.

It serves suslik-connect's two requests and nothing else, GET and POST /v1/logins/circles, by the same code
(genesis.app_get, genesis.app_post), to the gateway's own bearer.

- **circles-setup, the terminal path.** `./install module login circles` starts it for one set-up and stops it at the
  end (scripts/installer.py). It sees the open session (enrol/, read-only) and the place for the app's bundle
  (enrol-in/); it checks no bundle and writes no anchor: the terminal's login does both. With no session open every
  bundle is refused, and it ends by itself (LIFE_S). It never takes the app path.
- **circles-enrol, the app path** (`--app`; CIRCLES_ENROL=app, which only the installer on the host writes:
  genesis.app_path). The front desk's start (scripts/experimental.py front-desk) starts it while circles is not set up,
  and the login in the terminal stops it while it runs and starts it again after, if circles is still not set up. It
  hands out the first-use secret (enrol-app/), checks the app's bundle and writes anchor/ once, as suslik-connect does
  elsewhere, and ends as soon as anchor/ holds a genesis, whoever wrote it. Set up already, or without the setting, it
  serves nothing at all. `./install set CIRCLES_ENROL=...` removes it and starts it again only for app (installer
  app_path_follows); `--reset-approvers` writes terminal and removes it.
"""
from __future__ import annotations

import sys
import threading

import fdhttp as H
import genesis as G

SETTINGS = {
    "env": {
        "CIRCLES_DIR": {"required": False, "default": "/circles", "about": "the circles directory"},
        "SETUP_LISTEN": {"required": True, "default": None, "about": "the gateway's listener, on `desk` (host:port)"},
        "CIRCLES_ENROL": {"required": False, "default": "", "about": "circles-enrol only: `app`, else it serves nothing"},
    },
    "files": {
        "gateway_bearer": {"under": "CIRCLES_DIR", "path": "keys/suslik-gateway-circles-setup/bearer", "when": "SETUP_LISTEN",
                           "about": "what the gateway presents on SETUP_LISTEN"},
    },
}
PATH = "/v1/logins/circles"
TERMINAL = "terminal"          # genesis.py's origin of a server with a shell: never one of genesis.APP_ORIGINS
# It ends by itself, should the login that started it be gone: the code's 15 minutes, then the owner's time to compare
# the two numbers (genesis.WRITE_AGE_MS).
LIFE_S = G.SESSION_TTL_S + G.WRITE_AGE_MS // 1000 + 60
LOOK_S = 2.0                   # the app path: how often it looks whether anchor/ holds a genesis


def router(circles: str, enrol: str = "") -> H.Router:
    def answer(call, *args):
        try:
            return 200, call(circles, TERMINAL, *args, enrol=enrol)
        except G.GenesisError as e:
            raise H.HttpError(e.status, e.code, str(e), **e.extra) from None
    r = H.Router()
    r.add("GET", PATH, lambda q: answer(G.app_get, None))
    r.add("POST", PATH, lambda q: answer(G.app_post, q["body"], None))
    return r


def main(life_s: float = LIFE_S, look_s: float = LOOK_S, app: bool = False) -> None:
    circles = H.setting(SETTINGS, "CIRCLES_DIR")
    enrol = H.setting(SETTINGS, "CIRCLES_ENROL") if app else ""
    if app and (not G.app_path(TERMINAL, enrol) or G.anchored(circles)):
        H._log("circles-enrol: nothing to serve (circles is set up, or CIRCLES_ENROL is not app)")
        return
    host, port = H.own_listen(SETTINGS, "SETUP_LISTEN")
    srv = H.serve(router(circles, enrol), host, port,
                  H.read_bearer(H.setting_file(SETTINGS, "gateway_bearer")), "circles-enrol" if app else "circles-setup")
    H._log("circles-enrol: listening (the app path)" if app else "circles-setup: listening")
    wait = threading.Event().wait
    if app:                    # until anchor/ holds a genesis, then the app's next look, which hears `done`
        while not G.anchored(circles):
            wait(look_s)
        wait(look_s)
    else:                      # the login's life
        wait(life_s)
    srv.shutdown()


if __name__ == "__main__":
    if sys.argv[1:] == ["--check"]:
        sys.exit(H.check_listener(*H.own_listen(SETTINGS, "SETUP_LISTEN")))
    main(app=sys.argv[1:] == ["--app"])
