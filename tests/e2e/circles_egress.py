# SPDX-License-Identifier: AGPL-3.0-only
"""TEST-ONLY. desk-egress for the circles end-to-end run, and nowhere else.

The real proxy (stack/cxegress/proxy.py, static mode, with compose's own bearers and allowlists) through the one seam it
keeps for tests: the resolver and the connector it takes in its constructor. Nothing outside a process can choose them
(no flag of the proxy, no environment variable), so this file is the only way, and only the e2e run's compose override
mounts it (tests/test_circles_e2e_egress.py fails when compose.yml or an overlay names it, or an image takes it in).

    python3 /e2e/circles_egress.py --stand-in api.anthropic.com=10.213.250.230:443 <proxy.py's own arguments>

  - --stand-in names exactly one host, which must be the one host desk-llm-proxy is allowed, and exactly one IPv4
    address and port 443 of the recording model provider the run starts. No list, network, wildcard, host name,
    IPv6 address or zone.
  - The resolver answers that host with PLACEHOLDER, a public address, so the proxy's own refusal of private, stack and
    refused addresses runs on it as it does in production; every other name fails to resolve (the run has no internet).
  - The connector dials the stand-in for PLACEHOLDER:443 and refuses every other address.
  - Everything else is the proxy's own: per-client bearers, the allowlists, one lookup then a pinned dial, the SNI check.

It says so at start on stderr ("TEST-ONLY resolver"); the e2e job asserts that line.
"""
from __future__ import annotations

import asyncio
import functools
import importlib.util
import ipaddress
import os
import re
import sys

# The address the stand-in host resolves to inside the proxy: public, so the proxy's private-address refusal passes it
# as it would a real answer. It is never dialed: the connector maps it to the stand-in and refuses everything else.
PLACEHOLDER = "1.1.1.1"
PORT = 443
HOST_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+")
BANNER = "desk-egress: TEST-ONLY resolver: {host} -> stand-in {ip}:{port}; this is the circles e2e run, never a stack"


def stand_in_of(value: str) -> tuple[str, str]:
    """`HOST=IPV4:443` into (host, ip), or ValueError: one host name, one IPv4 address, port 443, nothing else."""
    host, sep, target = value.partition("=")
    if not sep or not HOST_RE.fullmatch(host):
        raise ValueError(f"--stand-in {value!r}: one host name, then =")
    ip, sep, port = target.rpartition(":")
    if not sep or port != str(PORT):
        raise ValueError(f"--stand-in {value!r}: the port is {PORT}")
    if not re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}", ip):
        raise ValueError(f"--stand-in {value!r}: one IPv4 address, no network, list, name or IPv6")
    ipaddress.IPv4Address(ip)                    # each octet in range, no leading zeros
    return host, ip


def split_argv(argv: list[str]) -> tuple[tuple[str, str], list[str]]:
    """(the stand-in, the proxy's own arguments). Exactly one --stand-in, first."""
    if len(argv) < 2 or argv[0] != "--stand-in":
        raise ValueError("--stand-in HOST=IPV4:443 comes first")
    rest = argv[2:]
    if any(a == "--stand-in" or a.startswith("--stand-in=") for a in rest):
        raise ValueError("exactly one --stand-in")
    return stand_in_of(argv[1]), rest


def load_proxy(path: str = os.path.join("stack", "cxegress", "proxy.py")):
    spec = importlib.util.spec_from_file_location("cxegress_proxy", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def seams(host: str, ip: str):
    """(resolve, connect) for the proxy's constructor."""
    async def resolve(name: str) -> list[str]:
        if name != host:
            raise OSError(f"{name}: no such host in the e2e run")
        return [PLACEHOLDER]

    async def connect(addr: str, port: int):
        if (addr, port) != (PLACEHOLDER, PORT):
            raise ConnectionRefusedError(f"{addr}:{port}: not the stand-in")
        return await asyncio.open_connection(ip, PORT)
    return resolve, connect


def main(argv: list[str] | None = None, proxy=None) -> int:
    (host, ip), rest = split_argv(sys.argv[1:] if argv is None else argv)
    cx = proxy or load_proxy()
    args = cx.parse_args(rest)
    if args.check is not None:
        return cx.check(args.check)
    if not args.static:
        raise SystemExit("the e2e egress runs desk-egress's static mode only")
    allowed = {h for name, *items in args.allow if name == "desk-llm-proxy" for item in items for h in item.split()}
    if allowed != {host}:
        raise SystemExit(f"--stand-in {host}: desk-llm-proxy is allowed {sorted(allowed)}, not exactly that host")
    resolve, connect = seams(host, ip)
    cx.StaticProxy = functools.partial(cx.StaticProxy, resolve=resolve, connect=connect)
    print(BANNER.format(host=host, ip=ip, port=PORT), file=sys.stderr, flush=True)
    asyncio.run(cx.serve(args))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except ValueError as e:
        sys.exit(f"circles_egress: {e}")
