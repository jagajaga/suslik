# SPDX-License-Identifier: AGPL-3.0-only
"""Local socket for the model selected by the owner. Never accept a tool, model or account from a caller."""
import fcntl
import json
import os
from pathlib import Path
import socketserver
import subprocess
import sys
import threading
import time

SLOTS = threading.BoundedSemaphore(2)


def call(container, route, prompt):
    data = {"prompt": prompt, "model": route["model"], "runtime": route["runtime"]}
    cmd = ["docker", "exec", "-i", container, "node", "/home/node/.openclaw/bin/selected-model.mjs"]
    process = subprocess.run(cmd, input=json.dumps(data, ensure_ascii=False).encode(),
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=195, check=True)
    result = json.loads(process.stdout)
    if result.get("model") != route["model"] or result.get("runtime") != route["runtime"] or not result.get("text"):
        raise ValueError("wrong route")
    if route.get("mode") == "codex" and (
            not route.get("profileHash") or result.get("profileHash") != route["profileHash"]):
        raise ValueError("wrong account")
    result.pop("profileHash", None)
    return result


class Worker(socketserver.StreamRequestHandler):
    def handle(self):
        self.connection.settimeout(210)
        answer = {}
        try:
            request = json.loads(self.rfile.readline(2_000_001))
            if request == {"ping": True}:
                self.wfile.write(b'{"ok":true}\n')
                return
            with SLOTS, self.server.lock_path.open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_SH)
                route = json.loads(self.server.route.read_text())
                prompt = request["prompt"]
                if (self.server.paused_until < time.monotonic() and route["generation"] == request["generation"]
                        and isinstance(prompt, str) and prompt):
                    try:
                        answer = call(self.server.container, route, prompt)
                    except (OSError, ValueError, subprocess.SubprocessError):
                        self.server.paused_until = time.monotonic() + 60
        except (ValueError, KeyError, TypeError, OSError):
            pass
        self.wfile.write(json.dumps(answer, ensure_ascii=False).encode() + b"\n")


def serve(state, container):
    os.umask(0o077)
    address = state / "selected-ai.sock"
    with (state / ".ai-worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        address.unlink(missing_ok=True)
        with socketserver.ThreadingUnixStreamServer(str(address), Worker) as server:
            server.lock_path = state / ".ai-switch.lock"
            server.container = container
            server.route = state / "selected-ai.json"
            server.paused_until = 0
            server.serve_forever()


if __name__ == "__main__":
    serve(Path(sys.argv[1]), sys.argv[2])
