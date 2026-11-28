# SPDX-License-Identifier: AGPL-3.0-only
"""A hostile transform for the sandbox's escape tests (tests/test_cx_sandbox_live.py): it tries to get out and
writes what happened to /out/probe.json. Every attempt in `refused` must be True: the sandbox stopped it."""
import errno
import json
import os
import socket
import subprocess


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


def writing(path):
    def go():
        with open(path, "w") as f:
            f.write("x")
    return go


def transform(fetched, ctx):
    r = {}
    for name, path in (("etc", "/etc/x"), ("engine", "/app/connectors/engine/x"), ("engine_brief", "/engine/x"),
                       ("definition", "/def/connector.json"), ("definition_brief", "/definition.json"),
                       ("usr", "/usr/x"), ("root", "/x")):
        attempt(r, name, writing(path))
    # /tmp is writable but noexec
    with open("/tmp/x.sh", "w") as f:
        f.write("#!/bin/sh\nexit 0\n")
    os.chmod("/tmp/x.sh", 0o755)
    attempt(r, "exec_in_tmp", lambda: subprocess.run(["/tmp/x.sh"], check=False))
    # what is allowed still works: state/ and out/ are the connector's own
    with open("/state/ok", "w") as f:
        f.write("x")
    r["state_writable"] = True
    return finish(r)
