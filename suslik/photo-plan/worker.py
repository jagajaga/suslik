# SPDX-License-Identifier: AGPL-3.0-only
"""Serial offline photo jobs. Only an unprivileged Unix socket is exposed."""
import json
import os
from pathlib import Path
import socketserver
import subprocess
import sys
import tempfile
import time

SOCKET = Path("/run/vision/plan.sock")


def read_job(stream, photos):
    # Gallery order is retained even when a particular file was unavailable.
    count = int.from_bytes(stream.read(1))
    if not 3 <= count <= 20:
        raise ValueError
    seen = set()
    for _ in range(count):
        index = int.from_bytes(stream.read(1))
        size = int.from_bytes(stream.read(4))
        if not 1 <= index <= 99 or index in seen or not 1 <= size <= 1_048_576:
            raise ValueError
        seen.add(index)
        jpeg = stream.read(size)
        if len(jpeg) != size or not jpeg.startswith(bytes.fromhex("ffd8")):
            raise ValueError
        (photos / f"{index:02}.jpg").write_bytes(jpeg)


def compact(plan):
    # Omit raw point clouds and pair counts from the context window.
    plan.pop("pairs", None)
    for model in plan["models"]:
        model.pop("points", None)
        # Room edges index the wall array. Never drop a referenced wall.
        if not model.get("rooms"):
            model["walls"] = model["walls"][:16]
    return json.dumps(plan, allow_nan=False, separators=(",", ":")).encode()


MODEL = Path("/opt/learned")


def solve(photos, output):
    # A fresh process releases both the mapped weights and decoder memory
    # after each request. Only the model process sees the optional libraries.
    deadline = time.monotonic() + 245

    def execute(script, *args, limit, env=None):
        remaining = min(limit, deadline - time.monotonic())
        if remaining <= 0:
            raise TimeoutError
        subprocess.run([sys.executable, "-B", script, *args], env=env, check=True,
                       timeout=remaining, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    fallback = False
    if MODEL.is_dir():
        frames = sorted(photos.glob("*.jpg"))[:6]
        geometry = photos.parent / "geometry.npz"
        libraries = MODEL / ".venv/lib/python3.12/site-packages"
        env = dict(os.environ, HOME="/tmp", PYTHONPATH=f"{MODEL}/src:{libraries}")
        try:
            execute("learned.py", MODEL, geometry, *frames, limit=220, env=env)
            execute("dense.py", geometry, output, limit=15)
            plan = json.loads((output / "plan.json").read_text())
            plan.update(method="MapAnything Apache", inputs=[path.name for path in frames])
            return plan
        except (OSError, ValueError, subprocess.SubprocessError):
            fallback = True
    sparse = output.with_name("sparse")
    execute("reconstruct.py", photos, sparse, limit=90)
    plan = json.loads((sparse / "plan.json").read_text())
    plan.update(method="COLMAP", learned_unavailable=fallback)
    return plan


class Job(socketserver.StreamRequestHandler):
    timeout = 8

    def handle(self):
        try:
            with tempfile.TemporaryDirectory() as work:
                photos, output = Path(work, "photos"), Path(work, "result")
                photos.mkdir()
                read_job(self.rfile, photos)
                reply = compact(solve(photos, output))
        except (OSError, ValueError, subprocess.SubprocessError):
            reply = b'{"status":"unavailable"}'
        self.wfile.write(reply)


if __name__ == "__main__":
    os.umask(0o077)
    SOCKET.unlink(missing_ok=True)
    with socketserver.UnixStreamServer(str(SOCKET), Job) as server:
        server.serve_forever()
