# SPDX-License-Identifier: AGPL-3.0-only
"""Upload speed test for the phone's browser: tells a slow network apart from a slow app.

POST /v1/speedtest/link   (bearer token) -> {"url": ".../speedtest?k=<expiry>.<signature>", "expires": epoch}
GET  /speedtest?k=...     the page (no secrets in it: the signed key only allows these two URLs, for a day)
POST /speedtest/up?k=...  receives and discards a body, answers {"bytes", "server_s"} (<= 64 MB per request)

The page sends 256 KB .. 16 MB one at a time, then four 4 MB bodies in parallel, and shows each request's
protocol (h2, or h3 once the browser picked up Caddy's Alt-Svc) next to the measured throughput.
"""

from __future__ import annotations

import hashlib
import hmac
import time

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from starlette.requests import ClientDisconnect

TTL_S = 24 * 3600
MAX_BODY = 64 * 1024 * 1024


def _sig(token: str, exp: int) -> str:
    return hmac.new(token.encode(), f"speedtest:{exp}".encode(), hashlib.sha256).hexdigest()[:32]


def make_key(token: str, now: float | None = None, ttl_s: int = TTL_S) -> tuple[str, int]:
    exp = int((now or time.time()) + ttl_s)
    return f"{exp}.{_sig(token, exp)}", exp


def check_key(token: str, key: str | None, now: float | None = None) -> bool:
    exp_s, _, sig = (key or "").partition(".")
    if not exp_s.isdigit() or int(exp_s) < (now or time.time()):
        return False
    return hmac.compare_digest(sig, _sig(token, int(exp_s)))


PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Suslik meetings upload speed test</title>
<style>
body{font-family:system-ui,sans-serif;margin:16px;max-width:640px}
button{font-size:18px;padding:10px 18px}
table{border-collapse:collapse;width:100%;margin-top:12px;font-variant-numeric:tabular-nums}
td,th{border-bottom:1px solid #ddd;padding:6px 4px;text-align:right}
td:first-child,th:first-child{text-align:left}
#sum{font-size:20px;margin-top:12px}
</style></head><body>
<h2>Upload speed to <span id="host">this server</span></h2>
<p>Sends test data (nothing is stored) the way the app uploads recordings. Run it where uploads are slow,
and once more on Wi-Fi to compare.</p>
<button id="go">Start</button>
<div id="sum"></div>
<table><thead><tr><th>Test</th><th>Size</th><th>Time</th><th>Speed</th><th>Protocol</th></tr></thead>
<tbody id="rows"></tbody></table>
<script>
const K = new URLSearchParams(location.search).get("k");
document.getElementById("host").textContent = location.host;
const up = "/speedtest/up?k=" + encodeURIComponent(K);
function blob(n) {
  const b = new Uint8Array(n);
  for (let i = 0; i < n; i += 65536) crypto.getRandomValues(b.subarray(i, Math.min(n, i + 65536)));
  return b;
}
function fmt(bps) { return bps > 1e6 ? (bps / 1e6).toFixed(2) + " MB/s" : (bps / 1e3).toFixed(1) + " KB/s"; }
function row(cells) {
  const tr = document.createElement("tr");
  cells.forEach(c => { const td = document.createElement("td"); td.textContent = c; tr.appendChild(td); });
  document.getElementById("rows").appendChild(tr);
  return tr;
}
async function send(n, tag) {
  const url = up + "&n=" + n + "&t=" + tag + "-" + Math.random().toString(36).slice(2);
  const t0 = performance.now();
  const r = await fetch(url, {method: "POST", body: blob(n), cache: "no-store"});
  const j = await r.json();
  const s = (performance.now() - t0) / 1000;
  const e = performance.getEntriesByName(new URL(url, location.href).href).pop();
  return {n, s, proto: (e && e.nextHopProtocol) || "?", server: j};
}
document.getElementById("go").onclick = async (ev) => {
  ev.target.disabled = true;
  document.getElementById("rows").innerHTML = "";
  const sum = document.getElementById("sum");
  const results = [];
  try {
    for (const [n, label] of [[262144, "256 KB"], [1048576, "1 MB"], [4194304, "4 MB"], [16777216, "16 MB"], [4194304, "4 MB again"]]) {
      sum.textContent = "Sending " + label + "...";
      const r = await send(n, "one");
      results.push(r);
      row([label, (n / 1048576).toFixed(2) + " MB", r.s.toFixed(1) + " s", fmt(n / r.s), r.proto]);
    }
    sum.textContent = "Sending 4 x 4 MB in parallel...";
    const t0 = performance.now();
    const par = await Promise.all([0, 1, 2, 3].map(i => send(4194304, "par" + i)));
    const s = (performance.now() - t0) / 1000;
    row(["4 x 4 MB parallel", "16.00 MB", s.toFixed(1) + " s", fmt(16777216 / s), [...new Set(par.map(p => p.proto))].join(",")]);
    const best = results.reduce((a, r) => Math.max(a, r.n / r.s), 0);
    sum.textContent = "Single upload: " + fmt(best) + " · parallel: " + fmt(16777216 / s);
  } catch (e) {
    sum.textContent = "Failed: " + e + " (the link may have expired; open a new one from the app)";
  }
  ev.target.disabled = false;
};
</script></body></html>
"""


def install(app: FastAPI, token: str, auth) -> None:
    @app.post("/v1/speedtest/link", dependencies=[Depends(auth)])
    def speedtest_link(request: Request):
        key, exp = make_key(token)
        return {"url": f"{str(request.base_url).rstrip('/')}/speedtest?k={key}", "expires": exp}

    @app.get("/speedtest")
    def speedtest_page(k: str | None = None):
        if not check_key(token, k):
            raise HTTPException(403, "this speed test link has expired; open a new one from the app")
        return HTMLResponse(PAGE, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})

    @app.post("/speedtest/up")
    async def speedtest_up(request: Request, k: str | None = None):
        if not check_key(token, k):
            raise HTTPException(403, "expired")
        n, t0 = 0, None
        try:
            async for piece in request.stream():
                if t0 is None and piece:
                    t0 = time.monotonic()
                n += len(piece)
                if n > MAX_BODY:
                    raise HTTPException(413, "too big")
        except ClientDisconnect:
            return JSONResponse({"bytes": n}, status_code=400)
        return JSONResponse({"bytes": n, "server_s": round(time.monotonic() - t0, 3) if t0 else 0.0},
                            headers={"Cache-Control": "no-store"})
