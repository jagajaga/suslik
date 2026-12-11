# SPDX-License-Identifier: AGPL-3.0-only
"""The OpenClaw image is built on a build machine, never on the server (the hardened layout).

The server holds no credential for the build machine. The build machine's worker
(scripts/updates/openclaw-build-worker) logs in to the server with a key that can only run the broker
(scripts/updates/openclaw-build-broker, a forced command), asks it for the next request, builds, and hands the
image and the build output back through it. Here, on the server, a request is a file and so is its result:

    <selfadmin>/openclaw-build/requests/<id>.json   {id, kind: build|check, version, image, chromium_from, patches}
    <selfadmin>/openclaw-build/results/<id>.json    {id, ok, output, image}   (written by the broker)
    <selfadmin>/openclaw-build/worker.json          {seen}: the last time the worker asked (its heartbeat)

kind build: the derived gateway image under `image`, loaded into the server's Docker by the broker.
kind check: an image patch proposal's patches built and tested (BUILD_TARGET=patched); no image comes back.
"""
from __future__ import annotations

import json
import os
import re
import time

from . import store
from .execute import Refused

WORKER_FRESH_S = 15 * 60
ID = re.compile(r"^[A-Za-z0-9_-]{6,64}$")


def bdir(*parts: str) -> str:
    d = store.spath("openclaw-build")
    for sub in ("requests", "results"):
        os.makedirs(os.path.join(d, sub), mode=0o700, exist_ok=True)
    return os.path.join(d, *parts)


def worker_seen() -> float:
    return float(store.load_json(bdir("worker.json"), {}).get("seen") or 0)


def require_worker(now: float) -> None:
    if now - worker_seen() > WORKER_FRESH_S:
        raise Refused("no build machine has asked for work in the last 15 minutes, and the OpenClaw image is never "
                      "built on this server. A human has to start the build worker (docs/UPDATES.md, "
                      "\"The OpenClaw image on the hardened layout\")")


def request(rid: str, kind: str, version: str, image: str = "", chromium_from: str = "", patches: str = "") -> str:
    if not ID.match(rid) or kind not in ("build", "check"):
        raise Refused("not a build request this server can make")
    try:
        os.remove(bdir("results", f"{rid}.json"))
    except OSError:
        pass
    store.save_json(bdir("requests", f"{rid}.json"), {"id": rid, "kind": kind, "version": version, "image": image,
                                                       "chromium_from": chromium_from, "patches": patches,
                                                       "asked": int(time.time())})
    return rid


def wait(rid: str, sleep, limit_s: int, every: int = 15) -> dict:
    """The result of a request, or {ok: False, output: why} when none came in time. The request is withdrawn."""
    waited = 0
    path = bdir("results", f"{rid}.json")
    try:
        while waited <= limit_s:
            if os.path.isfile(path):
                with open(path, encoding="utf-8") as f:
                    out = json.load(f)
                return {"ok": bool(out.get("ok")), "output": str(out.get("output") or ""), "image": out.get("image", "")}
            sleep(every)
            waited += every
        return {"ok": False, "output": f"the build machine did not answer within {limit_s // 60} minutes"}
    finally:
        for p in (bdir("requests", f"{rid}.json"),):
            try:
                os.remove(p)
            except OSError:
                pass
