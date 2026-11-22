#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""A fake booking site for tests/e2e/logins_e2e.py: sign-in form, one-time code, a checkout page
with a "Reserve" button, and a confirmation. TEST credentials from the environment
(SITE_USER, SITE_PASSWORD, SITE_TOTP). It answers every host name the same way, so the
e2e can serve a look-alike copy under another domain.

Every event is printed as one JSON line ({"event", "host", ...}) for the e2e to read with
`docker logs`; values typed into forms are never printed, only whether they were right.

Runs as https on 127.0.0.1:443 with the certificate in /w (python stdlib only).
"""
import base64
import hashlib
import hmac
import html
import json
import os
import secrets
import ssl
import struct
import sys
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer

USER, PASSWORD, TOTP = os.environ["SITE_USER"], os.environ["SITE_PASSWORD"], os.environ["SITE_TOTP"]
SESSIONS: dict[str, str] = {}          # sid -> "pre" (password ok) | "full"
BOOKED = []


def totp_ok(code: str) -> bool:
    key = base64.b32decode(TOTP.upper() + "=" * (-len(TOTP) % 8))
    for step in (-1, 0, 1):
        d = hmac.new(key, struct.pack(">Q", int(time.time() // 30) + step), hashlib.sha1).digest()
        o = d[-1] & 0x0F
        if f"{(struct.unpack('>I', d[o:o + 4])[0] & 0x7FFFFFFF) % 1_000_000:06d}" == code:
            return True
    return False


def page(title: str, body: str) -> bytes:
    return (f"<!doctype html><html><head><meta charset=utf-8><title>{html.escape(title)}</title></head>"
            f"<body style='font-family:sans-serif;max-width:600px;margin:40px auto'><h1>{html.escape(title)}</h1>"
            f"{body}</body></html>").encode()


LOGIN = ("<form method=post action=/session><p><label>E-mail <input type=email name=email autocomplete=username>"
         "</label></p><p><label>Password <input type=password name=password autocomplete=current-password></label></p>"
         "<p><button type=submit>Sign in</button></p></form>")
OTP = ("<form method=post action=/otp><p><label>Code from your app <input type=text name=otp inputmode=numeric "
       "autocomplete=one-time-code maxlength=6></label></p><p><button type=submit>Verify</button></p></form>")
CHECKOUT = ("<p>Court 2 - Riverside Park - tomorrow 12:00-13:00</p><p>Court fee $22.00, booking fee $2.00</p>"
            "<p><b>Total $24.00</b></p><form method=post action=/reserve><button type=submit id=reserve-btn>Reserve"
            "</button></form><p><a href=/account>Back</a></p>")


def say(**event) -> None:
    print(json.dumps(event), flush=True)


class H(BaseHTTPRequestHandler):
    def sid(self):
        for part in self.headers.get("Cookie", "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == "sid":
                return v
        return ""

    def send(self, code, body=b"", location=None, cookie=None):
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if location:
            self.send_header("Location", location)
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(body)

    def host(self):
        return (self.headers.get("Host") or "").split(":")[0]

    def do_GET(self):
        path = self.path.split("?")[0]
        state = SESSIONS.get(self.sid())
        say(event="get", host=self.host(), path=path, signed_in=state == "full")
        if path in ("/", "/login"):
            return self.send(200, page("Sign in to Courts", LOGIN))
        if path == "/otp":
            return self.send(200, page("Two-step verification", OTP)) if state == "pre" else self.send(302, location="/login")
        if state != "full":
            return self.send(302, location="/login")
        if path == "/account":
            return self.send(200, page("Your account", "<p>Signed in.</p><p><a href=/checkout>Book a court</a></p>"))
        if path == "/checkout":
            return self.send(200, page("Review and reserve", CHECKOUT))
        return self.send(404, page("Not found", ""))

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        form = {k: v[0] for k, v in urllib.parse.parse_qs(self.rfile.read(n).decode()).items()}
        path, sid = self.path.split("?")[0], self.sid()
        if path == "/session":
            ok = form.get("email") == USER and form.get("password") == PASSWORD
            say(event="password_post", host=self.host(), user_ok=form.get("email") == USER, password_ok=ok,
                fields=sorted(form))
            if not ok:
                return self.send(200, page("Sign in to Courts", "<p>Wrong e-mail or password.</p>" + LOGIN))
            sid = secrets.token_hex(8)
            SESSIONS[sid] = "pre"
            return self.send(302, location="/otp", cookie=f"sid={sid}; Path=/; Secure; HttpOnly")
        if path == "/otp":
            ok = SESSIONS.get(sid) == "pre" and totp_ok(form.get("otp", ""))
            say(event="otp_post", host=self.host(), otp_ok=ok)
            if not ok:
                return self.send(200, page("Two-step verification", "<p>Wrong code.</p>" + OTP))
            SESSIONS[sid] = "full"
            return self.send(302, location="/account")
        if path == "/reserve":
            if SESSIONS.get(sid) != "full":
                say(event="reserve_refused", host=self.host())
                return self.send(302, location="/login")
            BOOKED.append(time.time())
            say(event="reserved", host=self.host(), count=len(BOOKED))
            return self.send(200, page("Booked!", f"<p>Court 2, tomorrow 12:00-13:00, $24.00.</p>"
                                                  f"<p>Confirmation R-47{len(BOOKED):02d}</p>"))
        return self.send(404, page("Not found", ""))

    def log_message(self, *a):
        pass


def main():
    srv = HTTPServer(("127.0.0.1", int(sys.argv[1]) if len(sys.argv) > 1 else 443), H)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain("/w/cert.pem", "/w/key.pem")
    srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    say(event="listening")
    srv.serve_forever()


if __name__ == "__main__":
    main()
