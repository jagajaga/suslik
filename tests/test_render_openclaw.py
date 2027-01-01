# SPDX-License-Identifier: AGPL-3.0-only
"""The assistant's services come from descriptions (docs: the one extension standard, §4.8, §5): extension_gen.openclaw
renders channels (`channel`), MCP servers (`tools`, through the routes its sign-ins give) and skill switches (`skill`)
of the extensions that are on, and render-openclaw.py merges them. For today's catalogue the fragment is empty and the
rendered config, and what --update changes, is what it was (the golden, captured from that code for three invented
installations). channels.telegram still comes from the settings (the Telegram migration moves it)."""
import importlib.util
import json
import os
import pathlib
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import connectors_registry as r  # noqa: E402
import extension_gen as g  # noqa: E402

GOLD = pathlib.Path(__file__).parent / "fixtures/extensions/golden/openclaw"
OWNER = pathlib.Path(__file__).parent / "fixtures/owner-shape"
spec = importlib.util.spec_from_file_location("render_openclaw_ext", os.path.join(ROOT, "scripts/render-openclaw.py"))
oc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(oc)
EMPTY = {"channels": {}, "mcp": {}, "skills": {}}


def _settings(kw):
    return (lambda k, d="": kw.get(k, d)), (lambda k: [x.strip() for x in kw.get(k, "").split(",") if x.strip()])


def _template():
    with open(oc.TEMPLATE, encoding="utf-8") as f:
        return json.load(f)


@pytest.fixture
def today():
    return r.catalogue(r.Roots())


def _owner_on(today) -> set[str]:
    """What is on at the invented long-running installation, as its registry reads it (without seeding)."""
    reg = r.Registry(str(OWNER / "state" / "connectors"), r.CATALOG_DIR, modules=None, switch=None)
    return {d["id"] for d in today.extensions if reg.ext_on(d["id"], today, seed=False)}


def test_todays_catalogue_gives_an_empty_fragment(today):
    assert g.openclaw(today, set()) == EMPTY
    assert g.openclaw(today, _owner_on(today)) == EMPTY


@pytest.mark.parametrize("case", json.loads((GOLD / "cases.json").read_text()))
def test_the_rendered_config_is_todays(case, today):
    golden = json.loads((GOLD / "rendered.json").read_text())[case]
    get, get_list = _settings(json.loads((GOLD / "cases.json").read_text())[case])
    cfg = oc.render(get, get_list, ext=g.openclaw(today, _owner_on(today)))
    assert cfg == golden["config"]
    existing = _template()
    assert oc.update(existing, cfg, get_list, ext=g.openclaw(today, _owner_on(today))) == golden["update"]


def test_render_reads_what_is_on_from_the_registry(tmp_path, monkeypatch, today):
    """Without a fragment given, render takes the checkout's descriptions and the on-states registry.json lists."""
    doc = {"v": 2, "extensions": [{"id": d["id"], "on": True} for d in today.extensions], "connectors": []}
    (tmp_path / "registry.json").write_text(json.dumps(doc))
    monkeypatch.setenv("CONNECTORS_REGISTRY", str(tmp_path / "registry.json"))
    on = oc.registry_on(lambda k, d="": d)
    assert on == {d["id"] for d in today.extensions}
    assert oc.extension_fragment(lambda k, d="": d) == g.openclaw(today, on)
    monkeypatch.setenv("CONNECTORS_REGISTRY", str(tmp_path / "missing.json"))
    assert oc.registry_on(lambda k, d="": d) == set()
    (tmp_path / "bad.json").write_text("[1, 2")
    monkeypatch.setenv("CONNECTORS_REGISTRY", str(tmp_path / "bad.json"))
    assert oc.registry_on(lambda k, d="": d) == set()


# ── the generator, on invented descriptions ─────────────────────────────────────────────────────
CAT = r.Catalogue(extensions=[
    {"id": "chat", "place": "catalog", "channel": {"openclaw": "chatline", "keys": ["CHAT_TOKEN"]}},
    {"id": "trips", "place": "catalog", "keys": ["TRIP_KEY"], "skill": {"name": "trip-search", "keys": ["TRIP_KEY"]}},
    {"id": "fees", "place": "catalog", "keys": ["FEE_KEY"], "skill": {"keys": ["FEE_KEY"], "scope": "meetings"}},
    {"id": "team", "place": "catalog", "tools": {"service": "connectors-proxy", "kind": "mcp"}},
], destinations=[])
ROUTE = {"url": "http://connectors-proxy:8000/example/mcp", "transport": "streamable-http", "enabled": True}


def test_the_fragment_of_extensions_that_are_on():
    got = g.openclaw(CAT, {"chat", "trips", "fees", "team"}, routes={"team": {"team-example": ROUTE}})
    assert got == {"channels": {"chatline": {"enabled": True}}, "mcp": {"team-example": ROUTE},
                   "skills": {"trip-search": {"enabled": True}}}


def test_an_extension_that_is_off_switches_its_channel_off_and_adds_nothing_else():
    got = g.openclaw(CAT, set(), routes={"team": {"team-example": ROUTE}})
    assert got == {"channels": {"chatline": {"enabled": False}}, "mcp": {}, "skills": {}}


def test_routes_of_an_extension_without_tools_are_not_taken():
    assert g.openclaw(CAT, {"trips"}, routes={"trips": {"x": ROUTE}})["mcp"] == {}


def test_render_merges_the_fragment_and_the_settings_still_win():
    get, get_list = _settings({"TELEGRAM_OWNER_ID": "100000044", "BOT_SKILLS_OFF": "trip-search"})
    tpl = _template()
    tpl["channels"]["chatline"] = {"enabled": True, "mode": "example"}
    frag = g.openclaw(CAT, {"trips", "team"}, routes={"team": {"team-example": ROUTE}})
    cfg = oc.render(get, get_list, template=tpl, ext=frag)
    assert cfg["channels"]["chatline"] == {"enabled": False, "mode": "example"}     # its extension is off
    assert cfg["channels"]["telegram"]["enabled"] is True                         # still from the settings
    assert cfg["mcp"]["servers"]["team-example"] == ROUTE
    assert set(_template()["mcp"]["servers"]) < set(cfg["mcp"]["servers"])
    assert cfg["skills"]["entries"]["trip-search"] == {"enabled": False}          # BOT_SKILLS_OFF wins
    on = oc.render(get, get_list, template=tpl, ext=g.openclaw(CAT, {"chat"}))
    assert on["channels"]["chatline"]["enabled"] is True


def test_update_sets_the_fragments_paths():
    get, get_list = _settings({})
    frag = g.openclaw(CAT, {"chat", "trips", "team"}, routes={"team": {"team-example": ROUTE}})
    tpl = _template()
    tpl["channels"]["chatline"] = {"enabled": False}
    cfg = oc.render(get, get_list, template=tpl, ext=frag)
    existing = _template()
    changed = oc.update(existing, cfg, get_list, ext=frag)
    assert {"channels.chatline.enabled", "mcp.servers.team-example", "skills.entries.trip-search"} <= set(changed)
    assert existing["mcp"]["servers"]["team-example"] == ROUTE
    assert oc.update(existing, cfg, get_list, ext=frag) == []


# ── what --update must keep: installed plugins, the global tool deny list, an MCP server's own keys ─────
HIDDEN = ["post_update", "delete_*"]
BOARD = {"url": "http://connectors-proxy:8000/m/jobs-board/mcp", "transport": "streamable-http", "enabled": True,
         "requestTimeoutMs": 60000, "toolFilter": {"exclude": HIDDEN}}


def _invented_home(tmp_path):
    """An invented gateway home as a live one looks after a day of hand edits: a plugin installed in extensions/ and
    allowed by hand, a global tools.deny, an owner module's MCP server with its hidden tools and a timeout of the
    owner's own."""
    home = tmp_path / "gw-home"
    plugin = home / "extensions" / "example-cards"
    plugin.mkdir(parents=True)
    (plugin / "openclaw.plugin.json").write_text(json.dumps({"id": "example-cards", "configSchema": {}}))
    (home / "extensions" / "no-manifest").mkdir()
    get, get_list = _settings({"TELEGRAM_OWNER_ID": "100000044"})
    cfg = oc.render(get, get_list, ext=EMPTY)
    cfg["plugins"]["allow"].append("example-cards")
    cfg["plugins"]["entries"]["example-cards"] = {"enabled": True}
    cfg["tools"]["deny"] = ["jobs-board__post_update", "jobs-board__delete_*"]
    cfg["mcp"]["servers"]["jobs-board"] = dict(BOARD, connectionTimeoutMs=10000)
    cfg["meta"] = {"lastTouchedVersion": "example"}
    (home / "openclaw.json").write_text(json.dumps(cfg))
    return home, cfg


def test_installed_plugins_are_read_from_the_extensions_directory(tmp_path):
    home, _ = _invented_home(tmp_path)
    (home / "extensions" / "broken").mkdir()
    (home / "extensions" / "broken" / "openclaw.plugin.json").write_text("{not json")
    assert oc.installed_plugins(str(home)) == ["example-cards"]
    assert oc.installed_plugins(str(tmp_path / "nowhere")) == []


def test_an_installed_plugin_is_allowed_and_enabled_by_a_render():
    get, get_list = _settings({})
    cfg = oc.render(get, get_list, ext=EMPTY, plugins=["example-cards"])
    assert cfg["plugins"]["allow"].count("example-cards") == 1
    assert cfg["plugins"]["entries"]["example-cards"] == {"enabled": True}
    existing = oc.render(get, get_list, ext=EMPTY)                          # rendered before it was installed
    changed = oc.update(existing, cfg, get_list, ext=EMPTY)
    assert set(changed) == {"plugins.allow", "plugins.entries.example-cards"}
    assert "example-cards" in existing["plugins"]["allow"]


def test_update_never_drops_an_allowed_plugin_the_render_does_not_know():
    get, get_list = _settings({})
    existing = oc.render(get, get_list, ext=EMPTY)
    existing["plugins"]["allow"].append("hand-added")
    existing["plugins"]["entries"]["hand-added"] = {"enabled": True, "config": {"mode": "example"}}
    oc.update(existing, oc.render(get, get_list, ext=EMPTY), get_list, ext=EMPTY)
    assert "hand-added" in existing["plugins"]["allow"]
    assert existing["plugins"]["entries"]["hand-added"] == {"enabled": True, "config": {"mode": "example"}}


def test_update_keeps_an_mcp_servers_own_keys_and_its_hidden_tools():
    get, get_list = _settings({})
    ext = dict(EMPTY, mcp={"jobs-board": dict(BOARD, requestTimeoutMs=200000)})
    existing = oc.render(get, get_list, ext=EMPTY)
    existing["mcp"]["servers"]["jobs-board"] = dict(BOARD, connectionTimeoutMs=10000)
    assert oc.update(existing, oc.render(get, get_list, ext=ext), get_list, ext=ext) == ["mcp.servers.jobs-board"]
    assert existing["mcp"]["servers"]["jobs-board"] == dict(BOARD, connectionTimeoutMs=10000, requestTimeoutMs=200000)


def test_update_switches_suslik_s_own_hook_on_once_and_leaves_his_choice():
    get, get_list = _settings({})
    cfg = oc.render(get, get_list, ext=EMPTY)
    old = _template()
    old["hooks"] = {"internal": {"entries": {"meeting-discuss-context": {"enabled": True}}}}
    assert "hooks.internal.entries.addon-notes" in oc.update(old, cfg, get_list, ext=EMPTY)
    assert old["hooks"]["internal"]["entries"] == {"meeting-discuss-context": {"enabled": True}, "addon-notes": {"enabled": True}}
    old["hooks"]["internal"]["entries"]["addon-notes"]["enabled"] = False
    assert oc.update(old, cfg, get_list, ext=EMPTY) == []


def test_update_of_a_hand_edited_file_changes_nothing(tmp_path, monkeypatch):
    """The whole --update, as the server runs it, on the invented home: what was added by hand survives and the file
    is not even rewritten."""
    home, before = _invented_home(tmp_path)
    monkeypatch.setattr(oc, "extension_fragment", lambda *a: dict(EMPTY, mcp={"jobs-board": dict(BOARD)}))
    get, get_list = _settings({"TELEGRAM_OWNER_ID": "100000044"})
    real_render = oc.render
    monkeypatch.setattr(oc, "render", lambda **kw: real_render(get, get_list, **kw))
    path = home / "openclaw.json"
    text = path.read_text()
    assert oc.main(["--update", str(path)]) == 0
    assert path.read_text() == text
    after = json.loads(text)
    assert "example-cards" in after["plugins"]["allow"]
    assert after["tools"]["deny"] == before["tools"]["deny"]
    assert after["mcp"]["servers"]["jobs-board"]["toolFilter"] == {"exclude": HIDDEN}
    assert after["mcp"]["servers"]["jobs-board"]["connectionTimeoutMs"] == 10000


def test_update_allows_a_plugin_just_installed(tmp_path, monkeypatch):
    """install-openclaw-plugin.sh copies a plugin into extensions/; the next --update allows and enables it."""
    home, before = _invented_home(tmp_path)
    before["plugins"]["allow"].remove("example-cards")
    del before["plugins"]["entries"]["example-cards"]
    path = home / "openclaw.json"
    path.write_text(json.dumps(before))
    monkeypatch.setattr(oc, "extension_fragment", lambda *a: dict(EMPTY, mcp={"jobs-board": dict(BOARD)}))
    get, get_list = _settings({"TELEGRAM_OWNER_ID": "100000044"})
    real_render = oc.render
    monkeypatch.setattr(oc, "render", lambda **kw: real_render(get, get_list, **kw))
    assert oc.main(["--update", str(path)]) == 0
    after = json.loads(path.read_text())
    assert after["plugins"]["allow"].count("example-cards") == 1
    assert after["plugins"]["entries"]["example-cards"] == {"enabled": True}
    assert after["tools"]["deny"] == before["tools"]["deny"]


def test_only_suslik_s_own_plugin_may_read_his_message():
    get, get_list = _settings({})
    cfg = oc.render(get, get_list, ext=EMPTY, plugins=["example-cards", "suslik-cards"])
    entries = cfg["plugins"]["entries"]
    assert entries["suslik-cards"] == {"enabled": True, "hooks": {"allowConversationAccess": True}}
    assert entries["example-cards"] == {"enabled": True}
    path = "plugins.entries.suslik-cards.hooks.allowConversationAccess"
    for had, changed in (({"enabled": True}, [path]), ({"enabled": True, "hooks": {"allowConversationAccess": False}}, [])):
        old = oc.render(get, get_list, ext=EMPTY, plugins=["example-cards", "suslik-cards"])
        old["plugins"]["entries"]["suslik-cards"] = had
        assert oc.update(old, cfg, get_list, ext=EMPTY) == changed
        assert old["plugins"]["entries"]["suslik-cards"]["hooks"]["allowConversationAccess"] is bool(changed)


def test_pdf_extractor_is_available_on_new_and_upgraded_installs():
    get, get_list = _settings({})
    cfg = oc.render(get, get_list, ext=EMPTY)
    assert "document-extract" in cfg["plugins"]["allow"]
    assert cfg["plugins"]["entries"]["document-extract"]["enabled"]
    old = _template()
    old["plugins"]["allow"].remove("document-extract")
    del old["plugins"]["entries"]["document-extract"]
    oc.update(old, cfg, get_list, ext=EMPTY)
    assert "document-extract" in old["plugins"]["allow"]
    assert old["plugins"]["entries"]["document-extract"]["enabled"]
