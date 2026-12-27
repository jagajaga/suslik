#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""An MCP server (streamable HTTP, plain JSON answers) that reads the owner's Dropbox through rclone. It has no tool
that writes. The sign-in is rclone's own: /run/cloud/rclone.conf, one remote named `files`."""
import hmac
import json
import os
import shutil
import subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CONF = "/tmp/rclone.conf"
KEY_FILE = "/run/cloud/key"
LINES, TEXT = 3000, 200_000

PATH = {"type": "string", "description": "Path inside Dropbox, such as \"Work/2026\". Empty: the top level."}
TOOLS = [
    {"name": "list_folder", "description": "List a Dropbox folder. depth 1 is the folder itself; use depth 3 with folders_only to see how the whole Dropbox is organised.",
     "inputSchema": {"type": "object", "properties": {"path": PATH, "depth": {"type": "integer", "minimum": 1, "maximum": 5},
                                                      "folders_only": {"type": "boolean"}}}},
    {"name": "find", "description": "Find files and folders whose name contains a text, under a path. Give a path when you can: a whole Dropbox takes long.",
     "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}, "path": PATH}, "required": ["text"]}},
    {"name": "read_text", "description": "Read a text file from Dropbox (the first 200 KB).",
     "inputSchema": {"type": "object", "properties": {"path": PATH}, "required": ["path"]}},
]
for t in TOOLS:
    t["annotations"] = {"readOnlyHint": True, "destructiveHint": False}


class Failed(Exception):
    pass


def rclone(*args: str, limit: int = 4_000_000) -> bytes:
    try:
        r = subprocess.run(["rclone", "--config", CONF, "--tpslimit", "25", "--disable", "ListR", "--checkers", "24", "--retries", "1", *args],
                           capture_output=True, timeout=130, check=False)
    except subprocess.TimeoutExpired as e:
        if args[0] == "lsf" and e.stdout:               # what was found so far is worth having
            return e.stdout.rsplit(b"\n", 1)[0] + b"\n~ (stopped after two minutes: there is more, list a smaller part)"
        raise Failed("That took too long. Ask for a smaller part: a path further down, or less depth.") from None
    if r.returncode:
        last = r.stderr.decode(errors="replace").strip().splitlines()[-1:] or ["no reason given"]
        raise Failed(f"Dropbox said: {last[0][:300]}")
    return r.stdout[:limit]


def remote(path: str) -> str:
    path = str(path or "").strip().strip("/")
    if ".." in path.split("/") or "\0" in path:
        raise Failed("Not a Dropbox path")
    return "files:" + path


def clip(lines: list[str]) -> str:
    more = f"\n... and {len(lines) - LINES} more: list a smaller part" if len(lines) > LINES else ""
    return ("\n".join(lines[:LINES]) or "(empty)") + more


def call(name: str, a: dict) -> str:
    if name == "list_folder":
        depth = min(5, max(1, int(a.get("depth") or 1)))
        only = ["--dirs-only"] if a.get("folders_only") else []
        fmt = [] if only else ["--format", "pst", "--separator", "\t"]
        out = rclone("lsf", "-R", "--max-depth", str(depth), *only, *fmt, remote(a.get("path", "")))
        return clip(sorted(out.decode(errors="replace").splitlines()))
    if name == "find":
        text = str(a.get("text") or "").strip()
        if not text:
            raise Failed("Say what to look for")
        out = rclone("lsf", "-R", remote(a.get("path", ""))).decode(errors="replace").splitlines()
        return clip(sorted(p for p in out if text.casefold() in p.rstrip("/").rsplit("/", 1)[-1].casefold()))
    if name == "read_text":
        raw = rclone("cat", "--head", str(TEXT), remote(a["path"]))
        if b"\0" in raw[:4000]:
            raise Failed("This is not a text file")
        return raw.decode("utf-8", errors="replace")
    raise Failed("No such tool")


def answer(m: dict) -> dict | None:
    method, i = m.get("method"), m.get("id")
    if i is None:
        return None
    if method == "initialize":
        r = {"protocolVersion": (m.get("params") or {}).get("protocolVersion") or "2025-06-18", "capabilities": {"tools": {}},
             "serverInfo": {"name": "dropbox", "version": "1"}}
    elif method == "ping":
        r = {}
    elif method == "tools/list":
        r = {"tools": TOOLS}
    elif method == "tools/call":
        p = m.get("params") or {}
        try:
            r = {"content": [{"type": "text", "text": call(p.get("name"), p.get("arguments") or {})}]}
        except (Failed, ValueError, KeyError, TypeError) as e:
            r = {"content": [{"type": "text", "text": str(e)}], "isError": True}
    else:
        return {"jsonrpc": "2.0", "id": i, "error": {"code": -32601, "message": "Method not found"}}
    return {"jsonrpc": "2.0", "id": i, "result": r}


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def reply(self, code: int, body=None) -> None:
        data = b"" if body is None else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        self.reply(405)

    do_DELETE = do_GET

    def do_POST(self) -> None:
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(min(n, 1_000_000))
        with open(KEY_FILE, encoding="utf-8") as f:
            key = f.read().strip()
        if not key or not hmac.compare_digest((self.headers.get("Authorization") or "").encode(), f"Bearer {key}".encode()):
            return self.reply(401)
        try:
            m = json.loads(body)
        except ValueError:
            return self.reply(400)
        r = [x for x in map(answer, m) if x] if isinstance(m, list) else answer(m)
        self.reply(200 if r else 202, r or None)

    def log_message(self, *a) -> None:          # paths and names are private
        pass


if __name__ == "__main__":
    os.umask(0o077)
    shutil.copyfile("/run/cloud/rclone.conf", CONF)   # rclone renews its access in its own copy
    ThreadingHTTPServer(("0.0.0.0", 8000), H).serve_forever()
