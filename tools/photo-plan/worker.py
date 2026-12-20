# SPDX-License-Identifier: AGPL-3.0-only
"""Serial offline photo jobs. Only an unprivileged Unix socket is exposed."""
import json
import os
from pathlib import Path
import socketserver
import subprocess
import sys
import tempfile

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
        if not 1 <= index <= 20 or index in seen or not 1 <= size <= 1_048_576:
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
        model["walls"] = model["walls"][:16]
    return json.dumps(plan, allow_nan=False, separators=(",", ":")).encode()


class Job(socketserver.StreamRequestHandler):
    timeout = 8

    def handle(self):
        try:
            with tempfile.TemporaryDirectory() as work:
                photos, output = Path(work, "photos"), Path(work, "result")
                photos.mkdir()
                read_job(self.rfile, photos)
                subprocess.run([sys.executable, "-B", "reconstruct.py", photos, output],
                               check=True, timeout=90, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL)
                reply = compact(json.loads((output / "plan.json").read_text()))
        except (OSError, ValueError, subprocess.SubprocessError):
            reply = b'{"status":"unavailable"}'
        self.wfile.write(reply)


if __name__ == "__main__":
    os.umask(0o077)
    SOCKET.unlink(missing_ok=True)
    with socketserver.UnixStreamServer(str(SOCKET), Job) as server:
        server.serve_forever()
