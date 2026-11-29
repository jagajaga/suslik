# SPDX-License-Identifier: AGPL-3.0-only
"""What people with linked Slack workspaces or their own MCP servers have today: a settings update keeps the
assistant's entries for them, showing them changes none of their files, and the two stay separate, whatever their
names. Temporary folders and invented values only: no Docker, network, Slack or real server."""
import copy
import importlib.util
import json
import os
import stat

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


C = load("connector_for_tool_servers", "scripts/connector.py")
oc = load("render_openclaw_for_tool_servers", "scripts/render-openclaw.py")
TOKEN = "xoxp-" + "1" * 30
KEY = "invented-key-value"


class Host(C.Host):
    """No command is run: each is noted. The assistant's check finds one tool."""

    def __init__(self, tmp):
        super().__init__("/srv/suslik")
        self.tmp = tmp
        self.ran = []

    def now(self):
        return 1_800_000_000.0

    def run(self, argv, input=None, timeout=1800):
        self.ran.append(list(argv))
        return 0, json.dumps(["search"]) if "python3" in argv else ""

    def spawn(self, argv, use_pty=False):
        pytest.fail("nothing here starts a process")

    def secrets(self):
        return {}

    def settings(self):
        return {"MODULES": "suslik", "COMPOSE_PROJECT_NAME": "bot", "DATA_DIR": str(self.tmp / "data"),
                "OPENCLAW_CONFIG_DIR": str(self.tmp / "openclaw"), "SUSLIK_SOURCES_DIR": str(self.tmp / "sources")}

    def set_settings(self, values):
        pytest.fail("nothing here changes a setting")

    def resolve(self, host):
        return ["93.184.215.14"]

    def probe_mcp(self, url, headers):
        return ["search"]


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv("CX_VAULT_KEY", str(tmp_path / "no-vault.key"))
    c = C.Connector(Host(tmp_path), state_dir=str(tmp_path / "connect"), log=lambda text: None,
                    more_dir=str(tmp_path / "state"))
    c.settle_s = 0
    c.more.registry.fragments_file = None           # never the checkout's own list
    slack = c.more.slack()
    monkeypatch.setattr(slack, "auth_test", lambda token: ({"ok": True, "team_id": "T1", "team": "Acme", "user_id": "U1",
                                                            "user": "ann"}, ["search:read.public"]))
    monkeypatch.setattr(slack, "_post", lambda *a, **k: {"ok": True})
    return c


def files(folder):
    """{name: (bytes, mode, change time)} of a folder's files."""
    return {p.name: (p.read_bytes(), stat.S_IMODE(p.stat().st_mode), p.stat().st_mtime_ns) for p in folder.iterdir()}


def entries_set(conn):
    """The assistant's entries that were set, in order."""
    return [a[6] for a in conn.host.ran if a[3:6] == ["openclaw", "config", "set"]]


def add(conn, name, url="https://mcp.example.com/mcp"):
    return conn.more.add_custom({"name": name, "url": url, "header": "X-Api-Key", "value": KEY})


# -- the assistant's entries ------------------------------------------------------------------------------------------

@pytest.mark.parametrize("registry, on", [
    (None, set()),
    ([{"id": "oura", "on": True}], set()),
    ({"v": 2, "extensions": [{"id": "slack", "on": False}], "connectors": []}, set()),
    ({"v": 2, "extensions": [{"id": "slack", "on": True}], "connectors": []}, {"slack"}),
])
def test_a_settings_update_keeps_the_entries_as_they_are(tmp_path, monkeypatch, registry, on):
    path = tmp_path / "registry.json"
    if registry is not None:
        path.write_text(json.dumps(registry))
    monkeypatch.setenv("CONNECTORS_REGISTRY", str(path))
    settings = {"TELEGRAM_OWNER_ID": "100000044"}

    def get(key, default=""):
        return settings.get(key, default)

    def get_list(key):
        return []

    with open(oc.TEMPLATE, encoding="utf-8") as f:
        existing = json.load(f)
    existing["mcp"]["servers"].update({
        "slack-work": {"url": "http://slack-mcp-proxy:8000/work/mcp", "enabled": True,
                       "toolFilter": {"include": ["slack_*"]}},
        "slack-old": {"url": "http://slack-mcp-proxy:8000/old/mcp", "enabled": False},
        "custom-linear": {"url": "http://connectors-proxy:8000/x/linear/mcp", "enabled": True, "note": "mine"}})
    before = copy.deepcopy(existing["mcp"])
    assert oc.registry_on(get) == on
    ext = oc.extension_fragment(get)
    changed = oc.update(existing, oc.render(get, get_list, ext=ext), get_list, ext=ext)
    assert "channels.telegram.allowFrom" in changed             # the update did change settings
    assert existing["mcp"] == before


# -- reading ----------------------------------------------------------------------------------------------------------

def test_showing_them_changes_no_file_and_runs_nothing(conn, tmp_path):
    conn.more.connect("slack", {"label": "work", "token": TOKEN})
    add(conn, "Linear")
    folders = [tmp_path / "state" / "slack", tmp_path / "state" / "mcp-custom"]
    before = [files(d) for d in folders]
    assert all(before)
    conn.host.ran.clear()
    rows = conn.more.state()["connectors"]
    shown = {e["id"]: e for e in conn.ext.overview(rows)["extensions"]}
    assert [a["label"] for a in shown["slack"]["accounts"]] == ["work"]
    conn.more.registry.write_registry_json()
    assert [files(d) for d in folders] == before
    assert conn.host.ran == []


# -- separate things --------------------------------------------------------------------------------------------------

def test_a_custom_server_is_listed_once_and_is_not_a_connector(conn, tmp_path):
    """Its id may look like one of the owner's own connectors' (my-scale): it still makes nothing of theirs."""
    assert add(conn, "My scale")["id"] == "my-scale"
    more = conn.more.state()
    assert [c["id"] for c in more["custom"]] == ["my-scale"]
    assert "my-scale" not in [c["id"] for c in more["connectors"]]
    assert "my-scale" not in [e["id"] for e in conn.ext.overview(more["connectors"])["extensions"]]
    conn.more.registry.write_registry_json()
    root = tmp_path / "state" / "connectors"
    doc = json.loads((root / "registry.json").read_text())
    assert doc["extensions"]                                    # the descriptions were read
    assert "my-scale" not in [e["id"] for part in ("extensions", "connectors") for e in doc[part]]
    assert not (root / "my-scale").exists()


def test_a_workspace_and_a_server_with_the_same_name_stay_separate(conn, tmp_path):
    slack, custom = tmp_path / "state" / "slack", tmp_path / "state" / "mcp-custom"
    for label in ("x", "slack"):
        conn.more.connect("slack", {"label": label, "token": TOKEN})
    assert add(conn, "Slack")["id"] == "slack"
    assert entries_set(conn) == ["mcp.servers.slack-x", "mcp.servers.slack-slack", "mcp.servers.custom-slack"]
    assert (slack / "x.caddy").read_text() == "import slack_workspace x\n"
    assert (slack / "slack.caddy").read_text() == "import slack_workspace slack\n"
    assert (custom / "slack.caddy").read_text() == \
        "import custom_server slack https://mcp.example.com:443 /mcp mcp.example.com X-Api-Key\n"
    workspaces = files(slack)
    conn.more.remove_custom("slack")
    assert files(slack) == workspaces and list(custom.iterdir()) == []
    add(conn, "Slack")
    server = files(custom)
    conn.more.disconnect("slack", "slack")
    assert files(custom) == server
    assert sorted(p.name for p in slack.iterdir()) == ["x.caddy", "x.json", "x.token"]


def test_a_server_on_another_port_keeps_its_port_in_its_route(conn, tmp_path):
    add(conn, "Linear", "https://mcp.example.com:8443/tools/mcp")
    assert (tmp_path / "state" / "mcp-custom" / "linear.caddy").read_text() == \
        "import custom_server linear https://mcp.example.com:8443 /tools/mcp mcp.example.com X-Api-Key\n"
