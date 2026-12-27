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


def _in_compose() -> bool:
    return os.environ.get("DOCKER_HOST") == "tcp://docker-proxy:2375"


def _docker(args: list[str], timeout: int = 60) -> str | None:
    try:
        p = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return p.stdout.strip() if p.returncode == 0 else None


def reattach() -> bool:
    """The helper holds the network of the gateway container it was made beside. A gateway made again or restarted
    since has another one, where the browser is: the helper is then made again, or restarted. True when it was."""
    if not _in_compose():
        return False
    helper = execute.container("browser-helper")
    gateway = (_docker(["inspect", "-f", "{{.Id}} {{.State.StartedAt}}", execute.container("openclaw-gateway")]) or "").split()
    held = (_docker(["inspect", "-f", "{{.HostConfig.NetworkMode}} {{.State.StartedAt}} {{.State.Running}}", helper]) or "").split()
    if len(gateway) != 2:
        return False
    if len(held) == 3 and held[0] == f"container:{gateway[0]}":
        if held[2] == "true" and held[1][:19] >= gateway[1][:19]:         # to the second, both UTC
            return False
        return _docker(["restart", "-t", "1", helper]) is not None
    return _docker(["exec", execute.container("scheduler"), "scripts/stack", "up", "-d", "--no-build", "--no-deps",
                    "--force-recreate", "browser-helper"], timeout=180) is not None


def argv() -> list[str]:
    # In Compose, Docker is behind the project proxy. The installer provisions
    # the isolated helper alongside the gateway. Never run inside the gateway.
    if _in_compose():
        return ["docker", "exec", "-i", "--user", "65534:65534", execute.container("browser-helper"),
                "python3", "-I", "-B", "/cdpfill.py"]
    image = store.cfg("LOGINS_FILLER_IMAGE", "python:3.11-slim") or "python:3.11-slim"
    gateway = store.cfg("LOGINS_GATEWAY_CONTAINER") or execute.container("openclaw-gateway")
    return ["docker", "run", "--rm", "-i", "--network", f"container:{gateway}", "--user", "65534:65534",
            "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--memory", "256m",
            "--pids-limit", "32", "--log-driver", "none", "-e", "PYTHONDONTWRITEBYTECODE=1",
            "-v", f"{SCRIPT}:/cdpfill.py:ro", image, "python3", "-I", "/cdpfill.py"]


def run(command: dict, timeout: int = 120) -> dict:
    """Send one command to the filler; its JSON answer. Never raises with the command in it. One that never reached
    the browser, because the helper was left on an earlier gateway's network, is sent again once it is on this one's."""
    out = _send(command, timeout)
    if out.get("why") in ("browser_not_running", "filler_failed") and reattach():
        return _send(command, timeout)
    return out


def _send(command: dict, timeout: int) -> dict:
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
