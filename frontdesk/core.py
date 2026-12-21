# SPDX-License-Identifier: AGPL-3.0-only
"""desk-core's entry point (docs/CIRCLES.md §4): `python3 -m core` in the front-desk image; `python3 -m core --check`
is its health check (exit 0 when its listeners answer; it starts nothing).

What it reads is SETTINGS, below, and nothing else: the stack's compose is checked against that table. A listener is
this container's own interface address and port; unset, a wildcard address or no host stops it.
"""
from __future__ import annotations

import importlib
import sys
import threading
import time

import core_routes as R
import core_sched as S
import fdhttp as H
from core_desk import DAY_MS, Desk, NoReading

SETTINGS = {
    "env": {
        "CIRCLES_DIR": {"required": False, "default": "/circles", "about": "the circles directory"},
        "DESK_LISTEN": {"required": True, "default": None, "about": "the gateway's listener, on `desk` (host:port)"},
        "DESK_GATE_LISTEN": {"required": False, "default": None,
                             "about": "desk-gate's listener, on `desk-core` (host:port); unset: none"},
        "DESK_LLM_URL": {"required": False, "default": None, "about": "desk-llm, on `desk-llm`; unset: no parser"},
        "ASKER_HOST": {"required": False, "default": "",
                       "about": "the asker host (the passkeys' RP ID); unset: invites are refused"},
        "ASK_TTL_DAYS": {"required": False, "default": "7", "about": "how long an ask lives"},
        "AUDIT_DAYS": {"required": False, "default": "365", "about": "how long the audit keeps told days"},
        "AUTO_ANSWERS": {"required": False, "default": None,
                         "about": "`on`: automatic answers can be switched on. Never set in a deployment until the "
                                  "sender signs the daily summary and the apps check it: only tests set it"},
        "FRONTDESK_PEERS": {"required": False, "default": None, "about": "the peers module to mount (`peers`); empty: none"},
        "FEDERATION_URL": {"required": False, "default": None,
                           "about": "federation's local interface, on `desk`; needed with FRONTDESK_PEERS"},
    },
    "files": {
        "gateway_bearer": {"under": "CIRCLES_DIR", "path": "keys/suslik-gateway-desk-core/bearer", "when": "DESK_LISTEN",
                           "about": "what the gateway presents on DESK_LISTEN"},
        "gate_bearer": {"under": "CIRCLES_DIR", "path": "keys/desk-gate-desk-core/bearer", "when": "DESK_GATE_LISTEN",
                        "about": "what desk-gate presents on DESK_GATE_LISTEN"},
        "llm_bearer": {"under": "CIRCLES_DIR", "path": "keys/desk-core-desk-llm/bearer", "when": "DESK_LLM_URL",
                       "about": "what desk-core presents to desk-llm"},
        "federation_bearer": {"under": "CIRCLES_DIR", "path": "keys/federation-local/bearer", "when": "FRONTDESK_PEERS",
                              "about": "what the peers module presents to federation"},
    },
}


def llm_client(url: str, bearer: str):
    def call(ask: dict, signature: dict):
        status, out = H.call(url.rstrip("/") + "/v1/parse", "POST", {"text_obj": ask, "signature": signature},
                             bearer=bearer, timeout=60)
        if status != 200:
            # a refusal of this very ask (served already, its proof) is final; its asker suspended or the logs not
            # readable just now, a limit, a fault or a key is not
            raise NoReading(f"desk-llm answered {status}", final=status in (400, 403, 409, 413) and
                            out.get("code") not in ("asker", "chains"))
        return out
    return call


DRAFT_WAIT_S = 75                  # the proxy's one draft call (llmproxy.DRAFT_TIMEOUT_S) ends before this


def drafter_client(url: str, bearer: str):
    """desk-llm's /v1/draft: the signed ask and the rows read for it. A refusal of this very ask (its drafts used up,
    these facts drafted already, its proof) is final; the provider's 503 (the subscription paused, too slow) is not."""
    def call(ask: dict, signature: dict, rows: list, manifest, hisdays, parse=None):
        status, out = H.call(url.rstrip("/") + "/v1/draft", "POST",
                             {"text_obj": ask, "signature": signature, "rows": rows, "manifest": manifest,
                              "hisdays": hisdays, "parse": parse}, bearer=bearer, timeout=DRAFT_WAIT_S)
        if status != 200:
            raise NoReading(f"desk-llm answered {status}", final=status in (400, 403, 409, 413) and
                            out.get("code") not in ("asker", "chains"))
        return out
    return call


def worker(desk: Desk, stop: threading.Event) -> None:
    last_tick = 0.0
    while not stop.is_set():
        try:
            if desk.has_genesis():
                desk.process_pending()
                if time.time() - last_tick > 30:
                    S.tick(desk)
                    desk.publish_heads()                     # also after records the peers module appended
                    last_tick = time.time()
        except Exception as e:                                       # never the message: it may hold data
            H._log(f"desk-core worker: {type(e).__name__}")
        with desk._wake:
            desk._wake.wait(timeout=5)


def reader(desk: Desk, stop: threading.Event) -> None:
    """Questions whose reading failed on the way, one at a time, beside the worker, and then each question's written
    draft (Desk.suggest_again): waiting for the model holds up neither the clock, nor a card, nor anybody's lock."""
    while not stop.is_set():
        try:
            if desk.has_genesis() and (desk.read_again() or desk.suggest_again()):
                continue
        except Exception as e:                                       # never the message: it may hold data
            H._log(f"desk-core reader: {type(e).__name__}")
        stop.wait(10)


def listeners() -> list:
    """(name, host, port, bearer file) of each listener SETTINGS turns on; a missing or wildcard address stops here."""
    out = [("desk", *H.own_listen(SETTINGS, "DESK_LISTEN"), H.setting_file(SETTINGS, "gateway_bearer"))]
    if H.setting(SETTINGS, "DESK_GATE_LISTEN"):
        out.append(("desk-core", *H.own_listen(SETTINGS, "DESK_GATE_LISTEN"), H.setting_file(SETTINGS, "gate_bearer")))
    return out


def check() -> int:
    """`--check`: every listener answers, or 1. Opens no database and starts no server."""
    return max(H.check_listener(host, port) for _, host, port, _ in listeners())


def main() -> None:
    lst = listeners()                                  # before anything else: a bad address never half-starts
    s = lambda n: H.setting(SETTINGS, n)               # noqa: E731
    llm = llm_client(s("DESK_LLM_URL"), H.read_bearer(H.setting_file(SETTINGS, "llm_bearer"))) \
        if s("DESK_LLM_URL") else None
    drafter = drafter_client(s("DESK_LLM_URL"), H.read_bearer(H.setting_file(SETTINGS, "llm_bearer"))) \
        if s("DESK_LLM_URL") else None
    desk = Desk(s("CIRCLES_DIR"), host=s("ASKER_HOST"), llm=llm, drafter=drafter,
                ttl_ms=int(s("ASK_TTL_DAYS")) * DAY_MS,
                audit_days=int(s("AUDIT_DAYS")), auto_answers=s("AUTO_ANSWERS") == "on")
    owner = R.owner_router(desk)
    if s("FRONTDESK_PEERS"):
        peers = importlib.import_module(s("FRONTDESK_PEERS"))
        path = H.setting_file(SETTINGS, "federation_bearer")
        # read when first needed, again until it is there: without it connected Susliks are down, never the front desk
        peers.connect(s("FEDERATION_URL") or "", lambda: H.read_bearer(path))
        R.mount_peers(owner, desk, peers)
    for name, host, port, bearer in lst:
        H.serve(owner if name == "desk" else R.gate_router(desk), host, port, H.read_bearer(bearer), name)
    stop = threading.Event()
    H._log("desk-core: listening")
    threading.Thread(target=reader, args=(desk, stop), name="reader", daemon=True).start()
    worker(desk, stop)


if __name__ == "__main__":
    if sys.argv[1:] == ["--check"]:
        sys.exit(check())
    main()
