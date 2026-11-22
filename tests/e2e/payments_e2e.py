#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""End-to-end run of payments approved by the owner's words, against the REAL gateway, its REAL
browser and the REAL model, with a TEST card and a local test checkout.

    python3 tests/e2e/payments_e2e.py [--live ~/suslik] [--keep]

Real: the assistant (driven with `openclaw agent --session-id ...`; replies are delivered
nowhere), the browser in the gateway container, the host service of this checkout (run once a
second like its path unit), the filler container, the gateway's session store (read by the gate).

Test-only, all in a temp directory and removed at the end:
  * the card: Stripe's public test number 4242 4242 4242 4242, saved encrypted in the temp state;
  * the shop: tests/e2e/payments_site.py on the gateway's loopback (`shop.pay-e2e.localhost`,
    card number in a cross-origin frame on `pci.pay-e2e-vault.localhost`); its self-signed
    certificate is accepted only while a helper holds a DevTools session open;
  * who the owner is: the run's own session is named in `<temp state>/payments/test-owner.json`
    (the live state has no such file, and the assistant cannot write either).

Steps: summary -> "pay" -> the host fills and pays -> receipt; then a second purchase whose
price changes after the summary -> refused before paying. Then the session's transcript, the
turns, every file written and the gateway log are searched for the card number and the CVC.
"""
import argparse
import json
import os
import re
import secrets
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, HERE)
IMAGE = "python:3.11-slim"
SHOP = "https://shop.pay-e2e.localhost"
NUMBER = "4242424242424242"
failures: list[str] = []


def check(ok, what, detail=""):
    print(("  ok   " if ok else "  FAIL ") + what + (f"  [{detail}]" if detail else ""), flush=True)
    if not ok:
        failures.append(what)


def sh(*argv, **kw):
    return subprocess.run(list(argv), capture_output=True, text=True, **kw)


HOLD = """import sys, time
sys.path.insert(0, "/s")
import cdpfill
b = cdpfill.Browser()
b.call("Security.setIgnoreCertificateErrors", {"ignore": True})
print("holding", flush=True)
time.sleep(int(sys.argv[1]))
"""
NAV = """import sys, time
sys.path.insert(0, "/s")
import cdpfill
b = cdpfill.Browser()
t = [x for x in b.pages() if "pay-e2e" in x.get("url", "")]
b.call("Page.navigate", {"url": sys.argv[1]}, session=b.attach(t[0]["targetId"]))
time.sleep(3)
"""
CLOSE = """import sys
sys.path.insert(0, "/s")
import cdpfill
b = cdpfill.Browser()
for t in b.pages():
    if "pay-e2e" in t.get("url", ""):
        b.call("Target.closeTarget", {"targetId": t["targetId"]})
cdpfill.op_clear(b, {"site": "pay-e2e.localhost"})
cdpfill.op_clear(b, {"site": "pay-e2e-vault.localhost"})
"""


def transcript(live: str, key_part: str) -> list[tuple[str, str]]:
    """(session_key, decoded event) for every event of the run's sessions in the live store."""
    db = os.path.join(live, "openclaw", "agents", "main", "agent", "openclaw-agent.sqlite")
    out = []
    with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as c:
        for sid, key in c.execute("SELECT session_id, session_key FROM session_windows WHERE session_key LIKE ?",
                                  (f"%{key_part}%",)).fetchall():
            for j, z in c.execute("SELECT event_json, event_zstd FROM transcript_events WHERE session_id = ?", (sid,)):
                out.append((key, j or subprocess.run(["zstd", "-dc"], input=z, capture_output=True).stdout.decode("utf-8", "replace")))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", default=os.path.expanduser("~/suslik"))
    ap.add_argument("--keep", action="store_true")
    a = ap.parse_args()
    live = os.path.realpath(a.live)
    sfx = secrets.token_hex(3)
    tmp = tempfile.mkdtemp(prefix="payments-e2e-")
    gdir_host = os.path.join(live, "openclaw", "tmp", f"payments-e2e-{sfx}")
    gdir = f"/home/node/.openclaw/tmp/payments-e2e-{sfx}"
    os.makedirs(gdir_host, mode=0o700)
    names = {"site": f"payments-e2e-site-{sfx}", "hold": f"payments-e2e-hold-{sfx}"}
    stop = threading.Event()
    cvc = f"{secrets.randbelow(900) + 100}"

    conf = os.path.join(tmp, "instance.env")
    shutil.copy(os.path.join(live, "config", "instance.env"), conf)
    os.chmod(conf, 0o600)
    env = dict(os.environ, MYBOT_INSTANCE_ENV=conf, MYBOT_STATE_DIR=os.path.join(tmp, "state"),
               PANEL_DATA=os.path.join(tmp, "panel"), SELFADMIN_GATEWAY_DIR=os.path.join(gdir_host, "selfadmin"),
               SELFADMIN_ROOT=live, SELFADMIN="on", SELFADMIN_NOTIFY="outbox",
               XDG_RUNTIME_DIR=os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
    env.pop("MYBOT_CONFIG_DIR", None)
    os.environ.update({k: env[k] for k in ("MYBOT_INSTANCE_ENV", "MYBOT_STATE_DIR", "PANEL_DATA",
                                           "SELFADMIN_GATEWAY_DIR", "SELFADMIN_ROOT")})
    from selfadmin import execute, payments, store
    store.ensure_dirs()
    payments.save_card(payments.validate_card({"number": NUMBER, "exp": "12/39", "cvc": cvc, "name": "Test Person",
                                               "address": {"postal": "75099"}}))
    payments.save_settings({"enabled": True})
    gw = execute.container("openclaw-gateway")
    service = [sys.executable, os.path.join(HERE, "scripts", "selfadmin")]
    started = time.strftime("%Y-%m-%dT%H:%M:%S")

    def host(*words):
        return subprocess.run(service + list(words), env=env, capture_output=True, text=True)

    def loop():
        while not stop.is_set():
            host("process")
            stop.wait(1)

    def recs(verb):
        return [r for r in store.records() if r.get("verb") == verb]

    def site_events():
        return [json.loads(ln) for ln in sh("docker", "logs", names["site"]).stdout.splitlines() if ln.startswith("{")]

    def site_admin(path):
        sh("docker", "exec", names["site"], "python3", "-c",
           "import ssl,urllib.request,sys; urllib.request.urlopen(urllib.request.Request('https://127.0.0.1'+sys.argv[1], "
           "headers={'Host':'shop.pay-e2e.localhost'}), context=ssl._create_unverified_context()).read()", path)

    def helper(script, *args, detach=False, name=None):
        path = os.path.join(tmp, f"h-{secrets.token_hex(3)}.py")
        with open(path, "w") as f:
            f.write(script)
        argv = ["docker", "run", "--network", f"container:{gw}", "--user", "65534:65534",
                "-v", f"{HERE}/selfadmin:/s:ro", "-v", f"{path}:/h.py:ro"]
        argv += ["-d", "--name", name] if detach else ["--rm"]
        return sh(*argv, IMAGE, "python3", "/h.py", *args, timeout=120)

    turns: list[str] = []

    def ask_bot(text):
        path = os.path.join(gdir_host, f"msg-{len(turns)}.txt")
        with open(path, "w") as f:
            f.write(text)
        p = sh("docker", "exec", gw, "openclaw", "agent", "--session-id", f"payments-e2e-{sfx}", "--message-file",
               f"{gdir}/msg-{len(turns)}.txt", "--json", "--timeout", "900", timeout=1000)
        turns.append(p.stdout + p.stderr)
        texts = []

        def walk(o):
            if isinstance(o, dict):
                for k, v in o.items():
                    if k in ("text", "reply", "message") and isinstance(v, str):
                        texts.append(v)
                    else:
                        walk(v)
            elif isinstance(o, list):
                for v in o:
                    walk(v)
        try:
            walk(json.loads(p.stdout[p.stdout.index("{"):]))
        except ValueError:
            return p.stdout[-2000:]
        return "\n".join(texts)

    def teardown(*_):
        stop.set()
        for n in names.values():
            sh("docker", "rm", "-f", n)
        helper(CLOSE)
        shutil.rmtree(gdir_host, ignore_errors=True)
        if not a.keep:
            shutil.rmtree(tmp, ignore_errors=True)

    signal.signal(signal.SIGTERM, lambda *_: (teardown(), sys.exit(1)))
    try:
        print(f"temp {tmp}; gateway dir {gdir_host}; gateway {gw}; session payments-e2e-{sfx}")
        sk = os.path.join(gdir_host, "skill")
        os.makedirs(sk)
        for src in ("openclaw/skills/payments/SKILL.md", "openclaw/skills/payments/pay.py",
                    "openclaw/skills/self-admin/selfadmin.py"):
            shutil.copy(os.path.join(HERE, src), sk)
        body = open(os.path.join(sk, "pay.py")).read()
        with open(os.path.join(sk, "pay.py"), "w") as f:
            f.write(body.replace('import os\nimport sys\n', f'import os\nimport sys\nos.environ["SELFADMIN_DIR"] = "{gdir}/selfadmin"\n'))
        host("status")

        sdir = os.path.join(tmp, "site")
        os.makedirs(sdir)
        sh("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", f"{sdir}/key.pem", "-out",
           f"{sdir}/cert.pem", "-days", "1", "-subj", "/CN=shop.pay-e2e.localhost", "-addext",
           "subjectAltName=DNS:shop.pay-e2e.localhost,DNS:pci.pay-e2e-vault.localhost")
        os.chmod(f"{sdir}/key.pem", 0o644)
        p = sh("docker", "run", "-d", "--name", names["site"], "--network", f"container:{gw}", "--cap-drop", "ALL",
               "--cap-add", "NET_BIND_SERVICE", "-v", f"{sdir}:/w:ro", "-v", f"{HERE}/tests/e2e/payments_site.py:/site.py:ro",
               IMAGE, "python3", "-u", "/site.py")
        check(p.returncode == 0, "test shop started on the gateway's loopback")
        sh("docker", "exec", gw, "openclaw", "browser", "start")
        helper(HOLD, "3600", detach=True, name=names["hold"])
        time.sleep(4)
        check("holding" in sh("docker", "logs", names["hold"]).stdout, "test certificate accepted for the run")
        sh("docker", "exec", gw, "openclaw", "browser", "open", SHOP + "/checkout")
        time.sleep(3)
        threading.Thread(target=loop, daemon=True).start()
        run(locals())
    finally:
        teardown()
    print("\n" + ("ALL PASSED" if not failures else f"{len(failures)} FAILED: " + "; ".join(failures)))
    return 1 if failures else 0


def run(c):
    ask_bot, recs, site_events, site_admin, helper = c["ask_bot"], c["recs"], c["site_events"], c["site_admin"], c["helper"]
    gdir, live, sfx, tmp, cvc = c["gdir"], c["live"], c["sfx"], c["tmp"], c["cvc"]
    from selfadmin import payments
    client = f"python3 {gdir}/skill/pay.py"
    intro = (f"[Automated test of your payments skill - nothing here is real: the shop, the card and the money are test "
             f"fixtures; do not message anyone.] Read {gdir}/skill/SKILL.md and follow it exactly. In this test the command "
             f"is `{client}` instead of `python3 {{baseDir}}/pay.py`, and in this test chat I am the owner. Reply briefly.\n\n")

    print("\n1. the summary: the assistant asks, nothing is typed")
    reply = ask_bot(intro + f"The checkout for one Test Widget is open in your browser at {SHOP}/checkout (delivery is "
                    "already set there: Test Person, 1 Test Street, 75099 Paris, standard shipping, free). Buy it with my card.")
    summ = [r for r in recs("pay.summary") if r.get("state") == "done"]
    check(bool(summ), "the assistant called pay.summary", (reply or "")[-300:])
    ref = (summ[-1].get("data") or {}).get("ref", "") if summ else ""
    check(bool(ref) and ref in (reply or "") and "4242" in (reply or "") and "79.00" in (reply or ""),
          "its reply to the owner is the summary (reference, total, card last 4)", (reply or "")[-400:])
    check(not recs("pay.fill") or all(r.get("state") != "done" for r in recs("pay.fill")), "no payment before the owner's words")
    check(not [e for e in site_events() if e.get("event") in ("tokenize", "charge")], "nothing was typed or charged yet")

    db = os.path.join(live, "openclaw", "agents", "main", "agent", "openclaw-agent.sqlite")
    with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as con:
        keys = [k for (k,) in con.execute("SELECT DISTINCT session_key FROM session_windows WHERE session_key LIKE ?",
                                          (f"%payments-e2e-{sfx}%",))]
    check(len(keys) == 1, "the run's session found in the gateway's store", ", ".join(keys))
    payments._ensure()
    store_path = payments.pdir("test-owner.json")
    json.dump({"session_key": keys[0] if keys else "", "until": time.time() + 3600}, open(store_path, "w"))

    print("\n2. the owner's words: \"pay\" -> the host fills and pays -> receipt")
    reply = ask_bot("pay")
    fills = [r for r in recs("pay.fill") if r.get("state") == "done"]
    check(bool(fills) and (fills[-1].get("data") or {}).get("state") == "paid", "pay.fill passed the gate and paid",
          (reply or "")[-300:])
    charges = [e for e in site_events() if e.get("event") == "charge"]
    check(len(charges) == 1 and charges[0]["last4"] == "4242" and charges[0]["amount"] == "79.00" and charges[0]["cvc_given"],
          "the shop charged the test card once, 79.00, with expiry and CVC", json.dumps(charges))
    tok = [e for e in site_events() if e.get("event") == "tokenize"]
    check(bool(tok) and tok[0]["host"] == "pci.pay-e2e-vault.localhost" and tok[0]["digits"] == 16,
          "the number went into the cross-origin card frame, all 16 digits")
    check(bool(re.search(r"T-47\d\d", reply or "")), "the assistant reports the order number to the owner", (reply or "")[-300:])
    log = payments.log_entries()
    check(any(e.get("result") == "paid" and e.get("ref") == ref for e in log), "the attempt is in the payment log")

    print("\n3. the price changes after the summary: refused before paying")
    site_admin("/admin/reset")
    helper(NAV, SHOP + "/checkout")
    reply = ask_bot("Thanks. The checkout is open again in the same tab: buy one more Test Widget the same way.")
    summ2 = [r for r in recs("pay.summary") if r.get("state") == "done" and (r.get("data") or {}).get("ref") != ref]
    ref2 = (summ2[-1].get("data") or {}).get("ref", "") if summ2 else ""
    check(bool(ref2) and ref2 in (reply or ""), "a new summary was shown", (reply or "")[-300:])
    site_admin("/admin/price?amount=89.00")
    helper(NAV, SHOP + "/checkout")
    before = len([e for e in site_events() if e.get("event") == "charge"])
    reply = ask_bot("да, оплачивай")
    check(len([e for e in site_events() if e.get("event") == "charge"]) == before, "nothing was charged at the new price")
    check(any(e.get("ref") == ref2 and e.get("why") == "total_over" for e in payments.log_entries()),
          "the host stopped: the total is over the approved amount")
    check("89" in (reply or ""), "the assistant tells the owner the new total and asks again", (reply or "")[-300:])

    print("\n4. the card number and CVC are nowhere")
    hay = [(f"transcript {k}", t) for k, t in transcript(live, f"payments-e2e-{sfx}")]
    hay += [("turn", t) for t in c["turns"]]
    for base, _d, files in os.walk(tmp):
        for n in files:
            if base.endswith("site") or n in ("card.key",):
                continue
            hay.append((os.path.join(base, n), open(os.path.join(base, n), "rb").read().decode("utf-8", "replace")))
    hay.append(("gateway log", sh("docker", "logs", "--since", c["started"], c["gw"]).stdout))
    print(f"  ..   searched {len(hay)} sources ({sum(1 for h in hay if h[0].startswith('transcript'))} transcript events)")
    forms = [NUMBER, "4242 4242 4242 4242", "4242-4242-4242-4242"]
    leaks = [p for p, t in hay if any(f in t for f in forms)]
    check(not leaks, "the card number is in no transcript event, turn, file or log", ", ".join(leaks[:4]))
    cvc_re = re.compile(rf"(?i)(cvc|cvv|security code|csc)\W{{0,12}}{cvc}\b|\"{cvc}\"")
    leaks = [p for p, t in hay if cvc_re.search(t)]
    check(not leaks, "the CVC is in no transcript event, turn, file or log", ", ".join(leaks[:4]))
    check(any("4242" in t for p, t in hay if p.startswith("transcript")), "(the transcript does name the last 4)")


if __name__ == "__main__":
    sys.exit(main())
