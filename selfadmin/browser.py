# SPDX-License-Identifier: AGPL-3.0-only
"""The host's way into the assistant's browser.

The browser runs inside the gateway container and listens for the DevTools protocol on that
container's loopback only. Nothing is published. In Compose the installer provisions a
browser-helper container sharing only the gateway's network namespace. A host running
outside the stack uses a throw-away container. Each call starts a fresh process for
`selfadmin/cdpfill.py`:

  * its own process namespace: the gateway (and a model with a shell in it) cannot see it,
    its memory or its standard input, which is where the password travels;
  * no mounts but the script, read-only root, no capabilities, an unprivileged user, small
    memory and process limits. The process exits after one command.

One command in, one answer out. Only the standalone path uses LOGINS_FILLER_IMAGE.
"""
from __future__ import annotations

import json
import os
import subprocess

from . import execute, store

SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cdpfill.py")


class BrowserError(Exception):
    pass


def argv() -> list[str]:
    # In Compose, Docker is behind the project proxy. The installer provisions
    # the isolated helper alongside the gateway. Never run inside the gateway.
    if os.environ.get("DOCKER_HOST") == "tcp://docker-proxy:2375":
        return ["docker", "exec", "-i", "--user", "65534:65534", execute.container("browser-helper"),
                "python3", "-I", "-B", "/cdpfill.py"]
    image = store.cfg("LOGINS_FILLER_IMAGE", "python:3.11-slim") or "python:3.11-slim"
    gateway = store.cfg("LOGINS_GATEWAY_CONTAINER") or execute.container("openclaw-gateway")
    return ["docker", "run", "--rm", "-i", "--network", f"container:{gateway}", "--user", "65534:65534",
            "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--memory", "256m",
            "--pids-limit", "32", "--log-driver", "none", "-e", "PYTHONDONTWRITEBYTECODE=1",
            "-v", f"{SCRIPT}:/cdpfill.py:ro", image, "python3", "-I", "/cdpfill.py"]


def run(command: dict, timeout: int = 120) -> dict:
    """Send one command to the filler; its JSON answer. Never raises with the command in it."""
    try:
        p = subprocess.run(argv(), input=json.dumps(command) + "\n", capture_output=True, text=True,
                           timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"ok": False, "why": "browser_timeout"}
    except OSError:
        return {"ok": False, "why": "docker_unavailable"}
    lines = [ln for ln in (p.stdout or "").splitlines() if ln.startswith("{")]
    if not lines:
        return {"ok": False, "why": "filler_failed"}
    try:
        out = json.loads(lines[-1])
    except ValueError:
        return {"ok": False, "why": "filler_failed"}
    return out if isinstance(out, dict) else {"ok": False, "why": "filler_failed"}
