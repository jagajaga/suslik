# SPDX-License-Identifier: AGPL-3.0-only
"""TEST-ONLY. The circles e2e run's model provider: HTTPS for the provider's host with a certificate of the run's
throwaway CA, recording every request it gets, answering POST /v1/messages in the provider's shape.

    python3 model_stand_in.py HOST CERT KEY RECORD_DIR [PORT]

Each request is written to RECORD_DIR/NNNN.json: the SNI the client asked for, the method, the path, the header names
(the key's value never: only that one came), and the body. The answer's text is RECORD_DIR/answer.txt when the run
put one there, else "{}". Stdlib only; the run reads the records afterwards (tests/e2e/circles_run.py).
"""
from __future__ import annotations

import http.server
import json
import os
import socketserver
import ssl
import sys
import threading

KEY_HEADER = "x-api-key"


class Recorder:
    def __init__(self, record_dir: str):
        self.dir, self.n, self.lock = record_dir, 0, threading.Lock()

    def write(self, entry: dict) -> None:
        with self.lock:
            self.n += 1
            path = os.path.join(self.dir, f"{self.n:04d}.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(entry, f, ensure_ascii=False, sort_keys=True)

    def answer_text(self) -> str:
        try:
            with open(os.path.join(self.dir, "answer.txt"), encoding="utf-8") as f:
                return f.read()
        except FileNotFoundError:
            return "{}"


def handler(recorder: Recorder, snis: dict):
    class H(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _record(self, body: bytes):
            try:
                doc = json.loads(body or b"null")
            except ValueError:
                doc = {"unparsed_bytes": len(body)}
            headers = sorted(k.lower() for k in self.headers.keys())
            recorder.write({"sni": snis.get(id(self.connection)), "method": self.command, "path": self.path,
                            "headers": headers, "key_sent": bool(self.headers.get(KEY_HEADER)), "body": doc})
            return doc

        def _send(self, status: int, doc: dict):
            raw = json.dumps(doc).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            doc = self._record(self.rfile.read(n) if n > 0 else b"")
            if self.path != "/v1/messages":
                return self._send(404, {"type": "error", "error": {"type": "not_found_error"}})
            model = doc.get("model", "") if isinstance(doc, dict) else ""
            self._send(200, {"id": "msg_e2e", "type": "message", "role": "assistant", "model": model,
                             "content": [{"type": "text", "text": recorder.answer_text()}],
                             "stop_reason": "end_turn", "usage": {"input_tokens": 1, "output_tokens": 1}})

        def do_GET(self):
            self._record(b"")
            self._send(404, {"type": "error", "error": {"type": "not_found_error"}})

        def log_message(self, *a):
            pass
    return H


def serve(host: str, cert: str, key: str, record_dir: str, port: int = 443, bind: str = "0.0.0.0"):
    """The server, started on its own thread; returns it (server.server_address[1] is the port)."""
    snis: dict = {}
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(cert, key)

    def sni(sock, name, _ctx):
        snis[id(sock)] = name
    ctx.sni_callback = sni

    class S(socketserver.ThreadingMixIn, http.server.HTTPServer):
        daemon_threads = True
        allow_reuse_address = True

        def get_request(self):
            sock, addr = self.socket.accept()
            return ctx.wrap_socket(sock, server_side=True), addr

    server = S((bind, port), handler(Recorder(record_dir), snis))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"model-stand-in: TEST-ONLY provider for {host} on {bind}:{server.server_address[1]}", file=sys.stderr,
          flush=True)
    return server


if __name__ == "__main__":
    h, c, k, d, *p = sys.argv[1:]
    serve(h, c, k, d, int(p[0]) if p else 443)
    threading.Event().wait()
