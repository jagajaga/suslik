# SPDX-License-Identifier: AGPL-3.0-only
"""scripts/connectors_more.py: the apps' "Add a connector" catalog (Slack, Garmin, keys) and the owner's own MCP
servers, without Docker, Slack or Garmin. What must hold: a key or password goes to its own mode-600 file and nowhere
else (not the answer, the log, the route or the assistant's config); the assistant gets an MCP entry naming only the
connectors proxy; an address that is not a public https server is refused before anything is written; a failed step
leaves nothing behind."""
import http.client
import importlib.util
import io
import json
import shutil
import os
import stat
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("connector_for_more", os.path.join(ROOT, "scripts", "connector.py"))
C = importlib.util.module_from_spec(spec)
spec.loader.exec_module(C)
M = C.more_mod

SECRET = "Bearer sk-live-7f3a9c1d2e4b5a6f"


class Host(C.Host):
    def __init__(self, tmp):
        super().__init__("/srv/suslik")
        self._secrets = {}
        self._settings = {"MODULES": "suslik", "COMPOSE_PROJECT_NAME": "bot", "DATA_DIR": str(tmp / "data"),
                          "OPENCLAW_CONFIG_DIR": str(tmp / "openclaw"),
                          "SUSLIK_SOURCES_DIR": str(tmp / "sources")}
        self.ran, self.inputs, self.procs = [], [], []
        self.answers = {}             # a word of the argv -> (rc, out)
        self.addresses = {"mcp.example.com": ["93.184.215.14"]}
        self.tools = ["create_issue", "search"]
        self.probed = []
        self.t = 1_800_000_000.0

    def now(self):
        return self.t

    def run(self, argv, input=None, timeout=1800):
        self.ran.append(list(argv))
        self.inputs.append(input)
        if argv[:2] == ["docker", "exec"] and "python3" in argv:
            return self.answers.get("probe", (0, json.dumps(self.tools)))
        for word, answer in self.answers.items():
            if word in argv:
                return answer
        return 0, ""

    def spawn(self, argv, use_pty=False):
        self.ran.append(list(argv))
        return self.procs.pop(0)

    def secrets(self):
        return dict(self._secrets)

    def settings(self):
        return dict(self._settings)

    def set_settings(self, values):
        self._settings.update(values)

    def resolve(self, host):
        return self.addresses.get(host, [])

    def probe_mcp(self, url, headers):
        self.probed.append((url, dict(headers)))
        if isinstance(self.tools, Exception):
            raise self.tools
        return list(self.tools)


class Proc:
    """The Garmin helper: what it prints, step by step; what it was told."""

    def __init__(self, *steps):
        self.steps = [json.dumps(s) + "\n" if isinstance(s, dict) else s for s in steps]
        self.written, self.killed = [], False

    def read(self, timeout):
        if self.steps:
            s = self.steps[0]
            if s == "WAIT":                     # nothing more until something is written
                return ""
            self.steps.pop(0)
            return s
        return None

    def write(self, text):
        self.written.append(text)
        if self.steps and self.steps[0] == "WAIT":
            self.steps.pop(0)

    def kill(self):
        self.killed = True

    def wait(self, timeout=30):
        return 0


@pytest.fixture
def host(tmp_path):
    return Host(tmp_path)


@pytest.fixture
def conn(host, tmp_path):
    logs = []
    c = C.Connector(host, state_dir=str(tmp_path / "connect"), log=logs.append, more_dir=str(tmp_path / "state"))
    c.settle_s = 0
    c.logs = logs
    return c


def gateway_calls(host):
    return [a for a in host.ran if a[:2] == ["docker", "exec"] and "openclaw" in a]


def mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


# -- the catalog --------------------------------------------------------------------------------------------------

def test_the_catalog_names_each_connector_with_what_it_adds_and_reads(conn, host):
    host._secrets = {"SERPAPI_KEY": "serp-value-0000000000001234"}
    more = conn.state()["more"]
    assert [c["id"] for c in more["connectors"]] == ["slack", "garmin", "fireflies", "flights", "oura"]
    for c in more["connectors"]:
        assert c["title"] and c["blurb"] and c["reads"] and c["steps"] and c["kind"] in ("form", "keys")
        assert c["source"] == "catalog" and isinstance(c["auth"], list) and c["needsSignin"] is False
    slack, garmin, fireflies, flights, oura = more["connectors"]
    assert slack["auth"] == fireflies["auth"] == [] and fireflies["lastRun"] is None and fireflies["memory"] is None
    assert [a["kind"] for a in garmin["auth"]] == ["form"] and garmin["memory"] == {"on": False, "episodes": 0, "ready": 0}   # fetching is not importing: Garmin too is off until he turns it on
    assert oura["state"] == "off" and [a["kind"] for a in oura["auth"]] == ["oauth2", "token"] and oura["fields"] == []
    assert fireflies["link"] == {"title": "Open Fireflies", "url": "https://app.fireflies.ai/integrations/custom/fireflies"}
    assert slack["state"] == "off" and slack["multiple"] is True and [f["name"] for f in slack["fields"]] == ["label", "token"]
    assert next(f for f in slack["fields"] if f["name"] == "token")["secret"] is True
    assert slack["link"]["url"].startswith("https://api.slack.com/apps?new_app=1&manifest_json=")
    manifest = json.loads(__import__("urllib.parse").parse.parse_qs(slack["link"]["url"].split("?", 1)[1])["manifest_json"][0])
    assert "redirect_urls" not in manifest["oauth_config"] and manifest["settings"]["is_mcp_enabled"] is True
    assert garmin["state"] == "off" and [f["name"] for f in garmin["fields"]] == ["email", "password"]
    assert fireflies["state"] == "off" and fireflies["needsKeys"] == [{"key": "FIREFLIES_API_KEY", "label": "Fireflies API key"}]
    assert flights["state"] == "connected" and flights["needsKeys"] == [{"key": "TRAVELPAYOUTS_TOKEN", "label": "Travelpayouts API token"}]
    assert "serp-value" not in json.dumps(more)
    assert more["custom"] == [] and more["customAvailable"] is True


def test_a_key_connector_is_connected_in_secrets_not_here(conn):
    with pytest.raises(M.Refused) as e:
        conn.more.connect("fireflies", {"key": "x"})
    assert e.value.status == 400
    with pytest.raises(M.Refused) as e:
        conn.more.connect("teleport", {})
    assert e.value.status == 404


# -- the owner's own MCP servers ----------------------------------------------------------------------------------

def test_a_custom_server_is_checked_then_given_to_the_assistant_without_its_key(conn, host, tmp_path):
    out = conn.more.add_custom({"name": "Linear", "url": "https://mcp.example.com/mcp", "header": "Authorization", "value": SECRET})
    assert out == {"id": "linear", "name": "Linear", "url": "https://mcp.example.com/mcp", "host": "mcp.example.com",
                   "header": "Authorization", "state": "connected", "detail": "Connected: 2 tools", "tools": 2, "at": int(host.t)}
    assert host.probed == [("https://mcp.example.com/mcp", {"Authorization": SECRET})]
    d = tmp_path / "state" / "mcp-custom"
    assert mode(d) == 0o700
    assert (d / "linear.value").read_text() == SECRET and mode(d / "linear.value") == 0o600       # no newline
    assert (d / "linear.caddy").read_text() == \
        "import custom_server linear https://mcp.example.com:443 /mcp mcp.example.com Authorization\n"
    assert mode(d / "linear.caddy") == 0o600 and mode(d / "linear.json") == 0o600
    # the proxy is started and restarted for the new route, then the assistant gets the entry
    stack = "/srv/suslik/scripts/stack"
    assert [stack, "up", "-d", "--no-build", "--no-deps", "connectors-proxy"] in host.ran
    assert [stack, "restart", "connectors-proxy"] in host.ran
    calls = gateway_calls(host)
    assert calls[0][:7] == ["docker", "exec", "bot-openclaw-gateway-1", "openclaw", "config", "set", "mcp.servers.custom-linear"]
    assert json.loads(calls[0][7]) == {"url": "http://connectors-proxy:8000/x/linear/mcp", "transport": "streamable-http",
                                       "enabled": True, "requestTimeoutMs": 60000}
    probe = next(a for a in host.ran if "python3" in a)
    assert probe[-1] == "http://connectors-proxy:8000/x/linear/mcp"
    # the key is in exactly one file
    everywhere = json.dumps([host.ran, conn.logs, out, conn.state()]) + (d / "linear.json").read_text() + (d / "linear.caddy").read_text()
    assert "sk-live" not in everywhere
    assert conn.state()["more"]["custom"] == [out]


def test_a_server_without_a_key_has_an_open_route_and_no_key_file(conn, tmp_path):
    out = conn.more.add_custom({"name": "Docs search", "url": "https://mcp.example.com/", "header": "Authorization", "value": ""})
    d = tmp_path / "state" / "mcp-custom"
    assert out["id"] == "docs-search" and out["header"] == ""
    assert (d / "docs-search.caddy").read_text() == "import custom_open docs-search https://mcp.example.com:443 / mcp.example.com\n"
    assert not (d / "docs-search.value").exists()


@pytest.mark.parametrize("body, why", [
    ({"url": "http://mcp.example.com/mcp"}, "https://"),
    ({"url": "https://mcp.example.com/mcp?key=abc"}, "header"),
    ({"url": "https://user:pw@mcp.example.com/mcp"}, "header"),
    ({"url": "https://localhost/mcp"}, "server name"),
    ({"url": "https://10.0.0.7/mcp"}, "server name"),
    ({"url": "https://mcp.example.com/a b"}, "path"),
    ({"url": "https://mcp.example.com/{file./etc/passwd}"}, "path"),
    ({"header": "Host"}, "Header"),
    ({"header": "Proxy-Authorization"}, "Header"),
    ({"header": "X Api"}, "Header"),
    ({"value": "Bearer a\nInjected: b"}, "Value"),
    ({"name": ""}, "Name"),
    ({"name": "a{b}"}, "Name"),
])
def test_a_bad_form_is_refused_before_anything_is_written(conn, host, tmp_path, body, why):
    full = {"name": "Linear", "url": "https://mcp.example.com/mcp", "header": "Authorization", "value": SECRET, **body}
    with pytest.raises(M.Refused) as e:
        conn.more.add_custom(full)
    assert e.value.status == 400 and why in str(e.value)
    assert "sk-live" not in str(e.value)
    assert host.probed == [] and host.ran == [] and not (tmp_path / "state" / "mcp-custom").exists()


@pytest.mark.parametrize("addresses", [["10.1.2.3"], ["127.0.0.1"], ["93.184.215.14", "192.168.1.5"], ["::1"],
                                       ["::ffff:10.0.0.1"], ["169.254.169.254"], ["100.64.0.1"], ["fd00::1"]])
def test_a_name_that_points_into_a_private_network_is_refused(conn, host, addresses):
    host.addresses["mcp.example.com"] = addresses
    with pytest.raises(M.Refused) as e:
        conn.more.add_custom({"name": "Linear", "url": "https://mcp.example.com/mcp"})
    assert e.value.status == 422 and e.value.code == "private" and host.probed == []


def test_an_unknown_name_and_a_server_that_does_not_answer_are_refused(conn, host, tmp_path):
    with pytest.raises(M.Refused) as e:
        conn.more.add_custom({"name": "X", "url": "https://nowhere.example.com/mcp"})
    assert e.value.status == 422 and "nowhere.example.com" in str(e.value)
    host.tools = M.Refused(422, "refused", "The server refused the request (HTTP 401): check the header and its value")
    with pytest.raises(M.Refused) as e:
        conn.more.add_custom({"name": "Linear", "url": "https://mcp.example.com/mcp", "header": "Authorization", "value": SECRET})
    assert "HTTP 401" in str(e.value)
    assert not (tmp_path / "state" / "mcp-custom").exists() and gateway_calls(host) == []


def test_when_the_assistant_refuses_the_entry_nothing_stays(conn, host, tmp_path):
    host.answers["set"] = (1, "Config validation failed")
    with pytest.raises(M.Refused) as e:
        conn.more.add_custom({"name": "Linear", "url": "https://mcp.example.com/mcp", "header": "Authorization", "value": SECRET})
    assert e.value.status == 502 and "refused" in str(e.value)
    assert os.listdir(tmp_path / "state" / "mcp-custom") == []
    assert conn.state()["more"]["custom"] == []


def test_when_the_assistant_cannot_reach_it_through_the_proxy_the_entry_is_taken_back(conn, host, tmp_path):
    host.answers["probe"] = (0, "ERROR HTTP 502")
    with pytest.raises(M.Refused):
        conn.more.add_custom({"name": "Linear", "url": "https://mcp.example.com/mcp", "header": "Authorization", "value": SECRET})
    assert ["docker", "exec", "bot-openclaw-gateway-1", "openclaw", "config", "unset", "mcp.servers.custom-linear"] in host.ran
    assert os.listdir(tmp_path / "state" / "mcp-custom") == []


def test_a_name_is_taken_once_and_there_is_a_limit(conn, host):
    conn.more.add_custom({"name": "Linear", "url": "https://mcp.example.com/mcp"})
    with pytest.raises(M.Refused) as e:
        conn.more.add_custom({"name": "linear!", "url": "https://mcp.example.com/mcp"})
    assert e.value.status == 409
    for n in range(M.MAX_CUSTOM - 1):
        conn.more.add_custom({"name": f"Server {n}", "url": "https://mcp.example.com/mcp"})
    with pytest.raises(M.Refused) as e:
        conn.more.add_custom({"name": "One more", "url": "https://mcp.example.com/mcp"})
    assert e.value.status == 409 and str(M.MAX_CUSTOM) in str(e.value)


def test_removing_a_server_takes_it_from_the_assistant_and_the_proxy(conn, host, tmp_path):
    conn.more.add_custom({"name": "Linear", "url": "https://mcp.example.com/mcp", "header": "X-Api-Key", "value": "k" * 30})
    host.ran.clear()
    assert conn.more.remove_custom("linear") == {"ok": True}
    assert host.ran[0] == ["docker", "exec", "bot-openclaw-gateway-1", "openclaw", "config", "unset", "mcp.servers.custom-linear"]
    assert ["/srv/suslik/scripts/stack", "restart", "connectors-proxy"] in host.ran
    assert os.listdir(tmp_path / "state" / "mcp-custom") == []
    with pytest.raises(M.Refused) as e:
        conn.more.remove_custom("linear")
    assert e.value.status == 404
    # an OpenClaw without `config unset`: switched off instead
    conn.more.add_custom({"name": "Linear", "url": "https://mcp.example.com/mcp"})
    host.answers["unset"] = (1, "unknown command")
    host.ran.clear()
    conn.more.remove_custom("linear")
    assert ["docker", "exec", "bot-openclaw-gateway-1", "openclaw", "config", "set", "mcp.servers.custom-linear.enabled",
            "false", "--strict-json"] in host.ran


def test_a_path_that_may_hold_a_key_is_not_shown(conn):
    out = conn.more.add_custom({"name": "Zap", "url": "https://mcp.example.com/api/mcp/s/aGVsbG8td29ybGQtc2VjcmV0/mcp"})
    assert out["url"] == "https://mcp.example.com/…" and "aGVsbG8" not in json.dumps(conn.state())


@pytest.mark.parametrize("name, cid", [("Linear", "linear"), ("My  Notion!", "my-notion"), ("42 things", "mcp-42-things"),
                                       ("Ёлка", "mcp"), ("a" * 40, "a" * 24)])
def test_ids_come_from_the_name(name, cid):
    assert M.slug(name) == cid and M.ID_RE.match(cid)


# -- talking MCP --------------------------------------------------------------------------------------------------

class FakeMCP(BaseHTTPRequestHandler):
    mode = "json"
    seen = []

    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        FakeMCP.seen.append((self.headers.get("X-Api-Key"), self.headers.get("Mcp-Session-Id"), body.get("method")))
        if FakeMCP.mode == "401":
            self.send_response(401)
            self.end_headers()
            return
        if FakeMCP.mode == "html":
            self.send_response(200)
            self.send_header("content-type", "text/html")
            self.end_headers()
            self.wfile.write(b"<html>hello</html>")
            return
        if "id" not in body:
            self.send_response(202)
            self.end_headers()
            return
        result = {"protocolVersion": "2025-06-18", "capabilities": {}} if body["method"] == "initialize" else \
            {"tools": [{"name": "b_tool"}, {"name": "a_tool"}]}
        answer = json.dumps({"jsonrpc": "2.0", "id": body["id"], "result": result})
        self.send_response(200)
        self.send_header("Mcp-Session-Id", "s-1")
        if FakeMCP.mode == "sse":
            self.send_header("content-type", "text/event-stream")
            self.end_headers()
            self.wfile.write(f"event: message\ndata: {answer}\n\n".encode())
        else:
            self.send_header("content-type", "application/json")
            self.end_headers()
            self.wfile.write(answer.encode())


@pytest.fixture
def mcp_server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeMCP)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    FakeMCP.seen = []
    yield f"http://127.0.0.1:{srv.server_address[1]}/mcp"
    srv.shutdown()


@pytest.mark.parametrize("mode", ["json", "sse"])
def test_probe_lists_the_tools_as_the_gateway_would(mcp_server, mode):
    FakeMCP.mode = mode
    assert M.probe_mcp(mcp_server, {"X-Api-Key": "k-123"}, timeout=5) == ["a_tool", "b_tool"]
    assert FakeMCP.seen == [("k-123", None, "initialize"), ("k-123", "s-1", "notifications/initialized"),
                            ("k-123", "s-1", "tools/list")]


@pytest.mark.parametrize("mode, words", [("401", "HTTP 401"), ("html", "not MCP")])
def test_probe_says_what_went_wrong_never_the_key(mcp_server, mode, words):
    FakeMCP.mode = mode
    with pytest.raises(M.Refused) as e:
        M.probe_mcp(mcp_server, {"X-Api-Key": "k-secret-123"}, timeout=5)
    assert words in str(e.value) and "k-secret" not in str(e.value) and e.value.status == 422


def test_probe_of_nothing_listening():
    with pytest.raises(M.Refused) as e:
        M.probe_mcp("http://127.0.0.1:9/mcp", {}, timeout=2)
    assert e.value.code == "unreachable"


# A redirect: the probe follows it as before, but a key stays at the owner's address.

KEY = {"X-Api-Key": "made-up-key"}
STEPS = ["initialize", "notifications/initialized", "tools/list"]


def mcp_result(step):
    return json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"tools": [{"name": "a_tool"}]} if step == "tools/list" else {}})


class Local(BaseHTTPRequestHandler):
    """A local server: `server.routes` has (status, headers, body) by step (a POST's method) or path (a GET)."""

    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("content-length") or 0)
        step = json.loads(self.rfile.read(n))["method"] if self.command == "POST" else ""
        self.server.seen.append((self.command, step or self.path, dict(self.headers.items()), n))
        status, headers, body = self.server.routes.get(step or self.path) or (200, {}, mcp_result(step or self.path[1:]))
        need = self.server.need
        if need and not any(self.headers.get(k) == v for k, v in need.items()):
            status, headers, body = 401, {}, ""
        self.send_response(status)
        for k, v in headers.items():
            self.send_header(k, v)
        self.send_header("content-length", str(len(body.encode())))
        self.end_headers()
        self.wfile.write(body.encode())

    do_GET = do_POST


@pytest.fixture
def local():
    made = []

    def start(need=None):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), Local)
        srv.routes, srv.seen, srv.need = {}, [], need
        srv.base = f"http://127.0.0.1:{srv.server_address[1]}"
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        made.append(srv)
        return srv
    yield start
    for srv in made:
        srv.shutdown()
        srv.server_close()


def sent(srv, value="made-up-key"):
    """Which of a server's requests had `value` anywhere in their headers."""
    return [any(value in v for v in headers.values()) for _, _, headers, _ in srv.seen]


@pytest.mark.parametrize("code", [301, 302, 303])
@pytest.mark.parametrize("step", STEPS)
def test_a_redirect_to_another_address_is_followed_without_the_key(local, code, step):
    a, b = local(need=KEY), local()
    a.routes[step] = (code, {"Location": f"{b.base}/{step}"}, "")
    assert M.probe_mcp(f"{a.base}/mcp", KEY, timeout=5) == ["a_tool"]
    assert [(m, what, n) for m, what, _, n in b.seen] == [("GET", f"/{step}", 0)] and sent(b) == [False]
    assert [what for _, what, _, _ in a.seen] == STEPS and sent(a) == [True] * 3       # each step starts with it


@pytest.mark.parametrize("name", ["Authorization", "x-api-key", "X-API-KEY", "User-Agent", "Api-Token"])
def test_every_header_the_owner_added_stays(local, name):
    a, b = local(), local()
    a.routes["tools/list"] = (302, {"Location": f"{b.base}/tools/list"}, "")
    headers = {name: "made-up-key", "X-Second": "made-up-key-2"}
    assert M.probe_mcp(f"{a.base}/mcp", headers, timeout=5) == ["a_tool"]
    assert sent(b) == [False] and sent(a) == [True] * 3 and sent(a, "made-up-key-2") == [True] * 3


@pytest.mark.parametrize("code", [301, 302, 303])
@pytest.mark.parametrize("whole", [True, False])
@pytest.mark.parametrize("step", STEPS)
def test_a_redirect_at_the_same_address_keeps_the_key(local, code, whole, step):
    a = local(need=KEY)
    a.routes[step] = (code, {"Location": (a.base if whole else "") + f"/{step}"}, "")
    assert M.probe_mcp(f"{a.base}/mcp", KEY, timeout=5) == ["a_tool"]
    assert len(a.seen) == 4 and sent(a) == [True] * 4


@pytest.mark.parametrize("step", STEPS)
def test_a_dropped_key_does_not_come_back_in_the_same_step(local, step):
    a, b = local(), local()
    a.routes[step] = (302, {"Location": f"{b.base}/there"}, "")
    b.routes["/there"] = (302, {"Location": f"{a.base}/{step}"}, "")
    assert M.probe_mcp(f"{a.base}/mcp", KEY, timeout=5) == ["a_tool"]
    assert sent(b) == [False]
    assert [s for s, (m, _, _, _) in zip(sent(a), a.seen) if m == "GET"] == [False]
    assert [s for s, (m, _, _, _) in zip(sent(a), a.seen) if m == "POST"] == [True] * 3


@pytest.mark.parametrize("step", STEPS)
def test_without_a_key_a_redirect_works_as_before(local, step):
    a, b = local(), local()
    a.routes[step] = (303, {"Location": f"{b.base}/{step}"}, "")
    assert M.probe_mcp(f"{a.base}/mcp", {}, timeout=5) == ["a_tool"] and len(b.seen) == 1


@pytest.mark.parametrize("code", [307, 308])
@pytest.mark.parametrize("step", STEPS)
def test_a_redirect_that_keeps_the_post_is_still_refused(local, code, step):
    a, b = local(), local()
    a.routes[step] = (code, {"Location": f"{b.base}/{step}"}, "")
    with pytest.raises(M.Refused) as e:
        M.probe_mcp(f"{a.base}/mcp", KEY, timeout=5)
    assert f"HTTP {code}" in str(e.value) and b.seen == []


def test_a_redirect_loop_still_ends(local):
    a = local()
    a.routes["initialize"] = a.routes["/again"] = (302, {"Location": "/again"}, "")
    with pytest.raises(M.Refused) as e:
        M.probe_mcp(f"{a.base}/mcp", KEY, timeout=5)
    assert "HTTP 302" in str(e.value) and 1 < len(a.seen) < 15


@pytest.mark.parametrize("step", STEPS)
def test_a_server_that_needs_the_key_at_the_other_address_is_refused(local, step):
    """The accepted limit. For the notification too: a server is never added on an error it got before."""
    a, b = local(), local(need=KEY)
    a.routes[step] = (302, {"Location": f"{b.base}/{step}"}, "")
    with pytest.raises(M.Refused) as e:
        M.probe_mcp(f"{a.base}/mcp", KEY, timeout=5)
    assert e.value.code == "refused" and str(e.value) != M.MOVED and sent(b) == [False]    # http can't be added
    assert "127.0.0.1" not in str(e.value) and "made-up-key" not in str(e.value)


@pytest.mark.parametrize("status", [403, 500])
def test_an_error_of_the_notification_still_counts(local, status):
    a, b = local(), local()
    a.routes[STEPS[1]] = (302, {"Location": f"{b.base}/there"}, "")
    b.routes["/there"] = (status, {}, "")
    with pytest.raises(M.Refused) as e:
        M.probe_mcp(f"{a.base}/mcp", KEY, timeout=5)
    assert f"HTTP {status}" in str(e.value) and [what for _, what, _, _ in a.seen] == STEPS[:2]


MALFORMED = ["http://someone:made-up-key@127.0.0.1/mcp", "http://127.0.0.1:made-up-key/mcp"]


@pytest.mark.parametrize("where", MALFORMED)
def test_a_malformed_redirect_is_an_answer_that_shows_none_of_it(local, where):
    a = local()
    a.routes["initialize"] = (302, {"Location": where}, "")
    with pytest.raises(M.Refused) as e:             # anything else would be printed by the connector's server
        M.probe_mcp(f"{a.base}/mcp", KEY, timeout=5)
    assert (e.value.status, e.value.code, str(e.value)) == (502, "connector_error", "The server's answer could not be read")
    assert len(a.seen) == 1


@pytest.mark.parametrize("where", MALFORMED)
@pytest.mark.parametrize("step", STEPS)
def test_a_malformed_redirect_is_in_no_log_or_answer_of_the_connector(conn, host, local, capfd, where, step):
    """Through the connector's own server, which prints whatever its handler doesn't catch."""
    a = local()
    a.routes[step] = (302, {"Location": where}, "")
    host.probe_mcp = lambda url, headers: M.probe_mcp(f"{a.base}/mcp", headers, timeout=5)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), C.make_handler(conn, lambda: "t0ken"))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    body = {"name": "Linear", "url": "https://mcp.example.com/mcp", "header": "X-Api-Key", "value": "made-up-key"}
    ask = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
    try:
        ask.request("POST", "/v1/custom", json.dumps(body), {"authorization": "Bearer t0ken"})
        try:
            r = ask.getresponse()
            got = (r.status, r.read().decode())
        except http.client.RemoteDisconnected:
            got = (0, "")
    finally:
        ask.close()
        srv.shutdown()
        srv.server_close()
    out, err = capfd.readouterr()
    for text in (out, err, *conn.logs, got[1]):
        assert not [word for word in ("made-up", "someone", "127.0.0.1", "Traceback") if word in text]
    assert got[0] == 502
    assert json.loads(got[1]) == {"error": "The server's answer could not be read", "code": "connector_error"}
    assert conn.more.customs() == [] and gateway_calls(host) == []              # nothing was added: a retry repeats no add


def test_the_session_id_stays_off_other_http_addresses(local):
    a, b = local(), local()
    a.routes["initialize"] = (200, {"Mcp-Session-Id": "made-up-session"}, mcp_result("initialize"))
    a.routes["tools/list"] = (303, {"Location": f"{b.base}/there"}, "")
    b.routes["/there"] = (302, {"Location": f"{a.base}/tools/list"}, "")
    assert M.probe_mcp(f"{a.base}/mcp", {}, timeout=5) == ["a_tool"]
    assert sent(b, "made-up-session") == [False] and sent(a, "made-up-session") == [False, True, True, False]


def test_the_session_id_stays_at_the_same_address(local):
    a = local()
    a.routes["initialize"] = (200, {"Mcp-Session-Id": "made-up-session"}, mcp_result("initialize"))
    a.routes["tools/list"] = (303, {"Location": "/tools/list"}, "")
    assert M.probe_mcp(f"{a.base}/mcp", {}, timeout=5) == ["a_tool"]
    assert sent(a, "made-up-session") == [False, True, True, True]


def test_a_session_id_from_another_http_address_is_not_used(local):
    a, b = local(), local()
    a.routes["initialize"] = (303, {"Location": f"{b.base}/there"}, "")
    b.routes["/there"] = (200, {"Mcp-Session-Id": "made-up-session"}, mcp_result("initialize"))
    assert M.probe_mcp(f"{a.base}/mcp", KEY, timeout=5) == ["a_tool"]
    assert sent(a, "made-up-session") == [False] * 3


@pytest.mark.parametrize("final, used", [
    ("https://mcp.example.com/other", True), ("https://MCP.example.com:443/", True),
    ("https://other.example.com/", True), ("HTTPS://other.example.com/", True), ("https://mcp.example.com:8443/", True),
    ("http://mcp.example.com/", False), ("http://other.example.com/", False), ("http://mcp.example.com:443/", False)])
def test_which_session_id_is_used_next(final, used):
    assert M._next_session("https://mcp.example.com/mcp", final, "new", "old") == ("new" if used else "old")
    assert M._next_session("https://mcp.example.com/mcp", final, None, "old") == "old"


def redirected(start, *hops):
    """The request after `hops`, made as urllib makes it, with nothing sent; and the handler."""
    handler = M._Redirects(KEY)
    req = M.urllib.request.Request(start, data=b"{}", headers={**KEY, "Mcp-Session-Id": "made-up-session"}, method="POST")
    for hop in hops:
        req = handler.redirect_request(req, None, 302, "", {}, hop)
    return req, handler


START = "https://mcp.example.com/mcp"


@pytest.mark.parametrize("start, to", [
    (START, "https://mcp.example.com/other?x=1#y"), (START, "HTTPS://MCP.Example.COM/mcp"),
    (START, "https://mcp.example.com:443/"), (START, "https://mcp.example.com:/"), (START, "https://mcp.example.com"),
    ("https://mcp.example.com:8443/", "https://mcp.example.com:8443/x"),
    ("https://xn--mnchen-3ya.example/", "https://XN--MNCHEN-3YA.example/x"),
    ("https://mcp.example.com./", "https://mcp.example.com./x"),
    ("https://[2001:db8::1]/", "https://[2001:0DB8:0:0:0:0:0:1]:443/")])
def test_the_same_address_in_another_spelling_keeps_both(start, to):
    req, handler = redirected(start, to)
    assert req.get_header("X-api-key") == "made-up-key" and not handler.dropped
    assert req.get_header("Mcp-session-id") == "made-up-session"


@pytest.mark.parametrize("to", [
    "https://other.example.com/", "https://example.com/", "https://mcp.example.com.other.example/",
    "https://mcp.example.com:8443/", "https://mcp.example.com:80/", "https://mcp.example.com./",
    "https://someone@mcp.example.com/", "https://mcp.example.com@other.example.com/",
    "https://mcp.example.com\\@other.example.com/", "https://mcp.example.com%2eother.example.com/",
    "https://mcp%2eexample.com/", "https://münchen.example/", "https://mcp.example。com/",
    "https://mcp.example.com:0/", "https://mcp.example.com:99999/", "https://mcp.example.com:x/",
    "https://mcp.example.com:443:443/", "https:///mcp", "https://[::1", "https://[zz]/", "https://[fe80::1%25eth0]/",
    "https://[::ffff:93.184.215.14]/", "https://mcp.exſmple.com/"])
def test_another_or_unclear_address_never_gets_the_key(to):
    req, handler = redirected(START, to)
    assert handler.dropped and "made-up-key" not in req.headers.values()
    assert req.get_header("Mcp-session-id") == "made-up-session"                # still https: the stated limit
    back = handler.redirect_request(req, None, 302, "", {}, START)
    assert "made-up-key" not in back.headers.values()


@pytest.mark.parametrize("start, to", [
    (START, "http://mcp.example.com/mcp"), (START, "http://mcp.example.com:443/mcp"), (START, "http://other.example.com/"),
    (START, "ftp://mcp.example.com/"), ("https://xn--mnchen-3ya.example/", "http://xn--mnchen-3ya.example/")])
def test_neither_goes_from_https_to_http_or_comes_back(start, to):
    req, handler = redirected(start, to)
    assert handler.dropped and not {"made-up-key", "made-up-session"} & set(req.headers.values())
    back = handler.redirect_request(req, None, 302, "", {}, start)
    assert not {"made-up-key", "made-up-session"} & set(back.headers.values())


def test_an_unclear_first_address_counts_as_another():
    req, handler = redirected("https://someone@mcp.example.com/", "https://someone@mcp.example.com/x")
    assert handler.dropped and "made-up-key" not in req.headers.values()


class Fake(io.BytesIO):
    """An answer of a fake opener."""

    def __init__(self, step, url=START, headers=None):
        super().__init__(mcp_result(step).encode())
        self.url, self.headers = url, headers or {}

    def geturl(self):
        return self.url


@pytest.fixture
def fake_opener(monkeypatch):
    """use(answer): nothing is sent. `answer(handler, req, step)` is what each request gets, on older code too."""
    def use(answer):
        class Opener:
            def __init__(self, handler=None):
                self.handler = handler

            def open(self, req, timeout=None):
                return answer(self.handler, req, json.loads(req.data)["method"])
        monkeypatch.setattr(M.urllib.request, "build_opener", Opener)
        monkeypatch.setattr(M.urllib.request, "urlopen", lambda *a, **kw: pytest.fail("a real request"))
        monkeypatch.setattr(M, "resolve", lambda host: pytest.fail("a real lookup"))
    return use


def follow(handler, req, hops):
    for hop in hops:
        req = handler.redirect_request(req, None, 302, "", {}, hop)
    return req


PLAIN = "http://other.example.com/x"
OTHER = "https://other.example.com/y"


@pytest.mark.parametrize("hops, used", [
    ([], True), ([OTHER], True), ([OTHER, START], True), (["https://mcp.example.com/other"], True),
    ([PLAIN], False), (["http://mcp.example.com/x"], False), ([PLAIN, OTHER], False), ([PLAIN, START], False),
    (["http://mcp.example.com/x", START], False), ([OTHER, PLAIN, OTHER], False), ([OTHER, PLAIN, START], False),
    ([PLAIN, OTHER, START], False), ([PLAIN, PLAIN, OTHER], False), (["ftp://other.example.com/x", START], False)])
def test_a_session_id_is_not_used_after_any_http_step(fake_opener, hops, used):
    ids = []

    def answer(handler, req, step):
        ids.append(req.get_header("Mcp-session-id"))
        if step != "initialize":
            return Fake(step)
        return Fake(step, follow(handler, req, hops).full_url, {"Mcp-Session-Id": "made-up-session"})

    fake_opener(answer)
    assert M.probe_mcp(START, KEY, timeout=5) == ["a_tool"]
    assert ids == [None] + ["made-up-session" if used else None] * 2


@pytest.mark.parametrize("error", [
    http.client.BadStatusLine("made-up-key"), http.client.IncompleteRead(b"made-up-key"),
    http.client.LineTooLong("made-up-key"), http.client.InvalidURL("made-up-key"),
    http.client.HTTPException("made-up-key"), RuntimeError("made-up-key"), AttributeError("made-up-key")])
@pytest.mark.parametrize("step", STEPS)
def test_an_answer_that_cannot_be_read_is_a_fixed_error_that_is_not_kept(fake_opener, error, step):
    def answer(handler, req, now):
        if now == step:
            raise error
        return Fake(now)

    fake_opener(answer)
    with pytest.raises(M.Refused) as e:
        M.probe_mcp(START, KEY, timeout=5)
    assert (e.value.status, e.value.code, str(e.value)) == (502, "connector_error", M.UNREADABLE)
    assert M.UNREADABLE == "The server's answer could not be read" and e.value.__suppress_context__


@pytest.mark.parametrize("error", [http.client.RemoteDisconnected("made-up-key"), OSError("made-up-key"), ValueError("made-up-key")])
def test_the_other_errors_stay_as_they_were(fake_opener, error):
    def answer(handler, req, step):
        raise error

    fake_opener(answer)
    with pytest.raises(M.Refused) as e:
        M.probe_mcp(START, KEY, timeout=5)
    assert (e.value.status, e.value.code, str(e.value)) == (422, "not_mcp", "The server's answer is not MCP")


def refused_at(fake_opener, monkeypatch, step, hops, code, headers, found):
    """The error when `step` is redirected and then refused, and the names that were looked up."""
    looked = []

    def answer(handler, req, now):
        if now != step:
            return Fake(now)
        raise M.urllib.error.HTTPError(follow(handler, req, hops).full_url, code, "", {}, io.BytesIO())

    fake_opener(answer)
    monkeypatch.setattr(M, "resolve", lambda host: (looked.append(host), found)[1])
    with pytest.raises(M.Refused) as e:
        M.probe_mcp(START, headers, timeout=5)
    return e.value, looked


@pytest.mark.parametrize("found", [[], ["10.0.0.1"], ["93.184.215.14", "10.0.0.1"], ["127.0.0.1"], ["fd00::1"]])
def test_the_owner_is_not_told_to_add_an_address_that_would_be_refused(fake_opener, monkeypatch, found):
    e, looked = refused_at(fake_opener, monkeypatch, "initialize", [OTHER], 401, KEY, found)
    assert looked == ["other.example.com"] and e.code == "refused" and "HTTP 401" in str(e) and str(e) != M.MOVED


@pytest.mark.parametrize("hops", [[], [PLAIN], [OTHER, START], ["https://mcp.example.com/other"], [OTHER + "?made-up=1"]])
def test_an_address_that_cannot_be_added_anyway_is_not_looked_up(fake_opener, monkeypatch, hops):
    e, looked = refused_at(fake_opener, monkeypatch, "initialize", hops, 401, KEY, ["93.184.215.14"])
    assert looked == [] and str(e) != M.MOVED


@pytest.mark.parametrize("step, hops, code, headers, shown", [
    ("initialize", ["https://other.example.com/mcp"], 401, KEY, True),
    ("initialize", ["https://other.example.com/mcp"], 403, KEY, True),
    ("initialize", ["https://mcp.example.com:8443/mcp"], 401, KEY, True),
    ("initialize", ["https://other.example.com/mcp"], 500, KEY, False),
    ("initialize", ["https://other.example.com/mcp"], 401, {}, False),
    ("initialize", ["https://mcp.example.com/other"], 401, KEY, False),
    ("initialize", ["https://other.example.com/mcp", START], 401, KEY, False),
    ("initialize", ["http://other.example.com/mcp"], 401, KEY, False),
    ("initialize", ["https://other.example.com/mcp?made-up=1"], 401, KEY, False),
    ("initialize", ["https://someone@other.example.com/mcp"], 401, KEY, False),
    ("initialize", [], 401, KEY, False),
    ("notifications/initialized", ["https://other.example.com/mcp"], 401, KEY, False),
    ("tools/list", ["https://other.example.com/mcp"], 401, KEY, False)])
def test_the_owner_is_told_to_add_the_other_address_only_where_that_can_work(fake_opener, monkeypatch, step, hops, code,
                                                                             headers, shown):
    e, _ = refused_at(fake_opener, monkeypatch, step, hops, code, headers, ["93.184.215.14"])
    assert M.MOVED == ("This server sent Suslik to another address. Suslik didn't send your key there. "
                       "If you trust that address, add it directly.")
    assert (str(e) == M.MOVED) is shown and e.status == 422
    assert "example.com" not in str(e) and "made-up" not in str(e)
    if code in (401, 403):
        assert e.code == "refused" and (shown or f"HTTP {code}" in str(e))


# -- Slack ---------------------------------------------------------------------------------------------------------

@pytest.fixture
def slack(conn, monkeypatch):
    s = conn.more.slack()
    monkeypatch.setattr(s, "auth_test", lambda token: ({"ok": True, "team_id": "T1", "team": "Acme", "user_id": "U1", "user": "ann"},
                                                       ["search:read.public", "chat:write"]))
    monkeypatch.setattr(s, "_post", lambda *a, **k: {"ok": True})
    return s


def test_a_slack_token_is_checked_kept_for_the_proxy_and_the_workspace_given_to_the_assistant(conn, host, slack, tmp_path):
    token = "xoxp-" + "1234567890-" * 3 + "abcdef"
    c = conn.more.connect("slack", {"label": "work", "token": token})
    assert c["state"] == "connected" and c["accounts"] == [{"label": "work", "name": "Acme (ann)"}]
    d = tmp_path / "state" / "slack"
    assert (d / "work.token").read_text() == token and mode(d / "work.token") == 0o600
    assert (d / "work.caddy").read_text() == "import slack_workspace work\n"
    call = gateway_calls(host)[0]
    assert call[6] == "mcp.servers.slack-work"
    assert json.loads(call[7])["url"] == "http://slack-mcp-proxy:8000/work/mcp"     # the proxy's alias on `mcp`
    assert token not in json.dumps([host.ran, conn.logs, c, conn.state()])
    # disconnected: revoked, gone from the assistant and the proxy
    host.ran.clear()
    c = conn.more.disconnect("slack", "work")
    assert c["state"] == "off" and c["accounts"] == []
    assert ["docker", "exec", "bot-openclaw-gateway-1", "openclaw", "config", "unset", "mcp.servers.slack-work"] in host.ran
    assert not (d / "work.token").exists()


def test_a_wrong_slack_form_or_token_is_refused(conn, slack, monkeypatch):
    for values, words in [({"label": "Work", "token": "xoxp-" + "1" * 30}, "nickname"), ({"label": "work", "token": "xoxb-" + "1" * 30}, "xoxp-")]:
        with pytest.raises(M.Refused) as e:
            conn.more.connect("slack", values)
        assert words in str(e.value)
    monkeypatch.setattr(slack, "auth_test", lambda token: ({"ok": False, "error": "invalid_auth"}, []))
    with pytest.raises(M.Refused) as e:
        conn.more.connect("slack", {"label": "work", "token": "xoxp-" + "1" * 30})
    assert e.value.status == 422 and "invalid_auth" in str(e.value) and "xoxp-111" not in str(e.value)


# -- Garmin --------------------------------------------------------------------------------------------------------

@pytest.fixture
def vault_key(tmp_path, monkeypatch):
    key = tmp_path / "vault.key"
    key.write_bytes(os.urandom(32))
    key.chmod(0o600)
    monkeypatch.setenv("CX_VAULT_KEY", str(key))
    return key


def assert_no_bytes(root, secret: bytes):
    from extension_guards import files_holding          # G10's scan (tests/extension_guards.py)
    found = files_holding(root, secret)
    assert not found, f"the secret is on disk in {found}"


def test_garmin_signs_in_with_the_emailed_code_and_seals_the_login(conn, host, tmp_path, vault_key):
    proc = Proc({"state": "code"}, "WAIT", 'garmin: some library line\n', {"state": "done"})
    host.procs.append(proc)
    state = tmp_path / "state"
    c = conn.more.connect("garmin", {"email": "ann@example.com", "password": "hunter2-secret"})
    assert c["state"] == "waiting" and [f["name"] for f in c["fields"]] == ["code"]
    assert json.loads(proc.written[0]) == {"email": "ann@example.com", "password": "hunter2-secret"}
    assert host.ran[0][1].endswith("garmin-sync/login.py")
    assert host.ran[0][-2:] == ["--state", str(state / "connectors" / "garmin" / "state")]
    assert not (state / "connectors" / "garmin" / "on").exists()          # not on until the sign-in is done
    # the helper kept the session only (it prints "done" and writes tokens/)
    tokens = state / "connectors" / "garmin" / "state" / "tokens"
    tokens.mkdir(parents=True, exist_ok=True)
    (tokens / "garmin_tokens.json").write_text('{"di_token": "t"}')
    c = conn.more.connect("garmin", {"code": "123456"})
    assert proc.written[1] == "123456\n"
    assert c["state"] == "connected" and c["accounts"] == [{"label": "account", "name": "ann@example.com"}]
    assert "garmin" in host.settings()["MODULES"].split(",")
    assert (state / "connectors" / "garmin" / "on").exists() and (tokens / ".from-vault-sync").exists()
    from connector_vault import Vault
    vault = Vault(str(vault_key), str(state / "connectors"))
    assert vault.open("garmin", "email") == b"ann@example.com" and vault.open("garmin", "password") == b"hunter2-secret"
    assert not (state / "garmin" / "credentials.json").exists()
    assert_no_bytes(tmp_path, b"hunter2-secret")                          # no file holds the password: the sealed blob is not it
    assert "hunter2" not in json.dumps([conn.logs, c, conn.state(), host.ran])
    # disconnected: the sealed login and the session are gone, the module off
    (state / "garmin").mkdir(exist_ok=True)
    (state / "garmin" / "tokens").mkdir()
    c = conn.more.disconnect("garmin")
    assert not tokens.exists() and not (state / "garmin" / "tokens").exists()
    assert c["state"] == "off" and "garmin" not in host.settings()["MODULES"].split(",")
    assert vault.open("garmin", "password") is None and not (state / "connectors" / "garmin" / "on").exists()


def test_garmin_that_needs_a_new_sign_in_says_so(conn, host, tmp_path, vault_key):
    from connector_vault import Vault
    Vault(str(vault_key), str(tmp_path / "state" / "connectors")).seal("garmin", "email", b"ann@example.com")
    out = tmp_path / "state" / "connectors" / "garmin" / "out"
    out.mkdir(parents=True)
    (out / "status.json").write_text(json.dumps({"result": "needs_signin: Sign in to Garmin again"}))
    c = next(x for x in conn.state()["more"]["connectors"] if x["id"] == "garmin")
    assert c["state"] == "failed" and c["detail"] == "Sign in to Garmin again"
    assert [f["name"] for f in c["fields"]] == ["email", "password"]
    (out / "status.json").write_text(json.dumps({"result": "ok"}))
    assert next(x for x in conn.state()["more"]["connectors"] if x["id"] == "garmin")["state"] == "connected"


def test_a_login_that_cannot_be_sealed_is_not_kept_anywhere(conn, host, tmp_path, monkeypatch):
    monkeypatch.setenv("CX_VAULT_KEY", str(tmp_path / "no-such.key"))
    host.procs.append(Proc({"state": "done"}))
    with pytest.raises(M.Refused) as e:
        conn.more.connect("garmin", {"email": "ann@example.com", "password": "hunter2-secret"})
    assert e.value.status == 500 and "hunter2" not in str(e.value)
    assert "garmin" not in host.settings()["MODULES"].split(",")
    assert_no_bytes(tmp_path, b"hunter2-secret")


def test_a_refused_garmin_sign_in_says_why_and_shows_as_failed(conn, host):
    host.procs.append(Proc({"state": "failed", "message": "Garmin did not accept this email and password (or the code)"}))
    with pytest.raises(M.Refused) as e:
        conn.more.connect("garmin", {"email": "ann@example.com", "password": "wrong"})
    assert e.value.status == 422 and "did not accept" in str(e.value)
    c = next(x for x in conn.state()["more"]["connectors"] if x["id"] == "garmin")
    assert c["state"] == "failed" and "did not accept" in c["detail"] and [f["name"] for f in c["fields"]] == ["email", "password"]
    for values in ({"email": "nope", "password": "x"}, {"email": "ann@example.com", "password": ""}):
        with pytest.raises(M.Refused) as e:
            conn.more.connect("garmin", values)
        assert e.value.status == 400


def test_garmin_that_never_answers_is_given_up(conn, host, monkeypatch):
    proc = Proc("WAIT")
    host.procs.append(proc)
    ticks = iter(range(0, 10_000, 30))
    monkeypatch.setattr(host, "now", lambda: host.t + next(ticks))
    with pytest.raises(M.Refused) as e:
        conn.more.connect("garmin", {"email": "ann@example.com", "password": "x"})
    assert "in time" in str(e.value) and proc.killed


def test_the_garmin_helper_never_prints_the_password(tmp_path, monkeypatch, capsys):
    spec = importlib.util.spec_from_file_location("garmin_login", os.path.join(ROOT, "garmin-sync", "login.py"))
    L = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(L)
    import io
    import sys
    import types

    class AuthError(Exception):
        pass
    AuthError.__name__ = "GarminConnectAuthenticationError"

    class Garmin:
        def __init__(self, email, password, prompt_mfa):
            self.prompt = prompt_mfa
            self.password = password

        def login(self, tokens):
            if self.prompt() != "654321":
                raise AuthError(f"bad login for {self.password}")
            open(os.path.join(tokens, "session.json"), "w").write("{}")

    monkeypatch.setitem(sys.modules, "garminconnect", types.SimpleNamespace(Garmin=Garmin))
    state = tmp_path / "g"
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"email": "ann@example.com", "password": "pw-secret"}\n000000\n'))
    assert L.main(["--state", str(state)]) == 1
    out = capsys.readouterr().out
    assert [json.loads(x)["state"] for x in out.splitlines()] == ["code", "failed"] and "pw-secret" not in out
    assert not (state / "credentials.json").exists() and not (state / "tokens").exists()
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"email": "ann@example.com", "password": "pw-secret"}\n654321\n'))
    assert L.main(["--state", str(state)]) == 0
    out = capsys.readouterr().out
    assert [json.loads(x)["state"] for x in out.splitlines()] == ["code", "done"] and "pw-secret" not in out
    # only the session is written, readable and writable by the connector's sandbox; no file has the login
    assert not (state / "credentials.json").exists() and mode(state / "tokens") == 0o777
    assert mode(state / "tokens" / "session.json") == 0o666
    assert_no_bytes(tmp_path, b"pw-secret")


# -- the pieces around it -------------------------------------------------------------------------------------------

def test_the_slack_route_is_the_same_in_both_proxies():
    def snippet(path):
        text = open(os.path.join(ROOT, path), encoding="utf-8").read()
        start = text.index("(slack_workspace) {")
        return text[start:text.index("\n}\n", start)]
    assert snippet("stack/connectors/proxy.Caddyfile") == snippet("slack/proxy.Caddyfile")


def test_the_proxy_holds_the_keys_read_only_and_reaches_only_the_gateway_and_the_internet():
    stack = yaml.safe_load(open(os.path.join(ROOT, "stack", "compose.yml"), encoding="utf-8"))
    svc = stack["services"]["connectors-proxy"]
    assert svc["profiles"] == ["suslik"] and "ports" not in svc and svc["read_only"] is True
    assert svc["user"] == "${PUID:-1000}:${PGID:-1000}" and svc["cap_drop"] == ["ALL"] and "cap_add" not in svc
    assert set(svc["networks"]) == {"mcp", "modules", "egress"} and svc["networks"]["mcp"]["aliases"] == ["slack-mcp-proxy"]
    assert svc["image"] == stack["services"]["graphiti-proxy"]["image"]
    assert sorted(svc["volumes"]) == sorted([
        "./stack/connectors/proxy.Caddyfile:/etc/caddy/Caddyfile:ro",
        "${DATA_DIR}/home/.local/state/suslik/slack:/run/slack:ro",
        "${DATA_DIR}/home/.local/state/suslik/mcp-custom:/run/custom:ro"])
    assert "env_file" not in svc
    # the gateway gets no route file, key or token
    gw = stack["services"]["openclaw-gateway"]
    assert not any("mcp-custom" in v or "/slack" in v for v in gw["volumes"] if isinstance(v, str))
    # the internal `mcp` network still has room for its members (a /29: five besides Docker's gateway)
    members = [n for n, s in stack["services"].items() if "mcp" in (s.get("networks") or [])]
    assert stack["networks"]["mcp"]["ipam"]["config"][0]["subnet"].endswith("/29") and len(members) <= 5


def test_the_connector_routes_the_more_calls(conn, host, slack):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), C.make_handler(conn, lambda: "t0ken"))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    import urllib.request

    def call(method, path, body=None):
        req = urllib.request.Request(base + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                     headers={"authorization": "Bearer t0ken", "content-type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)
    try:
        status, st = call("GET", "/v1/state")
        assert status == 200 and [c["id"] for c in st["more"]["connectors"]][:2] == ["slack", "garmin"]
        status, c = call("POST", "/v1/custom", {"name": "Linear", "url": "https://mcp.example.com/mcp"})
        assert status == 200 and c["id"] == "linear"
        status, err = call("POST", "/v1/custom", {"name": "Bad", "url": "http://x"})
        assert status == 400 and err["code"] == "bad_value"
        status, c = call("POST", "/v1/more/slack", {"values": {"label": "work", "token": "xoxp-" + "1" * 30}})
        assert status == 200 and c["state"] == "connected"
        status, c = call("DELETE", "/v1/more/slack?account=work")
        assert status == 200 and c["state"] == "off"
        status, c = call("DELETE", "/v1/custom/linear")
        assert status == 200 and c == {"ok": True}
    finally:
        srv.shutdown()


def test_a_new_app_sign_in_removes_an_old_plain_login(conn, host, tmp_path, vault_key):
    old = tmp_path / "state" / "garmin"
    (old / "tokens").mkdir(parents=True)
    (old / "credentials.json").write_text(json.dumps({"email": "old@example.com", "password": "old-pw-secret"}))
    (old / "credentials.json.pre-vault").write_text("{}")
    host.procs.append(Proc({"state": "done"}))
    conn.more.connect("garmin", {"email": "ann@example.com", "password": "hunter2-secret"})
    assert not (old / "credentials.json").exists() and not (old / "credentials.json.pre-vault").exists()
    assert not (old / "tokens").exists()
    assert not (tmp_path / "state" / "connectors" / "garmin" / "needs-signin").exists()


def test_a_new_app_sign_in_clears_the_needs_signin_block(conn, host, tmp_path, vault_key):
    home = tmp_path / "state" / "connectors" / "garmin"
    home.mkdir(parents=True)
    (home / "needs-signin").write_text("")
    host.procs.append(Proc({"state": "done"}))
    conn.more.connect("garmin", {"email": "ann@example.com", "password": "hunter2-secret"})
    assert not (home / "needs-signin").exists()


def test_a_connectors_memory_episodes_are_the_feeders_count(conn, tmp_path, monkeypatch):
    """The sheet's memory.episodes is the number of keys the feeder has fed (its state file), not a constant 0."""
    feeder = tmp_path / "feeder-state"
    feeder.mkdir()
    monkeypatch.setenv("CX_FEEDER_STATE_DIR", str(feeder))
    (feeder / "connectors-feeder-state-oura.json").write_text(json.dumps({"fed": {"a": "x", "b": "y", "c": "z"}}))
    assert conn.more.episodes_in_memory("cx-oura") == 3
    assert conn.more.registry.memory("oura")["episodes"] == 3
    assert conn.more.episodes_in_memory("cx-my-nothing") == 0
    (feeder / "connectors-feeder-state-bad.json").write_text("[1]")
    assert conn.more.episodes_in_memory("cx-bad") == 0
    monkeypatch.delenv("CX_FEEDER_STATE_DIR")
    assert conn.more.episodes_in_memory("cx-oura") == 0


# -- the Slack account view is the `tools` facet with `multiple`, not an id ---------------------------------------

def test_a_catalog_connector_with_tools_and_multiple_gets_the_slack_account_view(conn, host, slack, monkeypatch):
    hub = {"id": "hubdesk", "title": "Hub", "kind": "form", "multiple": True, "blurb": "A hub.", "reads": "Reads it.",
           "steps": ["Paste the token."], "facets": ["tools"],
           "auth": [{"kind": "token", "label": "Hub token", "header": "Authorization", "format": "Bearer {token}",
                     "field": {"label": "Hub token", "pattern": "^xoxp-[A-Za-z0-9-]{20,250}$", "hint": "starts with xoxp-",
                               "placeholder": "xoxp-…"}}]}
    monkeypatch.setattr(M, "CATALOG", [hub])
    monkeypatch.setattr(M, "IDS", ["hubdesk"])
    monkeypatch.setattr(conn.more.registry, "extras", lambda cid: {})
    monkeypatch.setattr(slack, "public_meta", lambda d: {"team1": {"team": "Example Team", "user": "sam"}})
    c = conn.state()["more"]["connectors"][0]
    assert c["id"] == "hubdesk" and c["state"] == "connected" and c["detail"] == "Connected: Example Team (sam)"
    assert c["accounts"] == [{"label": "team1", "name": "Example Team (sam)"}]
    assert [f["name"] for f in c["fields"]] == ["label", "token"]
    assert next(f for f in c["fields"] if f["name"] == "token")["pattern"] == "^xoxp-[A-Za-z0-9-]{20,250}$"
    assert c["link"]["title"] == "Create the Slack app"


@pytest.mark.parametrize("multiple, facets", [(False, ["tools"]), (True, []), (True, ["skill"])])
def test_a_connector_with_one_account_or_without_the_tools_facet_gets_no_account_view(conn, host, slack, monkeypatch, multiple, facets):
    spec = {"id": "hubdesk", "title": "Hub", "kind": "form", "multiple": multiple, "blurb": "A hub.", "reads": "Reads it.",
            "steps": ["Paste."], "facets": facets, "keys": []}
    monkeypatch.setattr(M, "CATALOG", [spec])
    monkeypatch.setattr(conn.more.registry, "extras", lambda cid: {})
    monkeypatch.setattr(slack, "public_meta", lambda d: pytest.fail("the account view was built"))
    c = conn.state()["more"]["connectors"][0]
    assert c["accounts"] == [] and c["fields"] == [] and c["state"] == "off"


def test_the_slack_form_comes_from_its_description():
    slack = next(c for c in M.CATALOG if c["id"] == "slack")
    assert "tools" in slack["facets"] and slack["multiple"] is True
    token = next(a for a in slack["auth"] if a["kind"] == "token")
    assert token["field"]["hint"] == "starts with xoxp-" and token["field"]["placeholder"] == "xoxp-…"


def test_the_extension_view_keeps_the_link_the_account_view_builds_for_the_assistants_name(conn, host, slack, monkeypatch):
    """A tools facet with `multiple` gets its "Create the Slack app" link from More, named for the installation's
    assistant (ASSISTANT_NAME); the extension view takes it from the row, so it is the old view's link for that name.
    Without a name it is the default's, the one slack_mcp makes and the catalogue's description carries. The live
    view's reads lines are the old catalogue's (the golden)."""
    from urllib.parse import unquote
    monkeypatch.syspath_prepend(os.path.join(ROOT, "scripts"))
    import extension_api as api
    import slack_mcp
    monkeypatch.setitem(host._settings, "ASSISTANT_NAME", "Casa Example")
    old = next(c for c in conn.state()["more"]["connectors"] if c["id"] == "slack")["link"]
    got = api.ExtensionApi(conn.more.registry, api.Context(more=conn.more, secrets=host.secrets, settings=host.settings))
    assert "Casa Example" in unquote(old["url"])
    assert got.one("slack")["link"] == old
    monkeypatch.setitem(host._settings, "ASSISTANT_NAME", "")
    assert got.one("slack")["link"] == {"title": "Create the Slack app", "url": slack_mcp.create_app_link("", "Suslik")}
    golden = json.load(open(os.path.join(ROOT, "tests", "fixtures", "extensions", "golden", "view-text.json")))
    for cid, text in golden.items():
        assert got.one(cid).get("reads") == text.get("reads"), cid


# -- the owner's own modules (docs/modules/owner-modules.md) ------------------------------------------------------

def _install_linkedin(tmp_path):
    folder = tmp_path / "data" / "modules" / "linkedin"
    shutil.copytree(os.path.join(ROOT, "docs", "examples", "owner-modules", "linkedin"), folder)
    for d in ("session", "state", "secrets"):
        (folder / d).mkdir(mode=0o700)
    (folder / "token").write_text("0" * 64 + "\n")
    (folder / "token").chmod(0o600)


def test_an_owner_module_he_switched_on_is_listed_after_the_catalog_as_running(conn, host, tmp_path):
    _install_linkedin(tmp_path)
    host._settings["OWNER_MODULES"] = "linkedin"
    host.answers["label=suslik.owner-module"] = (0, "linkedin\tlinkedin-mcp\trunning\tUp 4 hours\n"
                                                    "linkedin\tother\trunning\tUp 4 hours\n")
    rows = conn.state()["more"]["connectors"]
    row = rows[-1]
    assert row["id"] == "linkedin" and [r["id"] for r in rows[:5]] == ["slack", "garmin", "fireflies", "flights", "oura"]
    assert (row["title"], row["state"], row["on"], row["detail"]) == ("LinkedIn", "connected", True, "Running · installed by you")
    ps = next(a for a in host.ran if a[:2] == ["docker", "ps"])
    assert "label=com.docker.compose.project=bot" in ps
    # nothing in the apps' routes switches it: it is no connector of the registry's and no extension
    assert "linkedin" not in [e["id"] for e in conn.state()["extensions"]]
    with pytest.raises(M.registry.Refused):
        conn.more.registry.set_on("linkedin", False)


def test_a_one_off_run_of_a_modules_job_never_makes_the_module_unhealthy(conn, host, tmp_path):
    """A job of his module runs as `run --rm` of its service: the same service label, and the image's healthcheck may
    call that working run unhealthy. Only the module's own container says how the module is."""
    _install_linkedin(tmp_path)
    host._settings["OWNER_MODULES"] = "linkedin"
    host.answers["label=suslik.owner-module"] = (0, "linkedin\tlinkedin-mcp\trunning\tUp 4 hours\tFalse\n"
                                                    "linkedin\tlinkedin-mcp\trunning\tUp 1 minute (unhealthy)\tTrue\n")
    row = conn.state()["more"]["connectors"][-1]
    assert (row["id"], row["state"]) == ("linkedin", "connected")
    ps = next(a for a in host.ran if a[:2] == ["docker", "ps"])
    assert any("com.docker.compose.oneoff" in a for a in ps)


def test_an_owner_module_he_has_not_switched_on_is_off_and_docker_is_not_asked(conn, host, tmp_path):
    _install_linkedin(tmp_path)
    row = conn.state()["more"]["connectors"][-1]
    assert (row["id"], row["state"], row["on"]) == ("linkedin", "off", False)
    assert not [a for a in host.ran if a[:2] == ["docker", "ps"]]


def test_when_docker_cannot_be_asked_an_owner_module_is_unavailable(conn, host, tmp_path):
    _install_linkedin(tmp_path)
    host._settings["OWNER_MODULES"] = "linkedin"
    host.answers["label=suslik.owner-module"] = (1, "Cannot connect to the Docker daemon")
    row = conn.state()["more"]["connectors"][-1]
    assert (row["id"], row["state"], row["on"]) == ("linkedin", "unavailable", True)
