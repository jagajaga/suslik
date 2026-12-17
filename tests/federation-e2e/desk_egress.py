#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""The stack's desk-egress, for tests/federation-e2e: stack/cxegress/proxy.py in its static mode with the arguments
stack/compose.yml gives it (federation's bearer, any public host, --max-tunnels federation 64), changed in the one
place its design leaves to tests (the resolver and the connector are constructor parameters): each server's invented
names resolve to a stand-in public address of its own, and every tunnel is dialled to Caddy. Every check the proxy
makes (the bearer, the host, the port, the address after DNS, the server's own names, the tunnel cap, the TLS name)
still runs.

    desk_egress.py --upstream HOST:PORT --server NAME[,NAME...] [--server ...] -- PROXY-ARGUMENTS...
"""
from __future__ import annotations

import argparse
import asyncio
import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STAND_INS = ("93.184.216.34", "93.184.216.35")   # public addresses the proxy's checks accept, one a server; never dialled


def load_proxy():
    spec = importlib.util.spec_from_file_location("cxegress_proxy", ROOT / "stack" / "cxegress" / "proxy.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def main(argv: list[str]) -> int:
    ours, sep, rest = argv, [], []
    if "--" in argv:
        i = argv.index("--")
        ours, sep, rest = argv[:i], ["--"], argv[i + 1:]
    ap = argparse.ArgumentParser(prog="desk_egress.py")
    ap.add_argument("--upstream", required=True, help="HOST:PORT every tunnel is dialled to (Caddy)")
    ap.add_argument("--server", action="append", required=True, help="the names of one server: they share a stand-in")
    args = ap.parse_args(ours)
    if not sep:
        ap.error("the proxy's arguments follow --")
    up_host, _, up_port = args.upstream.rpartition(":")
    address = {name: a for a, names in zip(STAND_INS, args.server, strict=True) for name in names.split(",")}

    async def resolve(host: str) -> list[str]:
        if host not in address:
            raise OSError(f"{host}: no such name here")
        return [address[host]]

    async def connect(addr: str, port: int):
        return await asyncio.open_connection(up_host, int(up_port))

    cx = load_proxy()

    class Proxy(cx.StaticProxy):
        def __init__(self, *a, **kw):
            super().__init__(*a, resolve=resolve, connect=connect, **kw)

    cx.StaticProxy = Proxy             # serve() builds the proxy from this name
    return cx.main(rest)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
