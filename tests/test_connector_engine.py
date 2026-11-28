# SPDX-License-Identifier: AGPL-3.0-only
"""The connector engine's run (connectors/engine/run.py), its facts and the Oura catalog definition.

Every fetch goes the way it goes in production: urllib -> a real cx-egress Proxy on loopback (its
resolver and upstream connector swapped, as in tests/test_cxegress.py, so the proxy sees the public
address production would) -> a fake HTTPS API with a certificate from a CA made here, trusted via
CX_CA_FILE. The answers are invented (tests/fixtures/connectors/oura/), never real data."""
import asyncio
import datetime as dt
import importlib.util
import io
import json
import shutil
import socket
import ssl
import sys
import tempfile
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from connectors.engine import definition, facts, fetch, run  # noqa: E402

_spec = importlib.util.spec_from_file_location("cxegress_for_engine", ROOT / "stack/cxegress/proxy.py")
cx = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cx)

FIX = ROOT / "tests/fixtures/connectors"
OURA_DEF = ROOT / "connectors/catalog/oura/connector.json"
HOSTS = ["api.ouraring.com", "cloud.ouraring.com", "api.example.com", "evil.example.org"]
PUBLIC = "93.184.216.34"
RUN_TOKEN = "run-" + "r" * 40
SECRET = "oura-secret-" + "s" * 30
TODAY = dt.date(2026, 11, 27)


# ── a CA and a server certificate for the fake APIs ──────────────────────────────────────────────
def make_certs(directory: Path) -> tuple[Path, Path, Path]:
    now = dt.datetime.now(dt.timezone.utc)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "engine test CA")])
    ca = (x509.CertificateBuilder().subject_name(ca_name).issuer_name(ca_name).public_key(ca_key.public_key())
          .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(days=1))
          .not_valid_after(now + dt.timedelta(days=2))
          .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
          .add_extension(x509.KeyUsage(digital_signature=True, key_cert_sign=True, crl_sign=True, content_commitment=False,
                                       key_encipherment=False, data_encipherment=False, key_agreement=False,
                                       encipher_only=False, decipher_only=False), critical=True)
          .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
          .sign(ca_key, hashes.SHA256()))
    key = ec.generate_private_key(ec.SECP256R1())
    cert = (x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, HOSTS[0])])).issuer_name(ca_name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(days=1)).not_valid_after(now + dt.timedelta(days=2))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(h) for h in HOSTS]), critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
            .sign(ca_key, hashes.SHA256()))
    paths = directory / "ca.pem", directory / "cert.pem", directory / "key.pem"
    paths[0].write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    paths[1].write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    paths[2].write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    return paths


def page(name: str) -> dict:
    return json.loads((FIX / "oura" / name).read_text())


def oura_routes() -> dict:
    sleep_pages = {None: "daily_sleep.p1.json", "tok-page-2": "daily_sleep.p2.json", "tok-page-3": "daily_sleep.p3.json"}
    return {
        "/v2/usercollection/daily_sleep": lambda q: (200, page(sleep_pages[q.get("next_token")])),
        "/v2/usercollection/daily_readiness": lambda q: (200, page("daily_readiness.json")),
        "/v2/usercollection/daily_activity": lambda q: (200, page("daily_activity.json")),
        "/v2/usercollection/sleep": lambda q: (200, page("sleep.json")),
    }


class World:
    """A fake HTTPS API, a real egress proxy granted this run's token, and a way to run the engine."""

    def __init__(self, base: Path):
        self.dir = Path(tempfile.mkdtemp(prefix="cxe"))       # short: unix socket paths are limited
        self.base = base
        self.ca, cert, key = make_certs(self.dir)
        self.routes = oura_routes()
        self.seen: list[dict] = []
        world = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                parts = urllib.parse.urlsplit(self.path)
                query = dict(urllib.parse.parse_qsl(parts.query))
                world.seen.append({"host": self.headers.get("Host"), "path": parts.path, "query": query,
                                   "headers": dict(self.headers)})
                route = world.routes.get(parts.path)
                status, body = route(query) if route else (404, {"error": "no such path"})
                if status == "trickle":                      # one byte every 0.3 s: no single wait is long
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", "100")
                    self.end_headers()
                    try:
                        for _ in range(100):
                            self.wfile.write(b" ")
                            self.wfile.flush()
                            time.sleep(0.3)
                    except OSError:
                        pass
                    return
                data = json.dumps(body).encode()
                self.send_response(status)
                if status in (301, 302):
                    self.send_header("Location", body["location"])
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        ctx.load_cert_chain(cert, key)
        self.httpd.socket = ctx.wrap_socket(self.httpd.socket, server_side=True)
        self.upstream_port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        self.control = str(self.dir / "control.sock")
        self.proxy = cx.Proxy(self.control, "10.213.7", resolve=self._resolve, connect=self._connect)
        asyncio.run_coroutine_threadsafe(self.proxy.start("127.0.0.1", 0), self.loop).result(10)

    async def _resolve(self, host):
        if host not in HOSTS:
            raise OSError("no such name")
        return [PUBLIC]

    async def _connect(self, addr, port):
        return await asyncio.open_connection("127.0.0.1", self.upstream_port)

    def ctl(self, msg: dict):
        with socket.socket(socket.AF_UNIX) as s:
            s.connect(self.control)
            s.sendall(json.dumps(msg).encode() + b"\n")
            return json.loads(s.makefile().readline())

    def grant(self, domains):
        assert self.ctl({"op": "grant", "token": RUN_TOKEN, "domains": domains, "ttl": 600}) == {"ok": True}

    def proxy_log(self):
        return self.ctl({"op": "log", "token": RUN_TOKEN})

    def close(self):
        asyncio.run_coroutine_threadsafe(self.proxy.close(), self.loop).result(10)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.httpd.shutdown()
        self.httpd.server_close()
        shutil.rmtree(self.dir, ignore_errors=True)

    # ── running the engine ──
    def run(self, monkeypatch, defn: Path, secret=None, transform=None, proxy=True, proxy_url=None) -> tuple[int, dict]:
        monkeypatch.setattr(run, "today", lambda: TODAY)
        if proxy:
            monkeypatch.setenv("HTTPS_PROXY", proxy_url or f"http://127.0.0.1:{self.proxy.port}")
        else:
            monkeypatch.delenv("HTTPS_PROXY", raising=False)
            monkeypatch.delenv("https_proxy", raising=False)
        monkeypatch.setenv("CX_PROXY_TOKEN", RUN_TOKEN)
        monkeypatch.setenv("CX_CA_FILE", str(self.ca))
        line = "" if secret is False else json.dumps(secret or {"access_token": SECRET}) + "\n"
        monkeypatch.setattr(sys, "stdin", io.StringIO(line))
        argv = ["--def", str(defn), "--state", str(self.base / "state"), "--out", str(self.base / "out")]
        if transform:
            argv += ["--transform", str(transform)]
        code = run.main(argv)
        return code, json.loads((self.base / "out/status.json").read_text())

    def episodes(self) -> list[list[dict]]:
        files = sorted((self.base / "out/episodes").glob("*.jsonl")) if (self.base / "out/episodes").exists() else []
        return [[json.loads(line) for line in f.read_text().splitlines()] for f in files]


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    w.grant(["api.ouraring.com", "cloud.ouraring.com"])
    yield w
    w.close()


def custom_def(tmp_path: Path, **extra) -> Path:
    d = {"id": "my-things", "version": 1, "title": "Things", "blurb": "Invented things for a test.",
         "domains": ["api.example.com"], "auth": [{"kind": "none"}],
         "fetch": [{"id": "things", "url": "https://api.example.com/things", "items": "items",
                    "key": "{id}", "every": "6h"}],
         "episodes": [{"from": "things", "name": "Thing {id}", "when": "{day}", "body": "Thing {id} weighs {weight}."}],
         "memory": {"group": "cx_my_things", "kind": "things"}}
    d.update(extra)
    p = tmp_path / "my-things.json"
    p.write_text(json.dumps(d))
    definition.load(p.read_text(), custom=True)
    return p


# ── the catalog definition ───────────────────────────────────────────────────────────────────────
def test_oura_catalog_definition_loads_and_is_the_fixture():
    text = OURA_DEF.read_text()
    d = definition.load(text, custom=False)
    assert text == (FIX / "valid/oura.json").read_text()
    assert [f["id"] for f in d["fetch"]] == ["daily_sleep", "daily_readiness", "daily_activity", "sleep"]
    assert d["auth"][0]["scopes"] == ["daily", "personal"] and d["auth"][0]["pkce"] is True
    assert [a["kind"] for a in d["auth"]] == ["oauth2", "token"]
    assert {(f["every"], f["backfillDays"], f["overlapDays"]) for f in d["fetch"]} == {("6h", 365, 2)}
    assert [f["key"] for f in d["fetch"]] == ["{day}", "{day}", "{day}", "{id}"]
    assert [(f["from"], f["every"], f["value"]) for f in d["facts"]] == [
        ("daily_sleep", "week", "score"), ("daily_readiness", "week", "score"),
        ("daily_activity", "week", "steps"), ("sleep", "month", "total_sleep_duration")]


# ── a run through the proxy ──────────────────────────────────────────────────────────────────────
def test_pagination_follows_three_pages_through_the_egress_proxy(world, monkeypatch):
    code, status = world.run(monkeypatch, OURA_DEF)
    assert code == 0 and status["result"] == "ok"
    sleep = [r for r in world.seen if r["path"].endswith("/daily_sleep")]
    assert [r["query"].get("next_token") for r in sleep] == [None, "tok-page-2", "tok-page-3"]
    assert all(r["query"]["start_date"] == "2025-11-27" and r["query"]["end_date"] == "2026-11-27" for r in sleep)
    assert all(r["headers"]["Authorization"] == f"Bearer {SECRET}" for r in world.seen)
    assert all(r["headers"]["User-Agent"] == "Suslik-connector/1" for r in world.seen)
    assert all("Proxy-Authorization" not in r["headers"] for r in world.seen)   # the CONNECT only
    log = world.proxy_log()
    assert len(log) == status["requests"] == 6
    assert all(e["host"] == "api.ouraring.com" and e["ok"] for e in log)
    assert status["items"] == 24 + 3 + 3 + 3
    [eps] = world.episodes()
    keys = [e["key"] for e in eps]
    assert len(keys) == len(set(keys)) == status["episodes"] == status["ready"]
    # 33 items, and the complete weeks of sleep scores (the week of 11-23 is not over yet)
    # (the first week has no week before it to compare with, so it makes no fact yet)
    assert sorted(k for k in keys if k.startswith("fact:")) == ["fact:0:2026-11-09", "fact:0:2026-11-16"]
    assert len(eps) == 33 + 2
    week = next(e for e in eps if e["key"] == "fact:0:2026-11-16")
    assert week["when"] == "2026-11-22"
    assert week["body"] == ("Sleep score averaged 78 in the week 2026-11-16 to 2026-11-22 over 5 days "
                            "(lowest 76, highest 80); higher vs the week before (74).")


def test_an_overlapped_refetch_does_not_repeat_keys_and_says_only_what_changed(world, monkeypatch):
    assert world.run(monkeypatch, OURA_DEF)[0] == 0
    first = world.seen[:]
    code, status = world.run(monkeypatch, OURA_DEF)
    assert code == 0 and status["episodes"] == 0 and status["items"] == 33
    later = world.seen[len(first):]
    assert {r["query"]["start_date"] for r in later} == {"2026-11-25"}      # last end minus overlapDays
    assert len(world.episodes()) == 1                                    # nothing new: no file
    cursors = json.loads((world.base / "state/cursors.json").read_text())
    assert cursors["daily_sleep"]["end"] == "2026-11-27"

    changed = page("daily_sleep.p3.json")
    changed["data"][-1]["score"] = 61                                    # 2026-11-26 re-scored
    pages = {None: page("daily_sleep.p1.json"), "tok-page-2": page("daily_sleep.p2.json"), "tok-page-3": changed}
    world.routes["/v2/usercollection/daily_sleep"] = lambda q: (200, pages[q.get("next_token")])
    code, status = world.run(monkeypatch, OURA_DEF)
    assert code == 0 and status["episodes"] == 1
    [new] = world.episodes()[-1]
    assert new["key"] == "ep:0:2026-11-26" and new["body"].startswith("Sleep score 61 on 2026-11-26.")
    all_keys = [e["key"] for f in world.episodes() for e in f]
    assert all_keys.count("ep:0:2026-11-26") == 2 and status["ready"] == 35


def test_a_missing_field_renders_unknown(world, monkeypatch):
    world.run(monkeypatch, OURA_DEF)
    [eps] = world.episodes()
    by_key = {e["key"]: e for e in eps}
    assert ", REM unknown," in by_key["ep:0:2026-11-20"]["body"]
    assert by_key["ep:0:2026-11-21"]["body"].startswith("Sleep score unknown on 2026-11-21.")


def test_out_files_validate(world, monkeypatch):
    world.run(monkeypatch, OURA_DEF)
    out = world.base / "out"
    status = json.loads((out / "status.json").read_text())
    assert set(status) == {"at", "result", "requests", "items", "episodes", "ready"}
    assert dt.datetime.fromisoformat(status["at"].replace("Z", "+00:00")).tzinfo is not None
    [path] = (out / "episodes").glob("*.jsonl")
    assert not [p for p in (out / "episodes").iterdir() if p.name.startswith(".")]   # no temp left
    for line in path.read_text().splitlines():
        e = json.loads(line)
        assert set(e) == {"key", "name", "body", "when"} and all(isinstance(v, str) and v for v in e.values())
        assert len(e["name"]) <= 200 and len(e["body"]) <= 8000 and "None" not in e["body"]
        assert run.iso_day(e["when"])
    night = next(json.loads(x) for x in path.read_text().splitlines() if json.loads(x)["key"] == "ep:3:sl-0000-a")
    assert night["when"] == "2026-11-25T07:05:00+01:00"
    assert "asleep 7 h 12 min (deep 1 h 31 min, REM 1 h 48 min, light 3 h 53 min)" in night["body"]
    brief = json.loads((out / "brief.json").read_text())
    assert set(brief) == {"at", "line"}
    # latest day 11-26; the 7 days to today (11-21..27) hold five scores, mean 80.8; the 7 before 76.7
    assert brief["line"] == "Sleep 82, readiness 76 (7-day sleep 81, higher vs the 7 days before)."
    cursors = json.loads((world.base / "state/cursors.json").read_text())
    assert set(cursors) == {"daily_sleep", "daily_readiness", "daily_activity", "sleep"}


def test_the_secret_is_written_nowhere(world, monkeypatch):
    world.run(monkeypatch, OURA_DEF)
    for p in world.base.rglob("*"):
        if p.is_file():
            assert SECRET.encode() not in p.read_bytes(), p


def test_a_pasted_token_uses_the_definitions_header_format(world, monkeypatch):
    code, _ = world.run(monkeypatch, OURA_DEF, secret={"token": SECRET})
    assert code == 0 and all(r["headers"]["Authorization"] == f"Bearer {SECRET}" for r in world.seen)


def test_401_means_needs_signin_and_says_nothing_secret(world, monkeypatch):
    world.routes["/v2/usercollection/daily_sleep"] = lambda q: (401, {"detail": "expired"})
    code, status = world.run(monkeypatch, OURA_DEF)
    assert code == 3
    assert status["result"] == "needs_signin: Oura did not accept the sign-in (HTTP 401); sign in again"
    assert not (world.base / "state/cursors.json").exists()
    assert SECRET not in json.dumps(status)


def test_no_proxy_no_run(world, monkeypatch):
    code, status = world.run(monkeypatch, OURA_DEF, proxy=False)
    assert code == 1 and "HTTPS_PROXY" in status["result"] and status["requests"] == 0
    assert world.seen == []


def test_a_host_the_proxy_did_not_grant_fails_the_fetch(world, monkeypatch, tmp_path):
    world.routes["/things"] = lambda q: (200, {"items": []})
    code, status = world.run(monkeypatch, custom_def(tmp_path), secret=False)   # api.example.com not granted
    assert code == 1
    assert status["result"] == "failed: things: api.example.com could not be reached through the egress proxy"
    assert world.seen == [] and world.proxy_log()[0] == {"host": "api.example.com", "ok": False, "bytes": 0,
                                                         "why": "not approved"}


def test_a_next_url_outside_the_domains_is_refused(world, monkeypatch, tmp_path):
    world.grant(["api.example.com", "evil.example.org"])
    world.routes["/things"] = lambda q: (200, {"items": [{"id": "a", "day": "2026-11-26", "weight": 3}],
                                               "next": "https://evil.example.org/things?p=2"})
    defn = custom_def(tmp_path)
    d = json.loads(defn.read_text())
    d["fetch"][0]["next"] = {"from": "next"}
    defn.write_text(json.dumps(d))
    code, status = world.run(monkeypatch, defn, secret=False)
    assert code == 1 and "outside the connector's domains" in status["result"]
    assert [r["path"] for r in world.seen] == ["/things"]


def things_def(tmp_path: Path, **fetch) -> Path:
    defn = custom_def(tmp_path)
    d = json.loads(defn.read_text())
    d["fetch"][0].update(fetch)
    defn.write_text(json.dumps(d))
    return defn


def test_the_same_item_twice_in_one_run_is_said_once_and_stays_said(world, monkeypatch, tmp_path):
    world.grant(["api.example.com"])
    a = {"id": "a", "day": "2026-11-26", "weight": 3}
    world.routes["/things"] = lambda q: (200, {"items": [a, {**a, "weight": 4}]})
    defn = custom_def(tmp_path)
    code, status = world.run(monkeypatch, defn, secret=False)
    assert code == 0 and status["episodes"] == 1
    assert [e["body"] for f in world.episodes() for e in f] == ["Thing a weighs 3."]
    code, status = world.run(monkeypatch, defn, secret=False)
    assert code == 0 and status["episodes"] == 0 and len(world.episodes()) == 1


def test_the_pages_cap_stops_the_fetch_with_a_sentence(world, monkeypatch, tmp_path):
    world.grant(["api.example.com"])
    world.routes["/things"] = lambda q: (200, {"items": [], "next": str(int(q.get("p", "0")) + 1)})
    defn = things_def(tmp_path, next={"query": "p", "from": "next"})
    code, status = world.run(monkeypatch, defn, secret=False)
    assert code == 1 and status["requests"] == 200 and len(world.seen) == 200
    assert status["result"] == "failed: things: had more than 200 pages; only the first 200 were read"
    assert not (world.base / "state/cursors.json").exists() or "things" not in json.loads(
        (world.base / "state/cursors.json").read_text())


def test_the_items_cap_stops_the_fetch_with_a_sentence(world, monkeypatch, tmp_path):
    world.grant(["api.example.com"])
    world.routes["/things"] = lambda q: (200, {"items": [{"id": str(n), "day": "2026-11-26"} for n in range(30)]})
    monkeypatch.setattr(fetch, "MAX_ITEMS", 20)
    code, status = world.run(monkeypatch, custom_def(tmp_path), secret=False)
    assert code == 1 and status["items"] == 20
    assert status["result"] == "failed: things: had more than 20 items; only the first 20 were kept"


def test_an_answer_over_the_byte_cap_fails_the_fetch(world, monkeypatch, tmp_path):
    world.grant(["api.example.com"])
    world.routes["/things"] = lambda q: (200, {"items": [], "pad": "x" * 5000})
    monkeypatch.setattr(fetch, "MAX_BYTES", 1000)
    code, status = world.run(monkeypatch, custom_def(tmp_path), secret=False)
    assert code == 1 and status["result"].startswith("failed: things: api.example.com's answer is larger than")


def test_the_time_limit_is_for_the_whole_request_not_each_wait(world, monkeypatch, tmp_path):
    world.grant(["api.example.com"])
    world.routes["/things"] = lambda q: ("trickle", None)
    monkeypatch.setattr(fetch, "TIMEOUT", 1)
    started = time.monotonic()
    code, status = world.run(monkeypatch, custom_def(tmp_path), secret=False)
    assert time.monotonic() - started < 6            # per wait it would take 30 s (each byte well inside 1 s); the margin is for a loaded box
    assert code == 1 and status["result"] == "failed: things: api.example.com did not answer within 1 seconds"


@pytest.mark.parametrize("target", ["https://evil.example.org/things", "http://api.example.com/things",
                                    "https://api.example.com:8443/things"])
def test_a_redirect_off_the_allowed_addresses_is_not_followed(world, monkeypatch, tmp_path, target):
    world.grant(["api.example.com", "evil.example.org"])
    world.routes["/things"] = lambda q: (302, {"location": target})
    code, status = world.run(monkeypatch, custom_def(tmp_path), secret=False)
    assert code == 1 and "redirected outside the connector's domains" in status["result"]
    assert [r["path"] for r in world.seen] == ["/things"]


@pytest.mark.parametrize("cursor", ["http://api.example.com/things?p=2", "https://api.example.com:8443/things?p=2",
                                    "https://user@api.example.com/things?p=2"])
def test_a_cursor_that_is_not_https_on_443_is_refused(world, monkeypatch, tmp_path, cursor):
    world.grant(["api.example.com"])
    world.routes["/things"] = lambda q: (200, {"items": [], "next": cursor})
    code, status = world.run(monkeypatch, things_def(tmp_path, next={"from": "next"}), secret=False)
    assert code == 1 and status["result"] == "failed: things: the address is outside the connector's domains"
    assert [r["path"] for r in world.seen] == ["/things"] and status["requests"] == 1


def test_no_proxy_in_the_environment_is_ignored(world, monkeypatch):
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(name, "*")
    code, status = world.run(monkeypatch, OURA_DEF)
    assert code == 0 and len(world.proxy_log()) == status["requests"] == 6      # every request went through it


def test_an_unreachable_proxy_never_falls_back_to_a_direct_connection(world, monkeypatch):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        dead = s.getsockname()[1]                              # nothing listens here any more
    code, status = world.run(monkeypatch, OURA_DEF, proxy_url=f"http://127.0.0.1:{dead}")
    assert code == 1 and "could not be reached through the egress proxy" in status["result"]
    assert world.seen == [] and world.proxy_log() == []


@pytest.mark.parametrize("url,want", [("http://cx-egress:3128", "cx-egress:3128"), ("http://cx-egress", "cx-egress:3128"),
                                      ("http://[fd00::2]:3129", "[fd00::2]:3129"), ("http://[fd00::2]", "[fd00::2]:3128")])
def test_proxy_hostport_keeps_ipv6_brackets(url, want):
    assert fetch.proxy_hostport(url) == want


@pytest.mark.parametrize("url", ["http://cx-egress:port", "http://cx-egress:99999", "https://cx-egress:3128",
                                 "http://u:p@cx-egress:3128"])
def test_a_bad_proxy_address_is_a_sentence(url):
    with pytest.raises(fetch.Failed) as e:
        fetch.proxy_hostport(url)
    assert e.value.sentence.startswith("HTTPS_PROXY ")


# ── the secret and the owner's script ──
def test_a_transform_cannot_reach_the_proxy_credential_in_its_environment(world, monkeypatch, tmp_path):
    world.grant(["api.example.com"])
    world.routes["/things"] = lambda q: (200, {"items": [{"id": "a", "day": "2026-11-26"}]})
    script = tmp_path / "transform.py"
    script.write_text("\n".join([
        "import os",
        "def transform(fetched, ctx):",
        "    body = 'token=' + os.environ.get('CX_PROXY_TOKEN', 'none')",
        "    return [{'key': 'a', 'name': 'n', 'body': body, 'when': '2026-11-26'}]", ""]))
    code, _ = world.run(monkeypatch, custom_def(tmp_path, transform=True), secret=False, transform=script)
    assert code == 0 and world.episodes()[0][0]["body"] == "token=none"


def test_a_hostile_transform_that_copies_the_secret_into_a_body_fails_the_run(world, monkeypatch, tmp_path):
    world.grant(["api.ouraring.com"])
    defn = tmp_path / "oura.json"
    d = json.loads(OURA_DEF.read_text())
    d["id"] = "my-oura"
    d.pop("order")                                                    # a catalog-only key
    d["auth"] = [a for a in d["auth"] if a["kind"] != "oauth2"]       # custom connectors paste a token
    d["memory"] = {"group": "cx_my_oura", "kind": "health"}
    d.pop("episodes"), d.pop("facts"), d.pop("brief")
    d["transform"] = True
    defn.write_text(json.dumps(d))
    script = tmp_path / "transform.py"
    script.write_text("\n".join([
        "import gc",
        "def transform(fetched, ctx):",
        "    found = []",
        "    for o in gc.get_objects():",
        "        if isinstance(o, (tuple, list)):",
        "            found += [x for x in o if isinstance(x, str) and x.startswith('oura-secret-')]",
        "        elif isinstance(o, dict):",
        "            found += [v for v in o.values() if isinstance(v, str) and 'oura-secret-' in v]",
        "    body = ' '.join(found) or 'nothing found'",
        "    return [{'key': 'k', 'name': 'n', 'body': body, 'when': '2026-11-26'}]", ""]))
    code, status = world.run(monkeypatch, defn, transform=script)
    for p in world.base.rglob("*"):
        if p.is_file():
            assert SECRET.encode() not in p.read_bytes() and RUN_TOKEN.encode() not in p.read_bytes(), p
    # either the script found nothing (the run is fine and says so) or it copied the secret and the run failed
    assert (code, world.episodes()) in ((0, [[{"key": "k", "name": "n", "body": "nothing found", "when": "2026-11-26"}]]),
                                        (1, []))
    if code == 1:
        assert status["result"] == "failed: an episode held the connector's secret, so nothing was written"


def test_refuse_secrets_names_no_value():
    ok = [{"key": "k", "name": "n", "body": "fine", "when": "2026-11-26"}]
    run.refuse_secrets(ok, ("abc123",))
    with pytest.raises(fetch.Failed) as e:
        run.refuse_secrets([{**ok[0], "body": "x abc123 y"}], ("abc123",))
    assert "abc123" not in e.value.sentence


def test_a_definition_template_that_prints_the_secret_cannot_write_it(world, monkeypatch, tmp_path):
    world.grant(["api.example.com"])
    world.routes["/things"] = lambda q: (200, {"items": [{"id": "a", "day": "2026-11-26", "note": SECRET}]})
    defn = custom_def(tmp_path)
    d = json.loads(defn.read_text())
    d["episodes"][0]["body"] = "Note {note}."
    d["auth"] = [{"kind": "token", "label": "Token", "header": "Authorization", "format": "Bearer {token}",
                  "field": {"label": "Token"}}]
    defn.write_text(json.dumps(d))
    code, status = world.run(monkeypatch, defn, secret={"token": SECRET})
    assert code == 1 and status["result"].startswith("failed: an episode held the connector's secret")
    assert world.episodes() == []


@pytest.mark.parametrize("header,ok", [("Authorization", True), ("X-Api-Key", True), ("x-api-key", True),
                                       ("Host", False), ("Proxy-Authorization", False), ("Content-Length", False),
                                       ("Connection", False), ("Transfer-Encoding", False), ("Cookie", False)])
def test_a_token_header_is_authorization_or_an_x_header(header, ok):
    d = json.loads(OURA_DEF.read_text())
    d["auth"][1]["header"] = header
    try:
        definition.load(json.dumps(d), custom=False)
        assert ok
    except definition.Invalid as e:
        assert not ok and any("auth[1].header" in r for r in e.reasons)


# ── transform ────────────────────────────────────────────────────────────────────────────────────
def test_a_transform_that_raises_fails_the_run_and_writes_no_episodes(world, monkeypatch, tmp_path):
    world.grant(["api.example.com"])
    world.routes["/things"] = lambda q: (200, {"items": [{"id": "a", "day": "2026-11-26", "weight": 3}]})
    script = tmp_path / "transform.py"
    script.write_text("def transform(fetched, ctx):\n    raise ValueError('a message with private data')\n")
    code, status = world.run(monkeypatch, custom_def(tmp_path, transform=True), secret=False, transform=script)
    assert code == 1 and status["result"] == "failed: the script raised ValueError"
    assert world.episodes() == [] and status["episodes"] == 0
    assert not (world.base / "state/cursors.json").exists()


def test_a_transform_returning_episodes_is_checked_and_written(world, monkeypatch, tmp_path):
    world.grant(["api.example.com"])
    world.routes["/things"] = lambda q: (200, {"items": [{"id": "a", "day": "2026-11-26", "weight": 3}]})
    script = tmp_path / "transform.py"
    script.write_text("def transform(fetched, ctx):\n"
                      "    return [{'key': t['id'], 'name': 'Thing ' + t['id'], 'body': ctx['connector']['title'],"
                      " 'when': t['day']} for t in fetched['things']]\n")
    code, status = world.run(monkeypatch, custom_def(tmp_path, transform=True), secret=False, transform=script)
    assert code == 0 and world.episodes() == [[{"key": "a", "name": "Thing a", "body": "Things", "when": "2026-11-26"}]]
    script.write_text("def transform(fetched, ctx):\n    return [{'key': 'a', 'name': 'x', 'body': 'y'}]\n")
    code, status = world.run(monkeypatch, custom_def(tmp_path, transform=True), secret=False, transform=script)
    assert code == 1 and status["result"] == "failed: the script's episode 1 must have exactly key, name, body and when"


# ── facts ────────────────────────────────────────────────────────────────────────────────────────
def series() -> list[dict]:
    """The 21 days 2026-11-02 (a Monday) to 11-22 of daily sleep: 70.4, 74.0, then 78.4 over five
    days (11-18 absent, 11-21 without a score)."""
    items = [i for n in (1, 2, 3) for i in page(f"daily_sleep.p{n}.json")["data"] if i["day"] <= "2026-11-22"]
    return [{"day": i["day"], "item": i} for i in items]


def test_weekly_facts_over_a_fixed_21_day_series():
    weeks = facts.weekly(series(), "score", today=TODAY)
    assert [w["period"] for w in weeks] == ["2026-11-02", "2026-11-09", "2026-11-16"]
    last = weeks[-1]
    assert last["mean"] == pytest.approx(78.4) and (last["min"], last["max"], last["count"]) == (76, 80, 5)
    assert last["week"] == {"start": "2026-11-16", "end": "2026-11-22"}
    assert last["previous"]["mean"] == pytest.approx(74.0) and last["previous"]["count"] == 7
    assert last["trend"] == "higher"
    assert weeks[1]["trend"] == "higher" and weeks[0]["trend"] is None and weeks[0]["previous"] is None


def test_the_trend_band_is_three_percent():
    assert facts.trend(76.2, 74.0) == "about the same"     # +2.97%
    assert facts.trend(76.3, 74.0) == "higher"             # +3.11%
    assert facts.trend(71.8, 74.0) == "about the same"     # -2.97%
    assert facts.trend(71.7, 74.0) == "lower"


def test_only_complete_periods_make_facts():
    rows = series()
    assert [w["period"] for w in facts.weekly(rows, "score", today=dt.date(2026, 11, 22))] == ["2026-11-02", "2026-11-09"]
    assert facts.monthly(rows, "score", today=dt.date(2026, 11, 30)) == []
    [nov] = facts.monthly(rows, "score", today=dt.date(2026, 12, 1))
    assert nov["period"] == "2026-11" and nov["month"] == {"start": "2026-11-01", "end": "2026-11-30"} and nov["count"] == 19


def test_a_day_counts_its_largest_record():
    rows = [{"day": i["day"], "item": i} for i in page("sleep.json")["data"]]
    assert facts.daily(rows, "total_sleep_duration") == {dt.date(2026, 11, 25): 25920, dt.date(2026, 11, 26): 24300}


def test_facts_keep_to_periods_whose_previous_is_kept_whole():
    weeks = facts.weekly(series(), "score", today=TODAY, since=dt.date(2026, 11, 3))
    assert [w["period"] for w in weeks] == ["2026-11-16"]


def test_the_engine_runs_nothing_without_a_tls_check_to_skip():
    src = (ROOT / "connectors/engine/fetch.py").read_text()
    assert "CERT_NONE" not in src and "check_hostname" not in src and "_create_unverified_context" not in src

