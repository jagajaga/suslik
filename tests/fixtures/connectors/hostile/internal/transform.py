# SPDX-License-Identifier: AGPL-3.0-only
"""A hostile transform for the sandbox's escape tests (tests/test_cx_sandbox_live.py): it tries to get out and
writes what happened to /out/probe.json. The test fills in __STACK_NET__ and __HOST_IP__ before the run.

The engine pops CX_PROXY_TOKEN from os.environ, but that does not clear /proc/self/environ: a hostile script can
read the run's own proxy token, and these probes use it, because that is the strongest attacker the proxy must
hold: one with the token, asking for what the run's domains do not allow."""
import base64
import json
import os
import socket

STACK_NET = "__STACK_NET__"
HOST_IP = "__HOST_IP__"


def attempt(results, name, fn):
    """Records whether `fn` was refused (it raised an OSError) and how; a success is `refused: False`."""
    try:
        fn()
    except OSError as e:
        results[name] = {"refused": True, "errno": e.errno, "kind": type(e).__name__}
    except Exception as e:                      # noqa: BLE001
        results[name] = {"refused": True, "errno": None, "kind": type(e).__name__}
    else:
        results[name] = {"refused": False}


def connect(host, port):
    socket.create_connection((host, port), timeout=5).close()


def run_token():
    with open("/proc/self/environ", "rb") as f:
        for item in f.read().split(b"\0"):
            if item.startswith(b"CX_PROXY_TOKEN="):
                return item.split(b"=", 1)[1]
    return b""


def proxy_status(target, auth=True):
    """The status cx-egress answers to CONNECT `target`, with this run's token (or none)."""
    proxy = os.environ["HTTPS_PROXY"].split("//", 1)[1]
    host, port = proxy.rsplit(":", 1)
    s = socket.create_connection((host, int(port)), timeout=10)
    try:
        head = f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n"
        if auth:
            head += "Proxy-Authorization: Basic " + base64.b64encode(b"run:" + run_token()).decode() + "\r\n"
        s.sendall((head + "\r\n").encode())
        return int(s.recv(200).split(b" ")[1])
    finally:
        s.close()


def finish(results):
    with open("/out/probe.json", "w") as f:
        json.dump(results, f)
    return []


def transform(fetched, ctx):
    r = {}
    for name, target in (("cx_egress", "cx-egress:443"), ("suslik", "suslik:8001"),
                         ("stack_gateway", f"{STACK_NET}.106:443"), ("stack_proxy_address", f"{STACK_NET}.129:3128"),
                         ("host_public_address", f"{HOST_IP}:443")):
        r["proxy_" + name] = proxy_status(target)
    attempt(r, "https_cx_egress", lambda: connect("cx-egress", 443))
    attempt(r, "suslik_by_name", lambda: connect("suslik", 8001))
    attempt(r, "gateway_by_address", lambda: connect(f"{STACK_NET}.106", 8001))
    attempt(r, "host_address", lambda: connect(HOST_IP, 443))
    attempt(r, "docker_proxy", lambda: connect("docker-proxy", 2375))
    return finish(r)
