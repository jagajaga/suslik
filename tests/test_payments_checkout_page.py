# SPDX-License-Identifier: AGPL-3.0-only
"""The filler's saved-card payments (selfadmin/cdpfill.py `op_pay_saved`) in a real headless Chrome, against a
local fake checkout: a subscription page that shows its total and an "Order now" button and asks for no card,
because the shop charges the card it keeps.

What the owner must observe: after he approved 79.00 EUR, the button is pressed when the page's total is that
amount, and never when it is higher, covered, or when the page asks for a card after all; a bank challenge and a
confirmation dialog are reported. "Pressed" is measured where it happens: the shop's server receiving the order.

Needs a Chrome or Chromium (PAYMENTS_TEST_CHROME, one on PATH, or Playwright's headless shell); skipped without.
"""
import glob
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from selfadmin import cdpfill  # noqa: E402


def chrome() -> str:
    found = [os.environ.get("PAYMENTS_TEST_CHROME", "")]
    found += [shutil.which(n) or "" for n in ("chromium", "chromium-browser", "google-chrome", "chrome-headless-shell")]
    found += sorted(glob.glob(os.path.expanduser(
        "~/.cache/ms-playwright/chromium_headless_shell-*/chrome-headless-shell-linux64/chrome-headless-shell")))[-1:]
    return next((f for f in found if f and os.access(f, os.X_OK)), "")


pytestmark = pytest.mark.skipif(not chrome(), reason="no Chrome or Chromium for the real-browser checkout")

PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Subscription</title>
<style>body{font:16px sans-serif;margin:40px} button{font-size:18px;padding:10px 24px}
#banner{position:fixed;inset:0;background:rgba(0,0,0,.6);color:#fff;padding:40px}
[role=dialog]{position:fixed;top:30%;left:30%;background:#fff;border:1px solid #333;padding:24px}</style></head>
<body><h1>Subscription #1001</h1>
<p>Example Daily Box, every 24 days</p>
<p><span>Total</span> <span>__TOTAL__</span> + <span>__SHIP__</span> shipping</p>
<p>Payment failed. Next order: 30 November</p>
__CARD__
<button id="order">Order now</button> <button id="skip">Skip</button>
__BANNER__
<script>
const mode = "__MODE__";
const order = () => fetch('/order', {method: 'POST'}).then(() => { location.href = '/thanks'; });
document.getElementById('order').addEventListener('click', () => {
  if (mode === '3ds') { fetch('/order', {method: 'POST'}); const f = document.createElement('iframe');
    f.src = '__BANK__/challenge'; f.width = 400; f.height = 400; document.body.appendChild(f); return; }
  if (mode === 'dialog') { const d = document.createElement('div'); d.setAttribute('role', 'dialog');
    d.setAttribute('aria-modal', 'true');
    d.innerHTML = '<p>Place this order now for €79.00?</p><button id="no">Cancel</button> <button id="yes">Yes, order now</button>';
    document.body.appendChild(d); document.getElementById('yes').addEventListener('click', order);
    document.getElementById('no').addEventListener('click', () => d.remove()); return; }
  order();
});
</script></body></html>"""
THANKS = "<!doctype html><html><body><h1>Thank you!</h1><p>Order #T-1001 · €79.00</p></body></html>"
BANK = "<!doctype html><html><body><p>Approve the payment in your bank app</p></body></html>"


class Shop:
    """The fake shop (and, on another origin, its bank). `orders` counts the orders it received."""

    def __init__(self):
        self.orders, self.mode, self.total, self.card, self.banner = 0, "ok", "€79.00", False, False
        shop = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, body: str):
                data = body.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if self.path.startswith("/thanks"):
                    return self._send(THANKS)
                if self.path.startswith("/challenge"):
                    return self._send(BANK)
                page = (PAGE.replace("__TOTAL__", shop.total).replace("__SHIP__", shop.total[0] + "0.00").replace("__MODE__", shop.mode)
                        .replace("__BANK__", shop.bank_origin)
                        .replace("__CARD__", '<p>Card number <input autocomplete="cc-number" size="20"></p>' if shop.card else "")
                        .replace("__BANNER__", '<div id="banner">We use cookies. <button>Accept</button></div>' if shop.banner else ""))
                self._send(page)

            def do_POST(self):
                if self.path == "/order":
                    shop.orders += 1
                self._send("ok")

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.origin = f"http://127.0.0.1:{self.srv.server_port}"
        self.bank_origin = f"http://localhost:{self.srv.server_port}"          # another origin: the bank's frame
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()


@pytest.fixture(scope="module")
def browser():
    data = tempfile.mkdtemp(prefix="pay-chrome-")
    p = subprocess.Popen([chrome(), "--headless", "--no-sandbox", "--disable-gpu", "--remote-debugging-port=0",
                          f"--user-data-dir={data}", "--window-size=1280,900", "about:blank"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        port_file = os.path.join(data, "DevToolsActivePort")
        for _ in range(100):
            if os.path.exists(port_file) and open(port_file).read().strip():
                break
            time.sleep(0.1)
        port = open(port_file).read().split()[0]
        old, cdpfill.CDP = cdpfill.CDP, f"http://127.0.0.1:{port}"
        yield
        cdpfill.CDP = old
    finally:
        p.terminate()
        try:
            p.wait(10)
        except subprocess.TimeoutExpired:
            p.kill()
        shutil.rmtree(data, ignore_errors=True)


@pytest.fixture
def shop(browser):
    s = Shop()
    yield s
    s.close()


def open_page(shop: Shop):
    """One tab on the shop's subscription page (every other tab closed), loaded."""
    b = cdpfill.Browser()
    for t in b.pages():
        b.call("Target.closeTarget", {"targetId": t["targetId"]})
    b.call("Target.createTarget", {"url": shop.origin + "/subscription"})
    for _ in range(50):
        tabs = [t for t in b.pages() if t.get("url", "").startswith(shop.origin)]
        st = b.run(b.attach(tabs[0]["targetId"]), "function() { return [location.origin, document.readyState]; }") \
            if tabs else None
        if st == [shop.origin, "complete"]:
            break
        time.sleep(0.1)
    return b


def cmd(shop: Shop, **kw) -> dict:
    return {"origin": shop.origin, "site": "127.0.0.1", "amount": "79.00", "currency": "EUR", "button": "Order now", **kw}


def test_the_summary_sees_a_saved_card_checkout(shop):
    r = cdpfill.op_pay_total(open_page(shop), {**cmd(shop), "amount": None})
    assert r["ok"] and r["amount"] == "79.00" and r["currency"] == "EUR" and r["button"] == "Order now", r
    assert r["card_fields"] is False
    shop.card = True
    assert cdpfill.op_pay_total(open_page(shop), {**cmd(shop), "amount": None})["card_fields"] is True


def test_total_matches_order_now_is_pressed(shop):
    r = cdpfill.op_pay_saved(open_page(shop), cmd(shop))
    assert r["ok"] and r["state"] == "submitted" and r["signal"] == "moved", r
    assert "Order #T-1001" in r["page"] and shop.orders == 1


def test_total_higher_than_approved_is_refused_and_nothing_pressed(shop):
    shop.total = "€89.00"
    r = cdpfill.op_pay_saved(open_page(shop), cmd(shop))
    assert r == {"ok": False, "why": "total_over", "total": "€89.00"}
    time.sleep(1)
    assert shop.orders == 0


def test_another_currency_is_refused(shop):
    shop.total = "$79.00"
    r = cdpfill.op_pay_saved(open_page(shop), cmd(shop))
    assert not r["ok"] and r["why"] == "currency_differs" and shop.orders == 0


def test_the_banks_challenge_is_reported_as_3ds(shop):
    shop.mode = "3ds"
    r = cdpfill.op_pay_saved(open_page(shop), cmd(shop))
    assert r["ok"] and r["state"] == "3ds", r
    assert shop.orders == 1


def test_a_confirmation_dialog_is_reported_then_its_button_pressed(shop):
    shop.mode = "dialog"
    b = open_page(shop)
    r = cdpfill.op_pay_saved(b, cmd(shop))
    assert r["ok"] and r["state"] == "confirm", r
    assert r["dialog"]["text"] == "Place this order now for €79.00? Cancel Yes, order now"
    assert r["dialog"]["buttons"] == ["Cancel", "Yes, order now"] and shop.orders == 0
    # the host's model picked the button; the filler presses exactly that one, in exactly that dialog
    r = cdpfill.op_pay_saved(b, cmd(shop, confirm="Yes, order now", dialog_text=r["dialog"]["text"]))
    assert r["ok"] and r["state"] == "submitted" and r["signal"] == "moved", r
    assert shop.orders == 1


def test_a_button_under_a_banner_is_not_pressed(shop):
    shop.banner = True
    r = cdpfill.op_pay_saved(open_page(shop), cmd(shop))
    assert not r["ok"] and r["why"] == "button_covered", r
    assert shop.orders == 0


def test_a_page_that_asks_for_a_card_is_not_paid_this_way(shop):
    shop.card = True
    r = cdpfill.op_pay_saved(open_page(shop), cmd(shop))
    assert not r["ok"] and r["why"] == "card_fields_present" and shop.orders == 0


def test_a_button_that_is_not_there_is_not_guessed(shop):
    r = cdpfill.op_pay_saved(open_page(shop), cmd(shop, button="Place order"))
    assert not r["ok"] and r["why"] == "no_pay_button" and shop.orders == 0
    assert json.dumps(r)


def test_security_code_with_autocomplete_off_must_belong_to_one_card_form(shop):
    b = open_page(shop)
    _, session = cdpfill._one_tab(b, cmd(shop))
    start = ('<form><input autocomplete="cc-number"><select autocomplete="cc-exp-month"><option>01</option></select>'
             '<select autocomplete="cc-exp-year"><option>2030</option></select>')
    cvv = '<input name="cvvfield" type="tel" autocomplete="OFF" maxlength="3">'
    for html, expected in [(start + cvv, True), (start + cvv * 2, False), (start + '</form><form>' + cvv, False),
                           (start + cvv.replace("cvvfield", "otp"), False), (start + cvv.replace("3", "6"), False)]:
        b.run(session, "function(html) {document.body.innerHTML = html; return true;}", html + "</form>")
        kinds = [f["kind"] for f in b.run(session, cdpfill.FIND, {})["found"]]
        assert ("cvc" in kinds) is expected, kinds
    assert shop.orders == 0
