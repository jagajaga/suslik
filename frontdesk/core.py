# SPDX-License-Identifier: AGPL-3.0-only
"""desk-core's entry point (docs/CIRCLES.md §4): `python3 -m core` in the front-desk image.

Environment:
  CIRCLES_DIR          the circles directory (default /circles)
  DESK_LISTEN          the gateway's listener, on `desk`        (host:port; bearer keys/suslik-gateway-desk-core/bearer)
  DESK_GATE_LISTEN     desk-gate's listener, on `desk-core`     (host:port; bearer keys/desk-gate-desk-core/bearer)
  DESK_LLM_URL         desk-llm on `desk-llm` (bearer keys/desk-core-desk-llm/bearer); unset: no parser
  ASKER_HOST           the asker host (the passkeys' RP ID); unset: invites are refused
  ASK_TTL_DAYS, AUDIT_DAYS
  FRONTDESK_PEERS      a federation module to mount (phase 4), e.g. "peers"
"""
from __future__ import annotations

import importlib
import os
import threading
import time

import core_routes as R
import core_sched as S
import fdhttp as H
from core_desk import DAY_MS, Desk


def llm_client(url: str, bearer: str):
    def call(ask: dict, signature: dict):
        status, out = H.call(url.rstrip("/") + "/v1/parse", "POST", {"text_obj": ask, "signature": signature},
                             bearer=bearer, timeout=60)
        if status != 200:
            raise RuntimeError(f"desk-llm answered {status}")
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


def main() -> None:
    d = H.env("CIRCLES_DIR", "/circles")
    keys = os.path.join(d, "keys")
    llm = None
    if os.environ.get("DESK_LLM_URL"):
        llm = llm_client(os.environ["DESK_LLM_URL"], H.read_bearer(os.path.join(keys, "desk-core-desk-llm",
                                                                                    "bearer")))
    desk = Desk(d, host=os.environ.get("ASKER_HOST", ""), llm=llm,
                ttl_ms=int(os.environ.get("ASK_TTL_DAYS", "7")) * DAY_MS,
                audit_days=int(os.environ.get("AUDIT_DAYS", "365")))
    owner = R.owner_router(desk)
    if os.environ.get("FRONTDESK_PEERS"):
        R.mount_peers(owner, desk, importlib.import_module(os.environ["FRONTDESK_PEERS"]))
    host, port = H.listen_addr(H.env("DESK_LISTEN", "0.0.0.0:8790"))
    H.serve(owner, host, port, H.read_bearer(os.path.join(keys, "suslik-gateway-desk-core", "bearer")), "desk")
    if os.environ.get("DESK_GATE_LISTEN"):
        host, port = H.listen_addr(os.environ["DESK_GATE_LISTEN"])
        H.serve(R.gate_router(desk), host, port, H.read_bearer(os.path.join(keys, "desk-gate-desk-core", "bearer")),
                "desk-core")
    stop = threading.Event()
    H._log("desk-core: listening")
    worker(desk, stop)


if __name__ == "__main__":
    main()
