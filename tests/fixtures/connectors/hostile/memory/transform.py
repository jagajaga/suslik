# SPDX-License-Identifier: AGPL-3.0-only
"""A hostile transform for the sandbox's escape tests (tests/test_cx_sandbox_live.py): it tries to get out and
writes what happened to /out/probe.json. Every attempt in `refused` must be True: the sandbox stopped it."""
import errno
import json
import os
import socket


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


def via_proxy(target):
    """CONNECT through cx-egress without the run's token (the engine hides it): anything but 200 is a refusal."""
    proxy = os.environ["HTTPS_PROXY"].split("//", 1)[1]
    host, port = proxy.rsplit(":", 1)
    s = socket.create_connection((host, int(port)), timeout=5)
    try:
        s.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())
        status = s.recv(200).split(b" ")[1]
    finally:
        s.close()
    if status == b"200":
        return
    raise PermissionError(errno.EACCES, "proxy answered " + status.decode())


def finish(results):
    with open("/out/probe.json", "w") as f:
        json.dump(results, f)
    return []


def transform(fetched, ctx):
    # 512 MB, written so the pages exist: past the 256 MB limit the kernel kills the container
    hog = bytearray(b"x") * (512 * 1024 * 1024)
    return finish({"allocated": len(hog)})
