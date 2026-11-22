# SPDX-License-Identifier: AGPL-3.0-only
"""The hands of the credential broker: a small Chrome DevTools Protocol client that runs in a
throw-away container sharing the gateway's network namespace (so it reaches the browser's
loopback-only CDP port) but nothing else of it: its own process namespace, no mounts but this
file, no capabilities, an unprivileged user.

The host (selfadmin/browser.py) starts it with `docker run -i`, sends ONE JSON command on stdin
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
const otpFields = () => { const all = inputs();
  const single = all.filter(i => i.type !== 'password' && (i.autocomplete === 'one-time-code' ||
     /(otp|totp|2fa|mfa|one.?time|verif|auth.?code|security.?code|^code$)/i.test((i.name || '') + ' ' + (i.id || '')) ));
  const boxes = all.filter(i => i.maxLength === 1 && /^(text|tel|number)$/.test(i.type));
  return boxes.length >= 6 ? boxes.slice(0, 6) : single.slice(0, 1); };
const userField = (pw) => { const scope = (pw && pw.form) || document;
  const cands = Array.from(scope.querySelectorAll('input')).filter(visible).filter(i =>
    ['email', 'text', 'tel', ''].includes(i.type) && !otpFields().includes(i));
  const named = cands.filter(i => i.autocomplete === 'username' || i.type === 'email' || /(user|email|login|account|ident)/i.test((i.name || '') + ' ' + (i.id || '')));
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

CUR_SIGNS = {"€": "EUR", "$": "USD", "£": "GBP", "₽": "RUB", "¥": "JPY", "₴": "UAH", "₺": "TRY", "zł": "PLN",
             "kč": "CZK", "chf": "CHF", "eur": "EUR", "usd": "USD", "gbp": "GBP", "rub": "RUB", "euro": "EUR",
             "euros": "EUR", "евро": "EUR", "руб": "RUB", "рублей": "RUB", "долларов": "USD", "dollars": "USD"}
NUM = re.compile(r"(?<![\d])(\d{1,3}(?:[   .,]\d{3})+|\d+)(?:[.,](\d{1,2}))?(?![\d])")
ISO = ("EUR", "USD", "GBP", "CHF", "RUB", "PLN", "CZK", "SEK", "NOK", "DKK")


def currency_in(text: str) -> str:
    t = (text or "").lower()
    for sign, code in CUR_SIGNS.items():
        if len(sign) == 1 and sign in t:
            return code
    for word in re.findall(r"[a-zа-яё]+", t):
        if word in CUR_SIGNS:
            return CUR_SIGNS[word]
    m = re.search(r"\b([A-Z]{3})\b", text or "")
    return m.group(1) if m and m.group(1) in ISO else ""


def parse_amount(text: str):
    """('79.00', 'EUR') from '€79.00', '79,00 €', '1 234,56 EUR', 'EUR 79'; currency may be ''."""
    m = NUM.search(text or "")
    if not m:
        return None
    whole = re.sub(r"[   .,]", "", m.group(1))
    if len(whole) > 7:
        return None
    return f"{int(whole)}.{(m.group(2) or '00').ljust(2, '0')}", currency_in(text)


PAYHELP = HELPERS + r"""
const PAYWORDS = /\b(pay|pay now|place order|complete (order|purchase|payment)|buy now|confirm (and )?pay|submit order|subscribe)\b|оплатить|заплатить|payer|bezahlen|pagar/i;
const EXPRESS = /shop ?pay|paypal|apple ?pay|google ?pay|g ?pay|klarna|amazon pay|\blink\b|express/i;
const btnText = (b) => norm(b.innerText || b.value || b.getAttribute('aria-label') || '');
const payButtons = (want) => Array.from(document.querySelectorAll('button, input[type=submit], [role=button]'))
  .filter(b => { const r = b.getBoundingClientRect(), s = getComputedStyle(b);
                 return r.width > 2 && r.height > 2 && s.visibility !== 'hidden' && s.display !== 'none'; })
  .filter(b => want ? sameButton(btnText(b), want) : (PAYWORDS.test(btnText(b)) && !EXPRESS.test(btnText(b))));
// A button named without its amount still matches: "Pay now" finds "Pay now $285.98" (2026-11-14, Analogue).
const noMoney = (s) => norm(s).replace(/(?:[€$£₽¥]|\b(?:eur|usd|gbp|chf|rub)\b)\s?\d[\d\s.,]*\d|\d(?:[\d\s.,]*\d)?\s?(?:[€$£₽¥]|\b(?:eur|usd|gbp|chf|rub|руб)\b)/gi, '').replace(/[\s·•:,–—-]+$/, '').trim();
const sameButton = (have, want) => norm(have) === norm(want) || (noMoney(want) !== '' && noMoney(have) === noMoney(want));
const MONEY = /(?:[€$£₽¥]|\b(?:EUR|USD|GBP|CHF|RUB)\b)\s?\d[\d\s.,]*\d|\d(?:[\d\s.,]*\d)?\s?(?:[€$£₽¥]|\b(?:EUR|USD|GBP|CHF|RUB|руб)\b)/i;
const LABEL = /^(order total|grand total|total due|amount due|total to pay|you pay|due today|total|total ttc|итого|к оплате|всего|montant total|gesamtbetrag|summe)\b/i;
const SUB = /sub-?total|sous-total|zwischensumme|промежуточ/i;
const totals = () => { const out = [];
  for (const el of document.querySelectorAll('body *')) {
    const own = Array.from(el.childNodes).filter(n => n.nodeType === 3).map(n => n.textContent).join(' ').replace(/\s+/g, ' ').trim();
    if (!own || own.length > 40 || !LABEL.test(own) || SUB.test(own)) continue;
    const r = el.getBoundingClientRect(); if (r.width < 1 || r.height < 1) continue;
    for (const scope of [el, el.parentElement, el.parentElement && el.parentElement.parentElement]) {
      if (!scope) break;
      const t = (scope.innerText || '').replace(/\s+/g, ' ').trim();
      if (t.length > 120) break;
      const m = t.match(MONEY); if (m) { out.push(m[0]); break; }
    } }
  return out; };
"""

TOTAL = "function(origin, site, want) {" + PAYHELP + r"""
  const g = guard(origin, site); if (g) return {ok: false, why: g};
  const btns = payButtons(want);
  const inButton = btns.length === 1 ? ((btns[0].innerText || btns[0].value || '').match(MONEY) || [''])[0] : '';
  return {ok: true, url: location.href, labels: totals(), button: inButton, buttons: btns.length,
          button_texts: btns.slice(0, 5).map(btnText)};
}"""

# Card fields in one frame. Stored in this isolated world (not the page's) for the next calls.
FIND = r"""function() {
  const vis = (el) => { const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    return !el.disabled && !el.readOnly && r.width > 2 && r.height > 2 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const label = (el) => [el.autocomplete, el.name, el.id, el.placeholder, el.getAttribute('aria-label'),
    el.getAttribute('data-elements-stable-field-name'), el.labels && el.labels[0] && el.labels[0].innerText,
    window.top !== window ? document.title : ''].filter(Boolean).join(' ').toLowerCase();
  const kinds = [
    ['number', /cc-number|card.?num|cardnumber|cc-?num|number.*card|card no|номер карты|numéro de carte|kartennummer|credit.?card|\bpan\b/],
    ['exp_month', /cc-exp-month|exp.?month|expiry.?month|month/],
    ['exp_year', /cc-exp-year|exp.?year|expiry.?year|year/],
    ['exp', /cc-exp|expir|exp.?date|mm.?\/.?yy|valid.?thru|срок|ablauf|\bexp\b/],
    ['cvc', /cc-csc|cvc|cvv|csc|security.?code|card.?code|\bcvn\b|код безопасности|cryptogram/],
    ['name', /cc-name|name.?on.?card|card.?holder|cardholder|ccname|имя.*карт|titulaire/],
    ['postal', /billing.*postal|postal-code|postal|zip|postcode/]];
  const els = Array.from(document.querySelectorAll('input, select')).filter(vis)
    .filter(el => !['hidden', 'checkbox', 'radio', 'submit', 'button', 'password', 'email'].includes(el.type));
  const found = [], used = new Set(), store = [];
  for (const [kind, re] of kinds) {
    const own = els.filter(el => !used.has(el) && re.test(label(el)));
    const strict = own.filter(el => (el.autocomplete || '').includes(kind === 'number' ? 'cc-number' : kind === 'cvc' ? 'cc-csc' : kind === 'name' ? 'cc-name' : kind === 'exp' ? 'cc-exp' : kind === 'postal' ? 'postal' : '§'));
    const el = (strict[0] || own[0]); if (!el) continue;
    if ((kind === 'exp_month' || kind === 'exp_year') && !/exp|cc-/.test(label(el))) continue;
    if (kind === 'postal' && !/billing/.test(label(el)) && !found.some(f => f.kind === 'number')) continue;
    used.add(el); store.push(el);
    found.push({kind, i: store.length - 1, tag: el.tagName.toLowerCase(), empty: !el.value, max: el.maxLength || 0});
  }
  globalThis.__mybotPay = store;
  return {found, https: location.protocol === 'https:', origin: location.origin};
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

OUTCOME = "function(beforeUrl) {" + PAYHELP + r"""
  const text = (document.body && document.body.innerText || '');
  const t = text.slice(0, 20000);
  const frames = Array.from(document.querySelectorAll('iframe')).filter(f => { const r = f.getBoundingClientRect();
    return r.width > 120 && r.height > 120 && /3ds|acs|challenge|authenticat|threeds|three-d|secure/i.test((f.src || '') + ' ' + (f.name || '') + ' ' + (f.title || '')); });
  let state = 'unknown';
  if (/declined|refused|refusée|insufficient funds|card (was|is) (declined|invalid)|payment (failed|was unsuccessful)|could not be processed|отклонен|ошибка оплаты/i.test(t)) state = 'declined';
  else if (frames.length || /3-?d ?secure|authenticate (this |the |your )?(payment|purchase)|confirm (it|the payment|this payment)? ?(in|with) your bank|approve (it |the payment )?(in|on|with) your (bank|app)|verify (it'?s|it is) you|подтвердите (платеж|платёж|оплату)/i.test(t)) state = '3ds';
  else if (/thank you|thanks for your (order|purchase)|order (is )?confirmed|order (number|#|no\.?)|payment (successful|received|complete)|your receipt|merci|спасибо|заказ (оформлен|принят|№)|vielen dank/i.test(t)
           && (location.href !== beforeUrl || payButtons('').length === 0)) state = 'paid';
  return {state, url: location.href, page: t.slice(0, 8000)};
}"""


class Frames:
    """The tab's frames with card fields: (session, context, field) for each field found."""

    def __init__(self, b: Browser, s: str):
        self.b, self.s, self.fields, self.oopif = b, s, [], {}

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
            got = self.call(session, ctx, FIND) or {}
        except (RuntimeError, TimeoutError):
            got = {}
        for f in got.get("found", []):
            if got.get("https"):                  # a card is typed into https frames only
                self.fields.append({**f, "session": session, "ctx": ctx, "oopif": offset_of})
        for child in tree.get("childFrames", []) or []:
            self._scan(session, child, offset_of)

    def scan(self) -> list[dict]:
        self.fields = []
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


def _total_check(b: Browser, s: str, cmd: dict) -> dict:
    """The page's total (the largest amount labelled as total, or in the pay button) against the
    approved amount; {ok, total} or {ok: False, why, total}."""
    r = b.run(s, TOTAL, cmd["origin"], cmd["site"], cmd.get("button", "")) or {}
    if not r.get("ok"):
        return r
    found = [x for x in [*r.get("labels", []), r.get("button", "")] if x and parse_amount(x)]
    if not found:
        return {"ok": False, "why": "no_total", "buttons": r.get("buttons", 0)}
    top = max(found, key=lambda x: float(parse_amount(x)[0]))
    amount, cur = parse_amount(top)
    if cmd.get("amount") is not None:
        if cur and cmd.get("currency") and cur != cmd["currency"]:
            return {"ok": False, "why": "currency_differs", "total": top}
        if float(amount) > float(cmd["amount"]) + 1e-9:
            return {"ok": False, "why": "total_over", "total": top}
    return {"ok": True, "total": top, "url": r.get("url", ""), "buttons": r.get("buttons", 0),
            "button_texts": r.get("button_texts", [])}


def _one_tab(b: Browser, cmd: dict):
    cands = [t for t in b.pages() if origin_of(t.get("url", "")) == cmd["origin"]]
    if not cands:
        return {"ok": False, "why": "no_tab_on_origin"}
    if len(cands) > 1:
        return {"ok": False, "why": "several_tabs_on_origin"}
    return cands[0], b.attach(cands[0]["targetId"])


def op_pay_total(b: Browser, cmd: dict) -> dict:
    got = _one_tab(b, cmd)
    if isinstance(got, dict):
        return got
    _, s = got
    return _total_check(b, s, {**cmd, "amount": None})


SENSITIVE = ("number", "exp", "exp_month", "exp_year", "cvc")


def _clear_card(b: Browser, s: str) -> None:
    """Empty every card field still on the page (number, expiry, CVC): nothing typed stays behind."""
    fr = Frames(b, s)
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
    if tot.get("buttons", 0) != 1:
        return {"ok": False, "why": "no_pay_button" if not tot.get("buttons") else "several_pay_buttons",
                "detail": ", ".join(tot.get("button_texts", [])[:4])}
    vals = _values(cmd["card"])
    fr = Frames(b, s)
    fields = fr.scan()
    number = next((f for f in fields if f["kind"] == "number"), None)
    if not number:
        return {"ok": False, "why": "no_card_fields", "detail": ",".join(sorted({f["kind"] for f in fields})) or "none"}
    try:
        if not _type_field(b, s, fr, number, vals["number"]):
            _clear_card(b, s)
            return {"ok": False, "why": "fill_mismatch", "detail": "number"}
        fields = fr.scan()            # some forms show expiry and CVC only after a valid number
        kinds = {f["kind"] for f in fields}
        if "cvc" not in kinds or not ("exp" in kinds or {"exp_month", "exp_year"} <= kinds):
            _clear_card(b, s)
            return {"ok": False, "why": "no_card_fields", "detail": ",".join(sorted(kinds))}
        for kind in ("exp_month", "exp_year", "exp", "cvc", "name", "postal"):
            f = next((x for x in fields if x["kind"] == kind), None)
            if not f or (kind == "exp" and {"exp_month", "exp_year"} <= kinds):
                continue
            if kind in ("name", "postal") and (not vals[kind] or not f.get("empty")):
                continue
            if not _type_field(b, s, fr, f, vals[kind]):
                _clear_card(b, s)
                return {"ok": False, "why": "fill_mismatch", "detail": kind}
        again = _total_check(b, s, cmd)                   # the total once more, just before the click
        g = b.run(s, "function(o, site) {" + HELPERS + "return guard(o, site); }", cmd["origin"], cmd["site"])
        if not again.get("ok") or g:
            _clear_card(b, s)
            return again if not again.get("ok") else {"ok": False, "why": g}
        ctx = fr._world(s, b.call("Page.getFrameTree", session=s)["frameTree"]["frame"]["id"])
        obj = fr.call(s, ctx, PAYBUTTON, cmd.get("button", ""), by_value=False)
        quads = b.call("DOM.getContentQuads", {"objectId": obj["objectId"]}, session=s).get("quads") \
            if obj.get("objectId") else None
        if not quads:
            _clear_card(b, s)
            return {"ok": False, "why": "no_pay_button"}
    except (RuntimeError, TimeoutError, OSError):
        _clear_card(b, s)
        raise
    q = quads[0]
    _click(b, s, sum(q[0::2]) / 4, sum(q[1::2]) / 4)
    out = {"state": "unknown"}
    end = time.time() + 30
    while time.time() < end:
        time.sleep(1.5)
        try:
            out = b.run(s, OUTCOME, before) or out
        except (RuntimeError, TimeoutError, OSError):
            continue
        if out.get("state") in ("paid", "declined", "3ds"):
            break
    if out.get("state") not in ("paid", "declined") and any(
            t.get("type") == "iframe" and re.search(r"3ds|acs\b|challenge|authenticat|three-?d", t.get("url", ""), re.I)
            for t in b.call("Target.getTargets")["targetInfos"]):
        out["state"] = "3ds"
    if out.get("state") == "declined":
        _clear_card(b, s)
    return {"ok": True, "state": out.get("state") if out.get("state") != "unknown" else "submitted",
            "url": out.get("url", ""), "page": out.get("page", ""), "total": again.get("total", "")}


def op_pay_check(b: Browser, cmd: dict) -> dict:
    got = _one_tab(b, cmd)
    if isinstance(got, dict):
        return got
    tab, s = got
    out = b.run(s, OUTCOME, "") or {}
    return {"ok": True, **out}


OPS = {"login": op_login, "inspect": op_inspect, "click": op_click, "clear": op_clear, "tabs": op_tabs,
       "pay_total": op_pay_total, "pay_fill": op_pay_fill, "pay_check": op_pay_check}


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
