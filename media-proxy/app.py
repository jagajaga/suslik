#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Media decrypting proxy for docs/MEDIA_ENCRYPTION_PROXY_SPEC.md (WhatsApp pilot).

Serves encrypted chat media via an HMAC capability token. Caddy `handle_path /secure/media*`
strips the prefix, so we route on `/m/<key>` and `/healthz`. The link carries its OWN credential
(an HMAC token in the query) so Obsidian's cookieless <img>/<audio>/<video> fetch authenticates
without the Authelia session cookie. Bytes are decrypted on demand from an rclone-crypt remote
(crypt-over-Hetzner in the pilot; backend is swappable via MEDIA_REMOTE).

Hardening (per the spec's adversarial review):
  * Token validated BEFORE any storage access; constant-time compare; NFC-normalized key; an
    indistinguishable 404 for bad-token AND missing-object.
  * Object key restricted (no '..', no leading '/', no control chars) — the token scopes to one object.
  * Content-Type from a magic-byte allowlist (NOT the URL extension). Only raster images and known
    audio/video containers are served inline; anything else (SVG/HTML/PDF/unknown) is force-downloaded
    (Content-Disposition: attachment) so it can never execute in-browser.
  * X-Content-Type-Options: nosniff + CSP sandbox on EVERY response path (200 and 206).
  * HTTP Range (single range) so <audio>/<video> stream/seek and Safari plays them.
  * Max-size guard.

NOTE (pilot scope): buffers the whole object in memory per request (fine for WhatsApp media sizes).
Streaming + a bounded thread pool are the next increment for the 183.6 GiB Telegram pass.
"""
import base64
import hashlib
import hmac
import os
import re
import subprocess
import sys
import unicodedata
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote

PORT = int(os.environ.get("PANEL_PORT", "8000"))
RCLONE = os.environ.get("RCLONE_BIN", "/usr/local/bin/rclone")
RCLONE_CONFIG = os.environ.get("RCLONE_CONFIG", "/config/rclone.conf")
REMOTE = os.environ.get("MEDIA_REMOTE", "mediacrypt:")
SECRET_FILE = os.environ.get("MEDIA_HMAC_SECRET_FILE", "/config/hmac.secret")
MAX_BYTES = int(os.environ.get("MEDIA_MAX_BYTES", str(256 * 1024 * 1024)))

with open(SECRET_FILE, "rb") as _f:
    SECRET = _f.read().strip()
if len(SECRET) < 16:
    # F-042: an empty/whitespace/too-short secret makes token_for() trivially forgeable
    # (HMAC with a known/empty key) -> every capability token is guessable. Fail fast.
    raise SystemExit(f"media-proxy: HMAC secret in {SECRET_FILE} is empty or too short "
                     f"(<16 bytes) — refusing to start (tokens would be forgeable)")

_CTRL = re.compile(r"[\x00-\x1f\x7f]")


def canonical_key(raw_path: str) -> str | None:
    """NFC-normalized object key from the URL path; None if unsafe (traversal / control chars)."""
    key = unicodedata.normalize("NFC", unquote(raw_path))
    if not key or key.startswith("/") or ".." in key or "\\" in key or _CTRL.search(key):
        return None
    return key


def sniff(b: bytes) -> str | None:
    """Inline-safe content-type from magic bytes, or None => force download (never render)."""
    if b[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if b[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if b[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if b[:4] == b"RIFF" and b[8:12] == b"WEBP":
        return "image/webp"
    if b[:4] == b"RIFF" and b[8:12] == b"WAVE":
        return "audio/wav"
    if b[4:8] == b"ftyp":  # ISO-BMFF: mp4 / m4a / mov
        brand = b[8:12]
        return "audio/mp4" if brand[:3] in (b"M4A", b"m4a") else "video/mp4"
    if b[:4] == b"OggS":  # WhatsApp voice notes (opus in ogg)
        return "audio/ogg"
    if b[:4] == b"\x1aE\xdf\xa3":  # EBML => Matroska / WebM
        return "video/webm"
    if b[:3] == b"ID3" or (len(b) > 1 and b[0] == 0xFF and (b[1] & 0xE6) == 0xE2):
        return "audio/mpeg"
    if b[:4] == b"fLaC":
        return "audio/flac"
    if len(b) > 1 and b[0] == 0xFF and (b[1] & 0xF6) == 0xF0:
        return "audio/aac"
    return None  # SVG/HTML/PDF/text/unknown -> force download


def token_for(key: str) -> str:
    mac = hmac.new(SECRET, key.encode("utf-8"), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(mac).decode().rstrip("=")


def parse_range(header: str, size: int) -> tuple[int, int] | None:
    """Single byte-range -> (start, end inclusive). None = ignore (serve full). Caller 416s if invalid."""
    if not header or not header.startswith("bytes=") or "," in header:
        return None
    spec = header[len("bytes="):].strip()
    try:
        a, b = spec.split("-", 1)
        if a == "":
            n = int(b)
            if n <= 0:
                return None
            return (max(0, size - n), size - 1)
        start = int(a)
        end = int(b) if b else size - 1
    except ValueError:
        return None
    end = min(end, size - 1)
    if start > end or start >= size:
        return (-1, -1)  # unsatisfiable -> 416
    return (start, end)


class Handler(BaseHTTPRequestHandler):
    server_version = "media-proxy"

    def _deny(self) -> None:
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _media_headers(self, ct: str | None, length: int) -> None:
        if ct:
            self.send_header("Content-Type", ct)
        else:
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Disposition", "attachment")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'none'; sandbox")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "private, max-age=300")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))

    def do_GET(self) -> None:
        u = urlparse(self.path)
        if u.path == "/healthz":
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")
            return
        if not u.path.startswith("/m/"):
            return self._deny()

        key = canonical_key(u.path[3:])
        token = (parse_qs(u.query).get("t") or [""])[0]
        # Token check BEFORE any storage access; reject unsafe keys first.
        if key is None or not hmac.compare_digest(token, token_for(key)):
            return self._deny()

        try:
            proc = subprocess.run(
                # F-033: --count caps rclone's output at MAX_BYTES+1 so an oversized object
                # can't be buffered into RAM before the size check below (bounded memory).
                [RCLONE, "--config", RCLONE_CONFIG, "cat", "--count", str(MAX_BYTES + 1), REMOTE + key],
                capture_output=True, timeout=60,
            )
        except Exception as e:  # noqa: BLE001 - never leak detail to the client
            print(f"decrypt error for {key!r}: {e}", file=sys.stderr)
            return self._deny()
        if proc.returncode != 0 or not proc.stdout or len(proc.stdout) > MAX_BYTES:
            return self._deny()

        data = proc.stdout
        ct = sniff(data)
        rng = parse_range(self.headers.get("Range", ""), len(data))
        if rng == (-1, -1):
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{len(data)}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if rng is None:
            self.send_response(200)
            self._media_headers(ct, len(data))
            self.end_headers()
            self.wfile.write(data)
        else:
            start, end = rng
            chunk = data[start:end + 1]
            self.send_response(206)
            self._media_headers(ct, len(chunk))
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
            self.end_headers()
            self.wfile.write(chunk)

    def log_message(self, *args) -> None:  # quiet (no token leakage to logs)
        pass


if __name__ == "__main__":
    print(f"media-proxy listening on :{PORT}  remote={REMOTE}", file=sys.stderr)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
