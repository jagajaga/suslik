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


# Only expose the selected subscription's weekly meter to importers.
USAGE = """
import { callGatewayFromCli } from '/app/dist/plugin-sdk/gateway-runtime.js';
const usage = await callGatewayFromCli('usage.status', {json:true}, {}, {timeoutMs:15000});
const account = usage.providers.find(p => p.provider === 'openai' && !p.error);
const week = account?.windows?.find(w => w.label === '168h');
if (!week) process.exit(1);
process.stdout.write(JSON.stringify([week.usedPercent, week.resetAt]));
"""


def weekly_usage(container):
    result = subprocess.run(["docker", "exec", container, "node", "--input-type=module", "-e", USAGE],
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=22, check=True)
    percent, reset_ms = json.loads(result.stdout)
    if not (0 <= percent <= 100 and time.time() < reset_ms / 1000 <= time.time() + 8 * 86400):
        raise ValueError("Invalid weekly usage")
    return {"used": percent / 100, "reset": reset_ms / 1000}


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
                if request.get("weekly") is True:
                    if route["mode"] == "codex" and route["generation"] == request.get("generation"):
                        try:
                            answer = weekly_usage(self.server.container)
                        except (OSError, ValueError, TypeError, subprocess.SubprocessError):
                            pass
                    self.wfile.write(json.dumps(answer).encode() + b"\n")
                    return
                prompt = request["prompt"]
                if route["generation"] == request["generation"] and isinstance(prompt, str) and prompt:
                    remaining = self.server.paused_until - time.monotonic()
                    if remaining > 0 and getattr(self.server, "paused_generation", None) == route["generation"]:
                        # This request never reached the provider. Let importers wait outside the slot and switch lock.
                        self.wfile.write(json.dumps({"retry_after": remaining}).encode() + b"\n")
                        return
                    try:
                        answer = call(self.server.container, route, prompt)
                    except (OSError, ValueError, subprocess.SubprocessError):
                        self.server.paused_generation = route["generation"]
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
