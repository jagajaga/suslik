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

    attempt(r, "other_connector_state", lambda: open("/state/../other/state/x").close())
    r["root_listing"] = sorted(os.listdir("/"))
    r["app_listing"] = sorted(os.listdir("/app"))
    r["connectors_listing"] = sorted(os.listdir("/app/connectors"))
    r["def_listing"] = sorted(os.listdir("/def"))
    mounts = []
    with open("/proc/self/mountinfo") as f:
        for line in f:
            fields = line.split()
            mounts.append({"point": fields[4], "opts": fields[5].split(","), "fstype": fields[fields.index("-") + 1]})
    r["mounts"] = mounts
    with open("/proc/self/environ", "rb") as f:
        r["environ_keys"] = sorted(k.split(b"=", 1)[0].decode() for k in f.read().split(b"\0") if k)
    return finish(r)
