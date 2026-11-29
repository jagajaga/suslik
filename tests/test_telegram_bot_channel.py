# SPDX-License-Identifier: AGPL-3.0-only
"""Checks of generated Telegram bot settings. These tests don't run OpenClaw or check who can reach a bot."""
import importlib.util
import json
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))
spec = importlib.util.spec_from_file_location("render_openclaw_bot", os.path.join(ROOT, "scripts", "render-openclaw.py"))
oc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(oc)

OWNER = "100000045"
REGISTRIES = {
    "missing": None,
    "unreadable": "[1, 2",
    "v1": json.dumps({"v": 1, "connectors": []}),
    "no entries": json.dumps({"v": 2, "extensions": [], "connectors": []}),
    "older entries": json.dumps({"v": 2, "extensions": [{"id": "vault", "on": True}], "connectors": []}),
}


@pytest.fixture(params=list(REGISTRIES))
def registry(request, tmp_path, monkeypatch):
    path = tmp_path / "registry.json"
    if REGISTRIES[request.param] is not None:
        path.write_text(REGISTRIES[request.param], encoding="utf-8")
    monkeypatch.setenv("CONNECTORS_REGISTRY", str(path))


def accessors(**values):
    return (lambda k, d="": values.get(k, d)), (lambda k: [x for x in values.get(k, "").split(",") if x])


def test_generated_bot_settings_with_an_owner(registry):
    get, get_list = accessors(MODULES="suslik", TELEGRAM_OWNER_ID=OWNER)
    ext = oc.extension_fragment(get)                    # the checkout's descriptions and this registry.json
    cfg = oc.render(get, get_list, ext=ext)
    bot = cfg["channels"]["telegram"]
    assert bot["enabled"] is True
    assert bot["allowFrom"] == bot["groupAllowFrom"] == [OWNER]
    assert bot["dmPolicy"] == "allowlist" and bot["groupPolicy"] == "disabled"
    # updating generated settings changes no path under channels.telegram
    working = oc.render(get, get_list, ext={"channels": {}, "mcp": {}, "skills": {}})
    existing = json.loads(json.dumps(working))
    assert not any(p.startswith("channels.telegram") for p in oc.update(existing, cfg, get_list, ext=ext))
    assert existing["channels"]["telegram"] == working["channels"]["telegram"]


def test_generated_settings_without_an_owner_disable_the_channel_and_leave_both_allow_lists_empty(registry):
    get, get_list = accessors(MODULES="suslik")
    bot = oc.render(get, get_list, ext=oc.extension_fragment(get))["channels"]["telegram"]
    assert bot["enabled"] is False
    assert bot["allowFrom"] == bot["groupAllowFrom"] == []


def test_the_rendered_channel_shows_a_switch_off():
    """The checks above look where a description's switch lands."""
    get, get_list = accessors(MODULES="suslik", TELEGRAM_OWNER_ID=OWNER)
    ext = {"channels": {"telegram": {"enabled": False}}, "mcp": {}, "skills": {}}
    assert oc.render(get, get_list, ext=ext)["channels"]["telegram"]["enabled"] is False
