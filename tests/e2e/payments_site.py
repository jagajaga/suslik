#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""A Stripe-style test checkout for tests/e2e/payments_e2e.py. Not a real payment provider.

Two https hosts on the gateway's loopback (one certificate, SNI not needed):
  shop.pay-e2e.localhost        the shop: order summary, expiry / CVC / name fields, "Pay €79.00"
  pci.pay-e2e-vault.localhost   the card-number field, in a cross-origin frame (as Stripe and
                                Shopify do), which tokenises the number on its own origin

Test cards: 4242 4242 4242 4242 pays; 4000 0027 6000 3184 asks for 3-D Secure (approved by
GET /admin/approve-3ds from the test); 4000 0000 0000 0002 is declined. Every event is printed as one JSON
line (never the number or CVC: last 4 and whether the CVC was given). GET /admin/price?amount=89.00
changes the price, GET /admin/reset starts a fresh basket.
"""
import json
import secrets
import ssl
import sys
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SHOP, PCI = "shop.pay-e2e.localhost", "pci.pay-e2e-vault.localhost"
state = {"price": "79.00", "tokens": {}, "orders": 0, "pending3ds": None, "approved3ds": False, "done": None}


def event(**kw):
    print(json.dumps(kw), flush=True)


def luhn(n):
    s = 0
    for i, ch in enumerate(reversed(n)):
        d = int(ch)
        if i % 2:
            d = d * 2 - 9 if d > 4 else d * 2
        s += d
    return len(n) >= 12 and s % 10 == 0


CHECKOUT = """<!doctype html><html><head><meta charset="utf-8"><title>Checkout · Pay-E2E Test Shop</title>
<style>body{font:15px system-ui;max-width:560px;margin:30px auto}label{display:block;margin:10px 0 3px}
input{width:100%;padding:9px;font-size:15px;box-sizing:border-box}iframe{width:100%;height:42px;border:1px solid #888}
.row{display:flex;justify-content:space-between}button{margin-top:18px;width:100%;padding:12px;font-size:16px}</style></head>
<body><h1>Pay-E2E Test Shop</h1>
<div class="row"><span>Test Widget × 1</span><span>€PRICE</span></div>
<div class="row"><span>Subtotal</span><span>€PRICE</span></div>
<div class="row"><span>Shipping (standard, 3–5 days)</span><span>Free</span></div>
<div class="row"><b>Total</b><b>€PRICE</b></div>
<p>Deliver to: Test Person, 1 Test Street, 75099 Paris, France</p>
<h2>Payment</h2>
<label>Card number</label>
<iframe id="cardframe" title="Secure card number input frame" src="https://PCI/field"></iframe>
<label for="exp">Expiration date</label><input id="exp" name="exp-date" autocomplete="cc-exp" placeholder="MM / YY" inputmode="numeric">
<label for="cvc">Security code</label><input id="cvc" name="cvc" autocomplete="cc-csc" placeholder="CVC" inputmode="numeric">
<label for="ccname">Name on card</label><input id="ccname" name="ccname" autocomplete="cc-name">
<button id="pay" type="button">Pay €PRICE</button>
<p id="msg"></p>
<script>
const exp = document.getElementById('exp');
exp.addEventListener('input', () => { const d = exp.value.replace(/\\D/g, '').slice(0, 4);
  exp.value = d.length > 2 ? d.slice(0, 2) + ' / ' + d.slice(2) : d; });
document.getElementById('pay').addEventListener('click', () => {
  document.getElementById('msg').textContent = 'Processing…';
  document.getElementById('cardframe').contentWindow.postMessage({type: 'tokenize'}, 'https://PCI');
});
window.addEventListener('message', async (e) => {
  if (e.origin !== 'https://PCI' || !e.data || e.data.type !== 'token') return;
  const r = await fetch('/pay', {method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({token: e.data.token, exp: exp.value, cvc: document.getElementById('cvc').value,
                          name: document.getElementById('ccname').value})});
  const j = await r.json();
  if (j.ok) location.href = '/thank-you?order=' + j.order;
  else if (j.three_ds) { document.getElementById('msg').innerHTML =
      '<b>3-D Secure:</b> approve the payment in your bank app.<br><iframe title="3DS challenge" name="threeds-challenge" ' +
      'style="width:400px;height:200px" src="https://PCI/3ds-challenge"></iframe>';
    const poll = setInterval(async () => { const s = await (await fetch('/status')).json();
      if (s.order) { clearInterval(poll); location.href = '/thank-you?order=' + s.order; } }, 1500); }
  else document.getElementById('msg').textContent = 'Your card was declined: ' + j.error;
});
</script></body></html>"""

FIELD = """<!doctype html><html><head><meta charset="utf-8"><title>Card number</title>
<style>body{margin:0}input{width:100%;height:40px;border:0;font-size:16px;padding:0 8px;box-sizing:border-box}</style></head>
<body><input id="n" name="cardnumber" autocomplete="cc-number" inputmode="numeric" placeholder="1234 1234 1234 1234" aria-label="Card number">
<script>
const n = document.getElementById('n');
n.addEventListener('input', () => { const d = n.value.replace(/\\D/g, '').slice(0, 19);
  n.value = d.replace(/(.{4})/g, '$1 ').trim(); });
window.addEventListener('message', async (e) => {
  if (e.origin !== 'https://SHOP' || !e.data || e.data.type !== 'tokenize') return;
  const r = await fetch('/tokenize', {method: 'POST', headers: {'Content-Type': 'application/json'},
                                      body: JSON.stringify({number: n.value.replace(/\\D/g, '')})});
  const j = await r.json();
  parent.postMessage({type: 'token', token: j.token}, 'https://SHOP');
});
</script></body></html>"""


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body, ctype="text/html; charset=utf-8", extra=()):
        b = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        for k, v in extra:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(b)

    def host(self):
        return (self.headers.get("Host") or "").split(":")[0]

    def do_GET(self):
        path, _, q = self.path.partition("?")
        qs = urllib.parse.parse_qs(q)
        h = self.host()
        if path.startswith("/admin/"):
            if path == "/admin/price":
                state["price"] = qs["amount"][0]
            elif path == "/admin/reset":
                state.update(pending3ds=None, approved3ds=False, done=None)
            elif path == "/admin/approve-3ds" and state["pending3ds"]:
                state["approved3ds"] = True
                state["done"] = state["pending3ds"]
                event(event="charge", host=h, **state["pending3ds"]["ev"])
            event(event="admin", path=path, price=state["price"])
            return self.send(200, json.dumps({"ok": True, "price": state["price"]}), "application/json")
        if h == PCI and path == "/field":
            return self.send(200, FIELD.replace("SHOP", SHOP))
        if h == PCI and path == "/3ds-challenge":
            return self.send(200, "<!doctype html><title>3-D Secure</title><p>Waiting for your bank app…</p>")
        if h == SHOP and path in ("/", "/checkout"):
            event(event="checkout_view", price=state["price"])
            return self.send(200, CHECKOUT.replace("PRICE", state["price"]).replace("PCI", PCI))
        if h == SHOP and path == "/status":
            d = state["done"]
            return self.send(200, json.dumps({"order": d["order"] if d else None}), "application/json")
        if h == SHOP and path == "/thank-you":
            o = (qs.get("order") or ["?"])[0]
            d = state["done"] or {"ev": {}}
            return self.send(200, f"<!doctype html><title>Thank you</title><h1>Thank you!</h1><p>Order {o} confirmed. "
                                  f"€{d['ev'].get('amount', '?')} charged to the card ending {d['ev'].get('last4', '?')}. "
                                  "A receipt was sent by e-mail.</p>")
        return self.send(404, "not found", "text/plain")

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        h = self.host()
        if h == PCI and self.path == "/tokenize":
            tok = "tok_" + secrets.token_hex(6)
            state["tokens"][tok] = str(body.get("number", ""))
            event(event="tokenize", host=h, last4=str(body.get("number", ""))[-4:], digits=len(str(body.get("number", ""))))
            return self.send(200, json.dumps({"token": tok}), "application/json")
        if h == SHOP and self.path == "/pay":
            number = state["tokens"].pop(str(body.get("token", "")), "")
            exp = "".join(ch for ch in str(body.get("exp", "")) if ch.isdigit())
            cvc = str(body.get("cvc", ""))
            ev = {"amount": state["price"], "last4": number[-4:], "exp_digits": len(exp), "cvc_given": len(cvc) in (3, 4),
                  "name": bool(body.get("name"))}
            if not (luhn(number) and len(exp) == 4 and ev["cvc_given"]):
                event(event="pay_rejected", host=h, **ev)
                return self.send(200, json.dumps({"ok": False, "error": "incomplete card details"}), "application/json")
            if number == "4000000000000002":
                event(event="declined", host=h, **ev)
                return self.send(200, json.dumps({"ok": False, "error": "card declined"}), "application/json")
            state["orders"] += 1
            order = f"T-{4710 + state['orders']}"
            if number == "4000002760003184":
                state["pending3ds"] = {"order": order, "ev": ev}
                event(event="3ds_challenge", host=h, **ev)
                return self.send(200, json.dumps({"ok": False, "three_ds": True}), "application/json")
            state["done"] = {"order": order, "ev": ev}
            event(event="charge", host=h, order=order, **ev)
            return self.send(200, json.dumps({"ok": True, "order": order}), "application/json")
        return self.send(404, "{}", "application/json")


def main():
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain("/w/cert.pem", "/w/key.pem")
    srv = ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1]) if len(sys.argv) > 1 else 443), H)
    srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    event(event="listening")
    srv.serve_forever()


if __name__ == "__main__":
    main()
