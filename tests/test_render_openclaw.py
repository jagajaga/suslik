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
