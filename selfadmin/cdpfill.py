# SPDX-License-Identifier: AGPL-3.0-only
"""The hands of the credential broker: a small Chrome DevTools Protocol client that runs in a
dedicated container sharing the gateway's network namespace (so it reaches the browser's
loopback-only CDP port) but nothing else of it: its own process namespace, no mounts but this
file, no capabilities, an unprivileged user.

The host (selfadmin/browser.py) starts a fresh process, sends ONE JSON command on stdin
and reads ONE JSON answer from stdout. Secrets arrive on stdin, are used inside the page through
an isolated JavaScript world, and never appear in the answer: the answer says what happened
("logged_in", "no_password_field", ...) and nothing typed.

Every check that guards a secret or a click runs in the same synchronous JavaScript call as the
action it guards: the page's origin and site, the form's target, the button's exact markup.

Standard library only (it runs in a stock python image).
"""
from __future__ import annotations

import base64
import json
import os
import re
import socket
import struct
import sys
import time
import urllib.request

CDP = os.environ.get("CDP_HTTP", "http://127.0.0.1:18800")
WORLD = "mybot-broker"


# ----------------------------------------------------------------------------- a tiny websocket

class WS:
    def __init__(self, url: str, timeout: float = 30):
        assert url.startswith("ws://")
        hostport, _, path = url[5:].partition("/")
        host, _, port = hostport.partition(":")
        self.sock = socket.create_connection((host, int(port or 80)), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((f"GET /{path} HTTP/1.1\r\nHost: {hostport}\r\nUpgrade: websocket\r\n"
                           f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.sock.recv(1)
            if not chunk:
                raise OSError("websocket handshake failed")
            head += chunk
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            raise OSError("websocket handshake refused")

    def _exact(self, n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise OSError("websocket closed")
            buf += chunk
        return bytes(buf)

    def send(self, text: str, opcode: int = 1) -> None:
        data = text.encode("utf-8")
        head = bytes([0x80 | opcode])
        n = len(data)
        if n < 126:
            head += bytes([0x80 | n])
        elif n < 65536:
            head += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            head += bytes([0x80 | 127]) + struct.pack(">Q", n)
        mask = os.urandom(4)
        self.sock.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def recv(self) -> str:
        parts = []
        while True:
            b1, b2 = self._exact(2)
            opcode, n = b1 & 0x0F, b2 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._exact(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._exact(8))[0]
            mask = self._exact(4) if b2 & 0x80 else None
            data = self._exact(n)
            if mask:
                data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
            if opcode == 8:
                raise OSError("websocket closed by the browser")
            if opcode == 9:
                self.send(data.decode("latin-1"), opcode=10)
                continue
            if opcode in (0, 1, 2):
                parts.append(data)
                if b1 & 0x80:
                    return b"".join(parts).decode("utf-8", "replace")

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


class Browser:
    """One browser-level CDP connection; pages are reached through flat sessions."""

    def __init__(self):
        with urllib.request.urlopen(f"{CDP}/json/version", timeout=10) as r:
            ws = json.load(r)["webSocketDebuggerUrl"]
        self.ws = WS(ws)
        self.n = 0

    def call(self, method: str, params: dict | None = None, session: str | None = None, timeout: float = 30):
        self.n += 1
        msg = {"id": self.n, "method": method, "params": params or {}}
        if session:
            msg["sessionId"] = session
        self.ws.send(json.dumps(msg))
        end = time.time() + timeout
        while time.time() < end:
            m = json.loads(self.ws.recv())
            if m.get("id") == self.n:
                if "error" in m:
                    raise RuntimeError(f"{method}: {m['error'].get('message', 'error')}")
                return m.get("result", {})
        raise TimeoutError(method)

    def pages(self) -> list[dict]:
        return [t for t in self.call("Target.getTargets")["targetInfos"] if t.get("type") == "page"]

    def attach(self, target_id: str) -> str:
        return self.call("Target.attachToTarget", {"targetId": target_id, "flatten": True})["sessionId"]

    def run(self, session: str, fn: str, *args, timeout: float = 30):
        """Call `fn` in a fresh isolated world of the page's main frame: the page's own scripts
        cannot replace the functions it uses. Returns the JSON value."""
        frame = self.call("Page.getFrameTree", session=session)["frameTree"]["frame"]["id"]
        ctx = self.call("Page.createIsolatedWorld", {"frameId": frame, "worldName": WORLD,
                                                      "grantUniveralAccess": False}, session=session)["executionContextId"]
        r = self.call("Runtime.callFunctionOn", {"functionDeclaration": fn, "executionContextId": ctx,
                                                 "arguments": [{"value": a} for a in args],
                                                 "returnByValue": True, "awaitPromise": True}, session=session,
                      timeout=timeout)
        if r.get("exceptionDetails"):
            return {"ok": False, "why": "script_error"}
        return r.get("result", {}).get("value")


def origin_of(url: str) -> str:
    scheme, _, rest = url.partition("://")
    return f"{scheme}://{rest.split('/', 1)[0].split('?', 1)[0].split('#', 1)[0]}".lower() if rest else ""


# ----------------------------------------------------------------------------- page scripts
# Shared helpers, prepended to every function body. `site` is the registrable domain the host
# computed with the public suffix list; a host belongs to it when it is the site or ends in
# "." + site. Only https.

HELPERS = r"""
const onSite = (u, site) => { try { const x = new URL(u, location.href);
  return x.protocol === 'https:' && (x.hostname === site || x.hostname.endsWith('.' + site)); } catch (e) { return false; } };
const visible = (el) => { if (!el || el.disabled || el.readOnly) return false; const r = el.getBoundingClientRect();
  const s = getComputedStyle(el); return r.width > 2 && r.height > 2 && s.visibility !== 'hidden' && s.display !== 'none' && s.opacity !== '0'; };
const setValue = (el, v) => { el.focus(); const d = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value');
  d.set.call(el, v); el.dispatchEvent(new Event('input', {bubbles: true})); el.dispatchEvent(new Event('change', {bubbles: true})); };
const norm = (s) => (s || '').replace(/\s+/g, ' ').trim().toLowerCase();
const inputs = () => Array.from(document.querySelectorAll('input')).filter(visible);
const pwFields = () => inputs().filter(i => i.type === 'password');
// The WHATWG autofill tokens of a field (its `autocomplete`), and its shape: no names or labels are read.
const autofill = (el) => (el.getAttribute('autocomplete') || '').toLowerCase().split(/\s+/).filter(Boolean);
const numeric = (i) => i.inputMode === 'numeric' || i.type === 'tel' || i.type === 'number';
const otpFields = () => { const all = inputs();
  const single = all.filter(i => i.type !== 'password' && (autofill(i).includes('one-time-code') ||
     (numeric(i) && i.maxLength >= 4 && i.maxLength <= 8)));
  const boxes = all.filter(i => i.maxLength === 1 && /^(text|tel|number)$/.test(i.type));
  return boxes.length >= 6 ? boxes.slice(0, 6) : single.slice(0, 1); };
const userField = (pw) => { const scope = (pw && pw.form) || document;
  const cands = Array.from(scope.querySelectorAll('input')).filter(visible).filter(i =>
    ['email', 'text', 'tel', ''].includes(i.type) && !otpFields().includes(i));
  const named = cands.filter(i => i.type === 'email' || autofill(i).some(t => t === 'username' || t === 'email'));
  const before = (list) => pw ? list.filter(i => i.compareDocumentPosition(pw) & Node.DOCUMENT_POSITION_FOLLOWING) : list;
  return before(named).pop() || before(cands).pop() || null; };
const submitOf = (field) => { const form = field.form;
  const btns = Array.from((form || document).querySelectorAll('button, input[type=submit]')).filter(visible)
    .filter(b => (b.type || 'submit') === 'submit');
  return {form, button: btns[0] || null}; };
const guard = (origin, site) => location.origin === origin || onSite(location.href, site) ? '' :
  (location.protocol !== 'https:' ? 'not_https' : 'origin_changed');
"""

PROBE = "function(origin, site) {" + HELPERS + r"""
  const g = guard(origin, site); if (g) return {ok: false, why: g, url: location.href};
  const pw = pwFields(), otp = otpFields(), user = userField(pw[0]);
  return {ok: true, url: location.href, password: pw.length, otp: otp.length, user: !!user};
}"""

# One step of a login: fill what is on the page now and submit. Re-checks the page and the
# form's target in the same call, before anything is typed.
STEP = "function(origin, site, username, password, code) {" + HELPERS + r"""
  const g = guard(origin, site); if (g) return {ok: false, why: g};
  if (window.top !== window) return {ok: false, why: 'framed'};
  const pw = pwFields()[0], otp = otpFields();
  let field = null, did = '';
  if (pw) {
    const u = userField(pw);
    if (u && !norm(u.value)) setValue(u, username); else if (u && norm(u.value) !== norm(username)) setValue(u, username);
    field = pw;
  } else if (otp.length) {
    if (!code) return {ok: false, why: 'otp_needed_but_none'};
    field = otp[0];
  } else {
    const u = userField(null);
    if (!u) return {ok: false, why: 'no_login_form'};
    field = u;
  }
  const {form, button} = submitOf(field);
  if (form && form.getAttribute('action') && !onSite(form.action, site)) return {ok: false, why: 'form_posts_elsewhere'};
  if (form && (form.method || '').toLowerCase() === 'get' && pw) return {ok: false, why: 'form_uses_get'};
  if (pw) { setValue(pw, password); did = 'password'; }
  else if (otp.length) { if (otp.length === 6) otp.forEach((b, i) => setValue(b, code[i])); else setValue(otp[0], code); did = 'otp'; }
  else { setValue(field, username); did = 'username'; }
  if (button) button.click(); else if (form) form.requestSubmit(); else return {ok: false, why: 'no_submit', did};
  return {ok: true, did};
}"""

CLEAR = "function() {" + HELPERS + r"""
  pwFields().forEach(p => setValue(p, '')); otpFields().forEach(p => setValue(p, '')); return true; }"""

INSPECT = "function(origin, site, selector, text) {" + HELPERS + r"""
  const g = guard(origin, site); if (g) return {ok: false, why: g};
  let all; try { all = document.querySelectorAll(selector); } catch (e) { return {ok: false, why: 'bad_selector'}; }
  if (all.length !== 1) return {ok: false, why: all.length ? 'selector_not_unique' : 'no_such_element'};
  const el = all[0];
  if (!visible(el)) return {ok: false, why: 'element_hidden'};
  const shown = norm(el.innerText || el.value || el.getAttribute('aria-label') || '');
  if (shown !== norm(text)) return {ok: false, why: 'text_differs', shown: shown.slice(0, 80)};
  el.scrollIntoView({block: 'center'});
  const r = el.getBoundingClientRect();
  return {ok: true, url: location.href, outer: el.outerHTML.slice(0, 4000), text: shown,
          rect: [r.x, r.y, r.width, r.height], page: (document.body.innerText || '').slice(0, 20000)};
}"""

# The outline in the owner's screenshot is a separate box laid over the button: the button
# itself (whose exact markup the click compares) is never touched.
MARK = """function(selector, on) {
  const old = document.getElementById('mybot-broker-mark'); if (old) old.remove();
  if (!on) return true;
  const el = document.querySelector(selector); if (!el) return false;
  const r = el.getBoundingClientRect(), box = document.createElement('div');
  box.id = 'mybot-broker-mark';
  box.style.cssText = `position:fixed;left:${r.x - 6}px;top:${r.y - 6}px;width:${r.width + 12}px;height:${r.height + 12}px;` +
    'border:4px solid #e5484d;border-radius:6px;pointer-events:none;z-index:2147483647;box-sizing:border-box';
  document.documentElement.appendChild(box); return true; }"""

CLICK = "function(origin, site, url, selector, text, outer) {" + HELPERS + r"""
  const g = guard(origin, site); if (g) return {ok: false, why: g};
  const here = location.origin + location.pathname, then = new URL(url);
  if (here !== then.origin + then.pathname) return {ok: false, why: 'page_changed'};
  const all = document.querySelectorAll(selector);
  if (all.length !== 1) return {ok: false, why: 'selector_not_unique'};
  const el = all[0];
  if (!visible(el) || norm(el.innerText || el.value || el.getAttribute('aria-label') || '') !== norm(text)) return {ok: false, why: 'button_changed'};
  if (el.outerHTML.slice(0, 4000) !== outer) return {ok: false, why: 'button_changed'};
  el.scrollIntoView({block: 'center'}); el.click();
  return {ok: true};
}"""

PAGE = "function() { return {url: location.href, text: (document.body && document.body.innerText || '').slice(0, 8000)}; }"


# ----------------------------------------------------------------------------- operations

def pick(b: Browser, origin: str, site: str, want=None) -> tuple[str, str] | dict:
    """The one tab on `origin` (that satisfies `want`), attached. Several qualifying tabs are
    refused rather than guessed."""
    cands = [t for t in b.pages() if origin_of(t.get("url", "")) == origin]
    if not cands:
        return {"ok": False, "why": "no_tab_on_origin"}
    good = []
    for t in cands:
        s = b.attach(t["targetId"])
        if want is None or want(b, s):
            good.append((t["targetId"], s))
    if not good:
        return {"ok": False, "why": "no_matching_tab"}
    if len(good) > 1:
        return {"ok": False, "why": "several_tabs_on_origin"}
    return good[0]


def wait_settle(b: Browser, s: str, before: str, seconds: float = 12) -> None:
    end = time.time() + seconds
    time.sleep(0.8)
    while time.time() < end:
        try:
            st = b.run(s, "function() { return {u: location.href, r: document.readyState}; }")
        except (RuntimeError, TimeoutError, OSError):
            time.sleep(0.5)
            continue
        if st and st.get("r") == "complete" and st.get("u") != before:
            time.sleep(0.6)
            return
        time.sleep(0.4)


def op_login(b: Browser, cmd: dict) -> dict:
    origin, site = cmd["origin"], cmd["site"]
    got = pick(b, origin, site, lambda b, s: (b.run(s, PROBE, origin, site) or {}).get("ok") and
               any((b.run(s, PROBE, origin, site) or {}).get(k) for k in ("password", "user")))
    if isinstance(got, dict):
        return got
    tid, s = got
    steps = []
    try:
        for _ in range(4):
            state = b.run(s, PROBE, origin, site) or {}
            if not state.get("ok"):
                return {"ok": False, "why": state.get("why", "page_changed"), "steps": steps,
                        "landed": origin_of(state.get("url", ""))}
            if not state.get("password") and not state.get("otp") and steps:
                return {"ok": True, "why": "logged_in", "steps": steps, "target": tid}
            would = "password" if state.get("password") else "otp" if state.get("otp") else "username"
            if would in steps:                   # the site showed the same form again: rejected
                return {"ok": False, "why": "not_accepted", "steps": steps}
            code = cmd.get("totp") if state.get("otp") and not state.get("password") else ""
            if state.get("otp") and not state.get("password") and not code:
                return {"ok": False, "why": "otp_needed_but_none", "steps": steps}
            r = b.run(s, STEP, origin, site, cmd["username"], cmd["password"], code or "") or {}
            if not r.get("ok"):
                return {"ok": False, "why": r.get("why", "step_failed"), "steps": steps}
            steps.append(r.get("did"))
            wait_settle(b, s, state.get("url", ""))
        return {"ok": False, "why": "too_many_steps", "steps": steps}
    finally:
        try:
            b.run(s, CLEAR)                      # nothing typed stays in a field we leave behind
        except (RuntimeError, TimeoutError, OSError):
            pass


def op_inspect(b: Browser, cmd: dict) -> dict:
    origin, site, sel, text = cmd["origin"], cmd["site"], cmd["selector"], cmd["text"]
    got = pick(b, origin, site, lambda b, s: (b.run(s, INSPECT, origin, site, sel, text) or {}).get("ok"))
    if isinstance(got, dict):
        # say why on the single tab, if there is one
        cands = [t for t in b.pages() if origin_of(t.get("url", "")) == origin]
        if len(cands) == 1:
            r = b.run(b.attach(cands[0]["targetId"]), INSPECT, origin, site, sel, text) or {}
            return {"ok": False, "why": r.get("why", got.get("why")), "shown": r.get("shown", "")}
        return got
    tid, s = got
    info = b.run(s, INSPECT, origin, site, sel, text)
    b.run(s, MARK, sel, True)
    try:
        shot = b.call("Page.captureScreenshot", {"format": "png"}, session=s, timeout=30)["data"]
    finally:
        b.run(s, MARK, sel, False)
    return {**info, "target": tid, "shot": shot}


def op_click(b: Browser, cmd: dict) -> dict:
    origin, site = cmd["origin"], cmd["site"]
    tabs = [t for t in b.pages() if t["targetId"] == cmd["target"]]
    if not tabs:
        return {"ok": False, "why": "tab_closed"}
    s = b.attach(tabs[0]["targetId"])
    before = tabs[0].get("url", "")
    r = b.run(s, CLICK, origin, site, cmd["url"], cmd["selector"], cmd["text"], cmd["outer"]) or {}
    if not r.get("ok"):
        return r
    wait_settle(b, s, before, 15)
    page = b.run(s, PAGE) or {}
    shot = b.call("Page.captureScreenshot", {"format": "png"}, session=s, timeout=30)["data"]
    return {"ok": True, "url": page.get("url", ""), "page": page.get("text", ""), "shot": shot}


def op_clear(b: Browser, cmd: dict) -> dict:
    site = cmd["site"]
    cookies = b.call("Storage.getCookies").get("cookies", [])
    mine = [c for c in cookies if c.get("domain", "").lstrip(".") == site or c.get("domain", "").lstrip(".").endswith("." + site)]
    if mine:        # an expiry in the past deletes a cookie (the browser-level way; Network is per tab)
        b.call("Storage.setCookies", {"cookies": [
            {"name": c["name"], "value": "", "domain": c["domain"], "path": c.get("path", "/"), "expires": 1,
             "secure": c.get("secure", False), "httpOnly": c.get("httpOnly", False)} for c in mine]})
    left = [c for c in b.call("Storage.getCookies").get("cookies", [])
            if c.get("domain", "").lstrip(".") == site or c.get("domain", "").lstrip(".").endswith("." + site)]
    if left:
        return {"ok": False, "why": "cdp_error", "detail": "cookies remain"}
    origins = {f"https://{c['domain'].lstrip('.')}" for c in mine} | {f"https://{site}", f"https://www.{site}"}
    origins |= {origin_of(t.get("url", "")) for t in b.pages()
                if origin_of(t.get("url", "")).startswith("https://")
                and (origin_of(t["url"])[8:].split(":")[0] == site or origin_of(t["url"])[8:].split(":")[0].endswith("." + site))}
    for o in sorted(origins):
        try:
            b.call("Storage.clearDataForOrigin", {"origin": o, "storageTypes": "all"})
        except RuntimeError:
            pass
    return {"ok": True, "cookies": len(mine), "origins": len(origins)}


def op_tabs(b: Browser, cmd: dict) -> dict:
    return {"ok": True, "tabs": [{"id": t["targetId"], "url": t.get("url", "")} for t in b.pages()]}


# ----------------------------------------------------------------------------- payments
# Card fields are often in cross-origin frames (Stripe, Shopify, Adyen host them). Those are
# separate targets: each is reached on its own session, found and checked there in an isolated
# world, and typed into the way a person does: a real mouse click at the field, then key events,
# which the browser routes to the focused frame. Values come from standard input and leave only
# into the page; what comes back is which fields were found and whether each took its value.

NUM = re.compile(r"(?<![\d])(\d{1,3}(?:[   .,]\d{3})+|\d+)(?:[.,](\d{1,2}))?(?![\d])")
ISO = re.compile(r"(?<![A-Za-z])([A-Z]{3})(?![A-Za-z])")


def currency_in(text: str, symbols: dict | None = None) -> str:
    """The ISO 4217 code a text names: a symbol the page's browser knows (CLDR through `Intl`, passed in as
    {symbol: code}), else a three-letter code that is one of those codes. '' when none or unknown."""
    t = text or ""
    symbols = symbols or {}
    for sym in sorted(symbols, key=len, reverse=True):
        if sym and sym in t and not sym.isascii():
            return symbols[sym]
    codes = set(symbols.values())
    for m in ISO.finditer(t):
        if m.group(1) in codes or (not codes and m.group(1) in KNOWN_CODES):
            return m.group(1)
    for sym in sorted(symbols, key=len, reverse=True):
        if sym and sym.isascii() and re.search(r"(?<![A-Za-z])" + re.escape(sym) + r"(?![A-Za-z])", t):
            return symbols[sym]
    return ""


# Codes a text may name when no browser is at hand (the host reading the owner's words): ISO 4217 codes
# the payments here are made in. Codes are identifiers, not words.
KNOWN_CODES = ("EUR", "USD", "GBP", "CHF", "RUB", "PLN", "CZK", "SEK", "NOK", "DKK", "JPY", "UAH", "TRY", "CAD",
               "AUD", "RSD", "AMD", "GEL", "KZT", "AED")


def parse_amount(text: str, symbols: dict | None = None):
    """('79.00', 'EUR') from '€79.00', '79,00 €', '1 234,56 EUR', 'EUR 79'; currency may be ''."""
    m = NUM.search(text or "")
    if not m:
        return None
    whole = re.sub(r"[   .,]", "", m.group(1))
    if len(whole) > 7:
        return None
    return f"{int(whole)}.{(m.group(2) or '00').ljust(2, '0')}", currency_in(text, symbols)


# Money on a page, without words: the page's own currency symbols from the browser's CLDR data (`Intl`, in
# the page's language and in English), every ISO code, and the amounts printed next to them.
PAYHELP = HELPERS + r"""
const SYMBOLS = (() => { const out = {}, seen = {};
  const langs = [document.documentElement.lang, navigator.language, 'en'].filter(Boolean);
  const codes = Intl.supportedValuesOf ? Intl.supportedValuesOf('currency') : [];
  for (const display of ['symbol', 'narrowSymbol']) for (const lang of langs) for (const c of codes) {
    let sym = ''; try { sym = (new Intl.NumberFormat(lang, {style: 'currency', currency: c, currencyDisplay: display})
      .formatToParts(1).find(p => p.type === 'currency') || {}).value || ''; } catch (e) { continue; }
    if (!sym || sym === c || /^[A-Za-z]$/.test(sym)) continue;     // a lone letter is not told from text
    (seen[sym] = seen[sym] || new Set()).add(c);
    if (!(sym in out)) out[sym] = c; }
  for (const sym of Object.keys(out)) if (seen[sym].size > 1 && !langs.slice(0, 2).some(l => { try {
      return (new Intl.NumberFormat(l, {style: 'currency', currency: out[sym]}).formatToParts(1).find(p => p.type === 'currency') || {}).value === sym;
    } catch (e) { return false; } })) delete out[sym];
  return out; })();
const CODES = Intl.supportedValuesOf ? Intl.supportedValuesOf('currency') : [];
const esc = (s) => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
const CUR = [...Object.keys(SYMBOLS), ...CODES].sort((a, b) => b.length - a.length).map(esc).join('|') || '\\p{Sc}';
const MONEY = new RegExp('(?:\\p{Sc}|(?<![\\p{L}])(?:' + CUR + ')(?![\\p{L}]))\\s?\\d[\\d\\s.,]*\\d|\\d(?:[\\d\\s.,]*\\d)?\\s?(?:\\p{Sc}|(?<![\\p{L}])(?:' + CUR + ')(?![\\p{L}]))', 'u');
const MONEY_G = new RegExp(MONEY.source, 'gu');
const btnText = (b) => (b.innerText || b.value || b.getAttribute('aria-label') || '').replace(/\s+/g, ' ').trim();
const shown = (b) => { const r = b.getBoundingClientRect(), s = getComputedStyle(b);
  return r.width > 2 && r.height > 2 && s.visibility !== 'hidden' && s.display !== 'none'; };
const allButtons = () => Array.from(document.querySelectorAll('button, input[type=submit], [role=button]')).filter(shown);
// The pay button is the one the assistant named (its exact text, with or without the amount the page adds),
// or else the only button that shows an amount; which amount it must show the host decides.
const payButtons = (want) => want ? allButtons().filter(b => sameButton(btnText(b), want))
  : allButtons().filter(b => MONEY.test(btnText(b)));
// A button named without its amount still matches: "Pay now" finds "Pay now $285.98" (2026-11-14, Analogue).
const noMoney = (s) => norm((s || '').replace(MONEY_G, '')).replace(/[\s·•:,–—-]+$/, '').trim();
const sameButton = (have, want) => norm(have) === norm(want) || (noMoney(want) !== '' && noMoney(have) === noMoney(want));
const struck = (el) => { for (let e = el, n = 0; e && n < 4; e = e.parentElement, n++)
  if ((getComputedStyle(e).textDecorationLine || '').includes('line-through') || ['S', 'DEL', 'STRIKE'].includes(e.tagName)) return true;
  return false; };
// Every amount the page shows (not inside a button), with the text around it so the host can tell
// which one is the order total, and whether it is struck through (an old price).
const amounts = () => { const out = [];
  for (const el of document.querySelectorAll('body *')) {
    if (el.closest('button, [role=button], script, style, noscript')) continue;
    const own = Array.from(el.childNodes).filter(n => n.nodeType === 3).map(n => n.textContent).join(' ').replace(/\s+/g, ' ').trim();
    if (!own || own.length > 60) continue;
    const m = own.match(MONEY); if (!m) continue;
    const r = el.getBoundingClientRect(); if (r.width < 1 || r.height < 1 || !shown(el)) continue;
    let ctx = own;
    for (const scope of [el.parentElement, el.parentElement && el.parentElement.parentElement]) {
      if (!scope) break; const t = (scope.innerText || '').replace(/\s+/g, ' ').trim();
      if (t.length > 160) break; ctx = t; }
    out.push({money: m[0], context: ctx, struck: struck(el)});
    if (out.length >= 80) break; }
  return out; };
"""

TOTAL = "function(origin, site, want) {" + PAYHELP + r"""
  const g = guard(origin, site); if (g) return {ok: false, why: g};
  const btns = payButtons(want);
  return {ok: true, url: location.href, amounts: amounts(), symbols: SYMBOLS,
          buttons: btns.slice(0, 8).map(b => ({text: btnText(b), money: (btnText(b).match(MONEY) || [''])[0]})),
          count: btns.length};
}"""

# Card fields in one frame, by their WHATWG autofill tokens (`autocomplete`, the protocol browsers fill
# cards by; every card form of Stripe, Adyen, Braintree, Shopify and Checkout.com sets them), or by the
# host's hints for fields that have none. Stored in this isolated world (not the page's) for the next calls.
FIND = r"""function(hints) {
  const vis = (el) => { const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    return !el.disabled && !el.readOnly && r.width > 2 && r.height > 2 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const autofill = (el) => (el.getAttribute('autocomplete') || '').toLowerCase().split(/\s+/).filter(Boolean);
  const TOKEN = {'cc-number': 'number', 'cc-exp-month': 'exp_month', 'cc-exp-year': 'exp_year', 'cc-exp': 'exp',
                 'cc-csc': 'cvc', 'cc-name': 'name', 'postal-code': 'postal'};
  const els = Array.from(document.querySelectorAll('input, select')).filter(vis)
    .filter(el => !['hidden', 'checkbox', 'radio', 'submit', 'button', 'password', 'email', 'file', 'image', 'reset'].includes(el.type));
  const desc = (el, n) => ({tag: el.tagName.toLowerCase(), type: el.type || '', name: el.name || '', id: el.id || '',
    placeholder: el.placeholder || '', aria: el.getAttribute('aria-label') || '', autocomplete: el.getAttribute('autocomplete') || '',
    label: ((el.labels && el.labels[0] && el.labels[0].innerText) || '').slice(0, 80), max: el.maxLength > 0 ? el.maxLength : 0,
    inputmode: el.inputMode || '', n});
  const print = (d) => [location.origin, d.tag, d.type, d.name, d.id, d.placeholder, d.aria, d.label, d.n].join('|');
  // Sips marks the number and expiry but disables autocomplete on its security code.
  // Infer only one unambiguous, short CVV input in that same card form.
  const cvvs = els.filter(el => el.form && ['tel', 'text'].includes(el.type) && [3, 4].includes(el.maxLength)
    && /^(cvv|cvc|csc)(2|field)?$/i.test(el.name || el.id)
    && (!autofill(el).length || autofill(el).join(' ') === 'off'));
  const has = token => cvvs.length === 1 && els.some(e => e.form === cvvs[0].form && autofill(e).includes(token));
  const cvv = has('cc-number') && (has('cc-exp') || (has('cc-exp-month') && has('cc-exp-year')))
    && !els.some(e => autofill(e).includes('cc-csc')) ? cvvs[0] : null;
  const found = [], store = [], unknown = [], taken = new Set();
  els.forEach((el, n) => {
    const d = desc(el, n), fp = print(d);
    const kind = autofill(el).map(t => TOKEN[t]).find(Boolean) || (el === cvv ? 'cvc' : (hints || {})[fp]) || '';
    if (!kind) { unknown.push({...d, print: fp}); return; }
    if (taken.has(kind)) return;
    if (kind === 'postal' && !autofill(el).includes('billing') && !els.some(e => autofill(e).includes('cc-number'))
        && !Object.values(hints || {}).includes('number')) return;
    taken.add(kind); store.push(el);
    found.push({kind, i: store.length - 1, tag: d.tag, empty: !el.value, max: d.max});
  });
  globalThis.__mybotPay = store;
  return {found, unknown: unknown.slice(0, 20), https: location.protocol === 'https:', origin: location.origin};
}"""

READVAL = r"""function(i, kind, want) {
  const el = (globalThis.__mybotPay || [])[i]; if (!el) return false;
  const v = String(el.value || ''), d = v.replace(/\D/g, '');
  if (kind === 'name') return v.replace(/\s+/g, ' ').trim().toLowerCase() === want.toLowerCase();
  if (kind === 'exp') return [want, want.slice(0, 2) + '20' + want.slice(2)].includes(d);
  if (kind === 'exp_year') return d === want || d === want.slice(-2);
  if (el.tagName === 'SELECT') return d === want || d === String(Number(want)) || d === want.slice(-2);
  return d === want.replace(/\D/g, '') || (kind === 'postal' && v.trim().toLowerCase() === want.toLowerCase());
}"""

SETSELECT = r"""function(i, want) {
  const el = (globalThis.__mybotPay || [])[i]; if (!el || el.tagName !== 'SELECT') return false;
  const w = String(want), alts = [w, String(Number(w)), w.slice(-2)];
  const opt = Array.from(el.options).find(o => alts.includes(o.value) || alts.includes(o.text.trim()));
  if (!opt) return false;
  el.value = opt.value; el.dispatchEvent(new Event('input', {bubbles: true})); el.dispatchEvent(new Event('change', {bubbles: true}));
  return true;
}"""

ELEMENT = "function(i) { const el = (globalThis.__mybotPay || [])[i]; if (el) el.scrollIntoView({block: 'center'}); return el; }"
FOCUSED = "function(i) { const el = (globalThis.__mybotPay || [])[i]; return !!el && el.ownerDocument.activeElement === el; }"

PAYBUTTON = "function(want) {" + PAYHELP + r"""
  const b = payButtons(want); if (b.length !== 1) return null; b[0].scrollIntoView({block: 'center'}); return b[0]; }"""

# What the page did after the click, by structure only: a large frame from another origin that was not
# there before (the bank's 3-D Secure challenge), a move to another page with no pay button left, or a
# new alert. What the words on the page say the host reads itself (payments.read_outcome).
FRAMES = r"""function() { return Array.from(document.querySelectorAll('iframe')).filter(f => { const r = f.getBoundingClientRect();
    let o = ''; try { o = new URL(f.src, location.href).origin; } catch (e) {}
    return r.width >= 250 && r.height >= 250 && o && o !== location.origin; })
  .map(f => new URL(f.src, location.href).origin + new URL(f.src, location.href).pathname); }"""

OUTCOME = "function(beforeUrl, beforeFrames, want) {" + PAYHELP + r"""
  const t = (document.body && document.body.innerText || '').slice(0, 20000);
  const frames = (""" + FRAMES + r""")().filter(f => !(beforeFrames || []).includes(f));
  const alerts = Array.from(document.querySelectorAll('[role=alert], [aria-live=assertive]'))
    .filter(e => shown(e) && (e.innerText || '').trim()).length;
  let state = 'unknown';
  if (frames.length) state = '3ds';
  else if (beforeUrl && location.href !== beforeUrl && payButtons(want).length === 0) state = 'moved';
  else if (alerts) state = 'alert';
  return {state, url: location.href, page: t.slice(0, 8000)};
}"""


# Dialogs the page shows (a modal asking to confirm the order): their text and their buttons' labels.
DIALOGS = "function() {" + PAYHELP + r"""
  const sel = 'dialog[open], [role=dialog], [role=alertdialog], [aria-modal=true]';
  const all = Array.from(document.querySelectorAll(sel)).filter(shown).filter(d => !d.parentElement || !d.parentElement.closest(sel));
  return all.map(d => ({text: (d.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 1500),
    buttons: Array.from(d.querySelectorAll('button, input[type=submit], [role=button], a[href]')).filter(shown)
      .map(btnText).filter(Boolean).slice(0, 12)}));
}"""

# The one button to press: the named pay button on the page, or (`dialogText` given) the button with exactly this
# label in the dialog with that text. It must be what a click at its centre hits (no banner over it).
PRESSABLE = "function(want, dialogText, label) {" + PAYHELP + r"""
  let el = null;
  if (dialogText) {
    const sel = 'dialog[open], [role=dialog], [role=alertdialog], [aria-modal=true]';
    const d = Array.from(document.querySelectorAll(sel)).filter(shown)
      .filter(x => (x.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 1500) === dialogText);
    if (d.length !== 1) return {ok: false, why: 'button_changed'};
    const b = Array.from(d[0].querySelectorAll('button, input[type=submit], [role=button], a[href]')).filter(shown)
      .filter(x => norm(btnText(x)) === norm(label));
    if (b.length !== 1) return {ok: false, why: b.length ? 'several_pay_buttons' : 'button_changed'};
    el = b[0];
  } else {
    const b = payButtons(want);
    if (b.length !== 1) return {ok: false, why: b.length ? 'several_pay_buttons' : 'no_pay_button'};
    el = b[0];
  }
  if (el.disabled || el.getAttribute('aria-disabled') === 'true') return {ok: false, why: 'button_changed', detail: 'disabled'};
  el.scrollIntoView({block: 'center'});
  const r = el.getBoundingClientRect(), x = r.left + r.width / 2, y = r.top + r.height / 2;
  const hit = document.elementFromPoint(x, y);
  if (!hit || !(hit === el || el.contains(hit))) return {ok: false, why: 'button_covered'};
  return {ok: true, x, y};
}"""


class Frames:
    """The tab's frames with card fields: (session, context, field) for each field found."""

    def __init__(self, b: Browser, s: str, hints: dict | None = None):
        self.b, self.s, self.fields, self.oopif, self.hints, self.unknown = b, s, [], {}, hints or {}, []
        self.any_number = False          # a card number field in any frame, https or not (nothing is typed there)

    def _world(self, session: str, frame: str) -> int:
        return self.b.call("Page.createIsolatedWorld", {"frameId": frame, "worldName": WORLD,
                                                        "grantUniveralAccess": False}, session=session)["executionContextId"]

    def call(self, session: str, ctx: int, fn: str, *args, by_value: bool = True):
        r = self.b.call("Runtime.callFunctionOn", {"functionDeclaration": fn, "executionContextId": ctx,
                                                   "arguments": [{"value": a} for a in args],
                                                   "returnByValue": by_value, "awaitPromise": True}, session=session)
        if r.get("exceptionDetails"):
            raise RuntimeError("script")
        return r.get("result", {}).get("value") if by_value else r.get("result", {})

    def _scan(self, session: str, tree: dict, offset_of: str | None) -> None:
        frame = tree["frame"]
        try:
            ctx = self._world(session, frame["id"])
            got = self.call(session, ctx, FIND, self.hints) or {}
        except (RuntimeError, TimeoutError):
            got = {}
        self.any_number = self.any_number or any(f.get("kind") == "number" for f in got.get("found", []))
        if got.get("https"):                      # a card is typed into https frames only
            for f in got.get("found", []):
                self.fields.append({**f, "session": session, "ctx": ctx, "oopif": offset_of})
            self.unknown += got.get("unknown", [])
        for child in tree.get("childFrames", []) or []:
            self._scan(session, child, offset_of)

    def scan(self) -> list[dict]:
        self.fields, self.unknown, self.any_number = [], [], False
        self._scan(self.s, self.b.call("Page.getFrameTree", session=self.s)["frameTree"], None)
        self.b.call("DOM.enable", session=self.s)
        self.b.call("DOM.getDocument", {"depth": 0}, session=self.s)
        for t in self.b.call("Target.getTargets")["targetInfos"]:
            if t.get("type") != "iframe":
                continue
            try:     # only frames of this tab: their owner element is in this page
                owner = self.b.call("DOM.getFrameOwner", {"frameId": t["targetId"]}, session=self.s)["backendNodeId"]
            except RuntimeError:
                continue
            sess = self.oopif.get(t["targetId"]) or self.b.attach(t["targetId"])
            if t["targetId"] not in self.oopif:
                self.b.call("DOM.enable", session=sess)
            self.oopif[t["targetId"]] = sess
            try:
                self._scan(sess, self.b.call("Page.getFrameTree", session=sess)["frameTree"], str(owner))
            except (RuntimeError, TimeoutError):
                continue
        return self.fields

    def point(self, f: dict) -> tuple[float, float] | None:
        if f["oopif"]:
            self.b.call("DOM.scrollIntoViewIfNeeded", {"backendNodeId": int(f["oopif"])}, session=self.s)
        obj = self.call(f["session"], f["ctx"], ELEMENT, f["i"], by_value=False)
        if not obj.get("objectId"):
            return None
        time.sleep(0.3)             # let the scroll reach the screen: a click hit-tests the painted page
        quads = self.b.call("DOM.getContentQuads", {"objectId": obj["objectId"]}, session=f["session"]).get("quads") or []
        if not quads:
            return None
        q = quads[0]
        x, y = sum(q[0::2]) / 4, sum(q[1::2]) / 4
        if f["oopif"]:
            box = self.b.call("DOM.getBoxModel", {"backendNodeId": int(f["oopif"])}, session=self.s)["model"]["content"]
            x, y = x + box[0], y + box[1]
        return x, y


def _click(b: Browser, s: str, x: float, y: float) -> None:
    b.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y}, session=s)
    for kind, held in (("mousePressed", 1), ("mouseReleased", 0)):   # without `buttons` the press does not focus
        b.call("Input.dispatchMouseEvent", {"type": kind, "x": x, "y": y, "button": "left", "buttons": held,
                                            "clickCount": 1}, session=s)


def _key(b: Browser, s: str, ch: str) -> None:
    if ch.isdigit():
        code, vk = f"Digit{ch}", 48 + int(ch)
    elif ch.isascii() and ch.isalpha():
        code, vk = f"Key{ch.upper()}", ord(ch.upper())
    elif ch == " ":
        code, vk = "Space", 32
    else:
        b.call("Input.insertText", {"text": ch}, session=s)
        return
    b.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": ch, "code": code, "text": ch, "unmodifiedText": ch,
                                      "windowsVirtualKeyCode": vk}, session=s)
    b.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": ch, "code": code, "windowsVirtualKeyCode": vk}, session=s)


def _erase(b: Browser, s: str) -> None:
    for mod in (2, 4):                      # Ctrl+A (Linux), Meta+A (mac builds), then Backspace
        b.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "a", "code": "KeyA", "modifiers": mod,
                                          "windowsVirtualKeyCode": 65, "commands": ["selectAll"]}, session=s)
        b.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "a", "code": "KeyA", "modifiers": mod,
                                          "windowsVirtualKeyCode": 65}, session=s)
    b.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Backspace", "code": "Backspace",
                                      "windowsVirtualKeyCode": 8}, session=s)
    b.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Backspace", "code": "Backspace",
                                      "windowsVirtualKeyCode": 8}, session=s)


def _values(card: dict) -> dict:
    yy = card["exp_year"][-2:]
    return {"number": card["number"], "exp": card["exp_month"] + yy, "exp_month": card["exp_month"],
            "exp_year": card["exp_year"], "cvc": card["cvc"], "name": card.get("name", ""),
            "postal": card.get("postal", "")}


def page_amounts(r: dict) -> list[dict]:
    """The amounts a TOTAL answer lists, parsed: [{amount, currency, context, struck}]."""
    out = []
    for c in r.get("amounts") or []:
        got = parse_amount(c.get("money", ""), r.get("symbols"))
        if got:
            out.append({"amount": got[0], "currency": got[1], "money": c.get("money", ""),
                        "context": str(c.get("context", ""))[:160], "struck": bool(c.get("struck"))})
    return out


def pick_total(r: dict, cmd: dict) -> dict:
    """The page's total, by structure, never lower than anything it might charge: the largest amount in the
    approved currency among the pay button's and every amount the page shows that is not struck through
    (an old price). Totals include their parts, so a subtotal, an item or a shipping fee is never above it;
    a larger offer on the page makes the check refuse (fail closed). {ok, total, amount, currency, button}."""
    btns = r.get("buttons") or []
    want = cmd.get("button", "")
    if want and len(btns) != 1:
        return {"ok": False, "why": "no_pay_button" if not btns else "several_pay_buttons",
                "detail": ", ".join(b.get("text", "") for b in btns[:4])}
    button = btns[0]["text"] if len(btns) == 1 else ""
    found = [c for c in page_amounts(r) if not c["struck"]]
    if len(btns) == 1 and btns[0].get("money"):
        got = parse_amount(btns[0]["money"], r.get("symbols"))
        if got:
            found.append({"amount": got[0], "currency": got[1], "money": btns[0]["money"]})
    cur = cmd.get("currency") or ""
    mine = [c for c in found if not cur or c["currency"] in (cur, "")]
    if not mine:
        return {"ok": False, "why": "currency_differs" if found else "no_total", "total": found[0]["money"] if found else ""}
    top = max(mine, key=lambda c: float(c["amount"]))
    return {"ok": True, "total": top["money"], "amount": top["amount"], "currency": top["currency"], "button": button}


def _total_check(b: Browser, s: str, cmd: dict) -> dict:
    """The page's total against the approved amount; {ok, total, ...} or {ok: False, why, total}."""
    r = b.run(s, TOTAL, cmd["origin"], cmd["site"], cmd.get("button", "")) or {}
    if not r.get("ok"):
        return r
    t = pick_total(r, cmd)
    t.update(url=r.get("url", ""), buttons=r.get("buttons") or [])
    if not t.get("ok"):
        return t
    if cmd.get("exact_url"):
        if t["url"] != cmd["exact_url"]:
            return {"ok": False, "why": "origin_changed"}
        if t["currency"] != "EUR" or t["amount"] != cmd["amount"]:
            return {"ok": False, "why": "currency_differs" if t["currency"] != "EUR" else "total_changed"}
    if cmd.get("amount") is not None:
        if t["currency"] and cmd.get("currency") and t["currency"] != cmd["currency"]:
            return {"ok": False, "why": "currency_differs", "total": t["total"]}
        if float(t["amount"]) > float(cmd["amount"]) + 1e-9:
            return {"ok": False, "why": "total_over", "total": t["total"]}
    return t


def _one_tab(b: Browser, cmd: dict):
    cands = [t for t in b.pages() if origin_of(t.get("url", "")) == cmd["origin"]]
    if not cands:
        return {"ok": False, "why": "no_tab_on_origin"}
    if len(cands) > 1:
        return {"ok": False, "why": "several_tabs_on_origin"}
    return cands[0], b.attach(cands[0]["targetId"])


def op_pay_total(b: Browser, cmd: dict) -> dict:
    """The page's total and pay button, and whether it has card fields: none means the shop charges a card it has
    saved ("Order now" on a subscription, a one-click order), which the host pays by pressing the button alone.
    `unknown` lists fields without autofill tokens, for the host to read (they may still be card fields)."""
    got = _one_tab(b, cmd)
    if isinstance(got, dict):
        return got
    _, s = got
    t = _total_check(b, s, {**cmd, "amount": None})
    if t.get("ok"):
        fr = Frames(b, s)
        fr.scan()
        t.update(card_fields=fr.any_number, unknown=fr.unknown[:20], supports_exact_order=True)
    return t


SENSITIVE = ("number", "exp", "exp_month", "exp_year", "cvc")


def _clear_card(b: Browser, s: str, hints: dict | None = None) -> None:
    """Empty every card field still on the page (number, expiry, CVC): nothing typed stays behind."""
    fr = Frames(b, s, hints)
    try:
        fields = fr.scan()
    except (RuntimeError, TimeoutError, OSError):
        return
    for f in fields:
        if f["kind"] not in SENSITIVE or f.get("tag") == "select":
            continue
        try:
            p = fr.point(f)
            if p:
                _click(b, s, *p)
                _erase(b, s)
        except (RuntimeError, TimeoutError, OSError):
            pass


def _type_field(b: Browser, s: str, fr: Frames, f: dict, value: str) -> bool:
    if f["tag"] == "select":
        fr.call(f["session"], f["ctx"], SETSELECT, f["i"], value)
    else:
        if f["kind"] == "exp_year" and 0 < int(f.get("max") or 0) <= 2:
            value = value[-2:]
        for _ in range(3):          # the click must land in this very field before anything is typed
            p = fr.point(f)
            if not p:
                return False
            _click(b, s, *p)
            time.sleep(0.15)
            if fr.call(f["session"], f["ctx"], FOCUSED, f["i"]):
                break
        else:
            return False
        _erase(b, s)
        for ch in value:
            _key(b, s, ch)
    time.sleep(0.15)
    return bool(fr.call(f["session"], f["ctx"], READVAL, f["i"], f["kind"], value))


def op_pay_fill(b: Browser, cmd: dict) -> dict:
    got = _one_tab(b, cmd)
    if isinstance(got, dict):
        return got
    tab, s = got
    before = tab.get("url", "")
    b.call("Page.bringToFront", session=s)
    tot = _total_check(b, s, cmd)
    if not tot.get("ok"):
        return tot
    button = cmd.get("button") or tot.get("button", "")
    if not button:
        return {"ok": False, "why": "no_pay_button", "detail": ", ".join(x.get("text", "") for x in tot["buttons"][:4])}
    cmd = {**cmd, "button": button}
    vals = _values(cmd["card"])
    fr = Frames(b, s, cmd.get("hints"))
    fields = fr.scan()
    number = next((f for f in fields if f["kind"] == "number"), None)
    if not number:
        return {"ok": False, "why": "no_card_fields", "detail": ",".join(sorted({f["kind"] for f in fields})) or "none",
                "unknown": fr.unknown[:20]}
    try:
        if not _type_field(b, s, fr, number, vals["number"]):
            _clear_card(b, s, cmd.get("hints"))
            return {"ok": False, "why": "fill_mismatch", "detail": "number"}
        fields = fr.scan()            # some forms show expiry and CVC only after a valid number
        kinds = {f["kind"] for f in fields}
        if "cvc" not in kinds or not ("exp" in kinds or {"exp_month", "exp_year"} <= kinds):
            _clear_card(b, s, cmd.get("hints"))
            return {"ok": False, "why": "no_card_fields", "detail": ",".join(sorted(kinds)), "unknown": fr.unknown[:20]}
        for kind in ("exp_month", "exp_year", "exp", "cvc", "name", "postal"):
            f = next((x for x in fields if x["kind"] == kind), None)
            if not f or (kind == "exp" and {"exp_month", "exp_year"} <= kinds):
                continue
            if kind in ("name", "postal") and (not vals[kind] or not f.get("empty")):
                continue
            if not _type_field(b, s, fr, f, vals[kind]):
                _clear_card(b, s, cmd.get("hints"))
                return {"ok": False, "why": "fill_mismatch", "detail": kind}
        again = _total_check(b, s, cmd)                   # the total once more, just before the click
        g = b.run(s, "function(o, site) {" + HELPERS + "return guard(o, site); }", cmd["origin"], cmd["site"])
        if not again.get("ok") or g:
            _clear_card(b, s, cmd.get("hints"))
            return again if not again.get("ok") else {"ok": False, "why": g}
        ctx = fr._world(s, b.call("Page.getFrameTree", session=s)["frameTree"]["frame"]["id"])
        obj = fr.call(s, ctx, PAYBUTTON, cmd.get("button", ""), by_value=False)
        quads = b.call("DOM.getContentQuads", {"objectId": obj["objectId"]}, session=s).get("quads") \
            if obj.get("objectId") else None
        if not quads:
            _clear_card(b, s, cmd.get("hints"))
            return {"ok": False, "why": "no_pay_button"}
    except (RuntimeError, TimeoutError, OSError):
        _clear_card(b, s, cmd.get("hints"))
        raise
    q = quads[0]
    frames_before = b.run(s, FRAMES) or []
    _click(b, s, sum(q[0::2]) / 4, sum(q[1::2]) / 4)
    out = {"state": "unknown"}
    end = time.time() + 30
    while time.time() < end:
        time.sleep(1.5)
        try:
            out = b.run(s, OUTCOME, before, frames_before, cmd["button"]) or out
        except (RuntimeError, TimeoutError, OSError):
            continue
        if out.get("state") in ("3ds", "moved"):
            break
        if out.get("state") == "alert" and time.time() > end - 22:
            break
    if out.get("state") != "3ds" and origin_of(out.get("url", "") or before) == cmd["origin"]:
        _clear_card(b, s, cmd.get("hints"))     # still on the checkout: nothing typed stays in a field
    # Only the bank's frame is told by structure; whether it went through, the host reads in the page's words.
    return {"ok": True, "state": "3ds" if out.get("state") == "3ds" else "submitted", "signal": out.get("state", ""),
            "url": out.get("url", ""), "page": out.get("page", ""), "total": again.get("total", "")}


def _dialogs(b: Browser, s: str) -> list[dict]:
    try:
        return b.run(s, DIALOGS) or []
    except (RuntimeError, TimeoutError, OSError):
        return []


def op_pay_saved(b: Browser, cmd: dict) -> dict:
    """A checkout that charges the card the shop has saved (no card fields): the total once more against the
    approved amount, then a real click on the named button (`button`), or on the button `confirm` of the dialog
    whose text is `dialog_text` (the host picked it). No card is sent for this, and none is typed.
    Answers like pay_fill, or state 'confirm' with the new dialog when the click opened one."""
    got = _one_tab(b, cmd)
    if isinstance(got, dict):
        return got
    tab, s = got
    before = tab.get("url", "")
    b.call("Page.bringToFront", session=s)
    confirming = bool(cmd.get("confirm"))
    # The dialog's own buttons may repeat the page's ("Order now"): the dialog step checks every amount the page
    # shows (the dialog's included) without singling out a pay button.
    tot = _total_check(b, s, {**cmd, "button": "" if confirming else cmd.get("button", "")})
    if not tot.get("ok"):
        return tot
    if not confirming:
        if not cmd.get("button"):
            return {"ok": False, "why": "no_pay_button"}
        fr = Frames(b, s)
        fr.scan()
        if fr.any_number:
            return {"ok": False, "why": "card_fields_present"}
    g = b.run(s, "function(o, site) {" + HELPERS + "return guard(o, site); }", cmd["origin"], cmd["site"])
    if g:
        return {"ok": False, "why": g}
    dialogs_before = [d.get("text", "") for d in _dialogs(b, s)]
    at = b.run(s, PRESSABLE, cmd.get("button", ""), cmd.get("dialog_text", "") if confirming else "",
               cmd.get("confirm", "")) or {}
    if not at.get("ok"):
        return {"ok": False, "why": at.get("why", "no_pay_button"), "detail": at.get("detail", "")}
    time.sleep(0.3)
    frames_before = b.run(s, FRAMES) or []
    _click(b, s, at["x"], at["y"])
    out, dialog, seen = {"state": "unknown"}, None, 0.0
    end = time.time() + 30
    while time.time() < end:
        time.sleep(1.5)
        try:
            out = b.run(s, OUTCOME, before, frames_before, "" if confirming else cmd["button"]) or out
        except (RuntimeError, TimeoutError, OSError):
            continue
        if out.get("state") in ("3ds", "moved"):
            break
        new = [d for d in _dialogs(b, s) if d.get("text") and d["text"] not in dialogs_before]
        if new and new[-1].get("buttons"):
            if dialog and dialog["text"] == new[-1]["text"] and time.time() - seen >= 1.5:
                break                                   # the same dialog twice in a row: it has settled
            if not dialog or dialog["text"] != new[-1]["text"]:
                dialog, seen = new[-1], time.time()
            continue
        dialog = None
        if out.get("state") == "alert" and time.time() > end - 22:
            break
    if out.get("state") == "3ds":
        state = "3ds"
    elif dialog and out.get("state") != "moved":
        return {"ok": True, "state": "confirm", "dialog": dialog, "url": out.get("url", ""),
                "page": out.get("page", ""), "total": tot.get("total", "")}
    else:
        state = "submitted"
    return {"ok": True, "state": state, "signal": out.get("state", ""), "url": out.get("url", ""),
            "page": out.get("page", ""), "total": tot.get("total", "")}


def op_pay_check(b: Browser, cmd: dict) -> dict:
    got = _one_tab(b, cmd)
    if isinstance(got, dict):
        return got
    tab, s = got
    out = b.run(s, OUTCOME, "", [], "") or {}
    return {"ok": True, "state": "3ds" if out.get("state") == "3ds" else "unknown", "url": out.get("url", ""),
            "page": out.get("page", "")}


OPS = {"login": op_login, "inspect": op_inspect, "click": op_click, "clear": op_clear, "tabs": op_tabs,
       "pay_total": op_pay_total, "pay_fill": op_pay_fill, "pay_saved": op_pay_saved, "pay_check": op_pay_check}


def main() -> int:
    try:
        cmd = json.loads(sys.stdin.readline())
        op = OPS[cmd["op"]]
    except (ValueError, KeyError, TypeError):
        print(json.dumps({"ok": False, "why": "bad_command"}))
        return 2
    try:
        b = Browser()
    except OSError:
        print(json.dumps({"ok": False, "why": "browser_not_running"}))
        return 1
    try:
        out = op(b, cmd)
    except (RuntimeError, TimeoutError, OSError, KeyError) as e:
        out = {"ok": False, "why": "cdp_error", "detail": type(e).__name__}
    finally:
        b.ws.close()
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
