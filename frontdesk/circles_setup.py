# SPDX-License-Identifier: AGPL-3.0-only
"""The way the app's genesis bundle reaches the login waiting in the terminal, on an installation without suslik-connect
(an experimental instance: stack/optional/suslik/EXPERIMENTAL_OF_DATA_DIR.yml). `./install module login circles` starts
it for one set-up and stops it at the end (scripts/installer.py).

It serves suslik-connect's two requests and nothing else, GET and POST /v1/logins/circles, by the same code
(genesis.app_get, genesis.app_post), to the gateway's own bearer. It checks no bundle and writes no anchor: the
terminal's login does both. It sees the open session (enrol/, read-only) and the place for the app's bundle (enrol-in/);
with no session open every bundle is refused. Never the app path (trust on first use): that needs suslik-connect.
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


def router(circles: str) -> H.Router:
    def answer(call, *args):
        try:
            return 200, call(circles, TERMINAL, *args)
        except G.GenesisError as e:
            raise H.HttpError(e.status, e.code, str(e), **e.extra) from None
    r = H.Router()
    r.add("GET", PATH, lambda q: answer(G.app_get))
    r.add("POST", PATH, lambda q: answer(G.app_post, q["body"]))
    return r


def main(life_s: float = LIFE_S) -> None:
    host, port = H.own_listen(SETTINGS, "SETUP_LISTEN")
    srv = H.serve(router(H.setting(SETTINGS, "CIRCLES_DIR")), host, port,
                  H.read_bearer(H.setting_file(SETTINGS, "gateway_bearer")), "circles-setup")
    H._log("circles-setup: listening")
    threading.Event().wait(life_s)
    srv.shutdown()


if __name__ == "__main__":
    if sys.argv[1:] == ["--check"]:
        sys.exit(H.check_listener(*H.own_listen(SETTINGS, "SETUP_LISTEN")))
    main()
