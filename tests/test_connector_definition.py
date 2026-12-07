# SPDX-License-Identifier: AGPL-3.0-only
"""connectors/engine/definition.py and template.py: what a connector definition may say.

Every fixture under tests/fixtures/connectors is run through the loader here and through the
gateway's twin (suslik/test/connector-def.test.js), so the two validators cannot drift."""
import copy
import json
import pathlib

import pytest

from connectors.engine import definition, template

ROOT = pathlib.Path(__file__).resolve().parent.parent
FIX = pathlib.Path(__file__).parent / "fixtures" / "connectors"


def weather() -> dict:
    return json.loads((FIX / "valid" / "my-weather.json").read_text())


def oura() -> dict:
    return json.loads((FIX / "valid" / "oura.json").read_text())


def reasons(d: dict, custom: bool = True) -> list[str]:
    with pytest.raises(definition.Invalid) as e:
        definition.load(json.dumps(d, ensure_ascii=False), custom=custom)
    return e.value.reasons


@pytest.mark.parametrize("p", sorted((FIX / "valid").glob("*.json")), ids=lambda p: p.name)
def test_valid_fixtures_load(p):
    definition.load(p.read_text(), custom=p.name.startswith("my-"))


@pytest.mark.parametrize("p", sorted((FIX / "invalid").glob("*.json")), ids=lambda p: p.name)
def test_invalid_fixtures_refused(p):
    with pytest.raises(definition.Invalid):
        definition.load(p.read_text(), custom=True)


def test_url_outside_domains_refused():
    d = weather()
    d["fetch"][0]["url"] = "https://evil.example.net/x"
    with pytest.raises(definition.Invalid) as e:
        definition.load(json.dumps(d), custom=True)
    assert any("evil.example.net" in r for r in e.value.reasons)


@pytest.mark.parametrize("host,ok", [("api.ouraring.com", True), ("x.api.ouraring.com", False),
                                     ("a.example.com", True), ("a.b.example.com", False), ("example.com", False),
                                     ("API.OURARING.COM", True)])
def test_host_allowed(host, ok):
    assert definition.host_allowed(host, ["api.ouraring.com", "*.example.com"]) is ok


def test_custom_ids_need_prefix():
    d = weather()
    d["id"] = "weather"
    with pytest.raises(definition.Invalid):
        definition.load(json.dumps(d), custom=True)


def test_catalog_ids_never_take_the_custom_prefix():
    assert any("my-" in r for r in reasons(weather(), custom=False))


def test_render_paths_and_filters():
    data = {"day": "2026-11-26", "score": 81.6, "d": {"total": 25920}}
    assert template.render("{day}: {score|round}, {d.total|minutes}, {nope}", data) == \
        "2026-11-26: 82, 7 h 12 min, unknown"


@pytest.mark.parametrize("tpl,data,out", [
    ("{x|round1}", {"x": 12.34}, "12.3"),
    ("{x|round1}", {"x": 0.05}, "0.1"),
    ("{x|round}", {"x": 2.5}, "3"),
    ("{x|minutes}", {"x": 600}, "10 min"),
    ("{x|percent}", {"x": 0.825}, "83%"),
    ("{x|date}", {"x": "2026-11-26T23:10:00+01:00"}, "2026-11-26"),
    ("{x|date}", {"x": 0}, "1970-01-01"),
    ("{x|round}", {"x": "soon"}, "unknown"),
    ("{a.0.b}", {"a": [{"b": "first"}]}, "first"),
    ("{x}", {"x": None}, "unknown"),
    ("{x}", {"x": 7.0}, "7"),
    ("{x|nosuch}", {"x": 1}, "unknown"),
    ("{x y}", {"x": 1}, "{x y}"),
])
def test_render_cases(tpl, data, out):
    assert template.render(tpl, data) == out


def test_unknown_filter_refused():
    d = weather()
    d["episodes"][0]["body"] = "High {temperature_2m_max|shout}."
    assert any("shout" in r for r in reasons(d))


def test_digest_changes_with_transform():
    t = (FIX / "valid" / "my-weather.json").read_text()
    assert definition.digest(t, None) != definition.digest(t, "def transform(f, c):\n  return []\n")


def test_digest_ignores_layout_and_key_order():
    d = weather()
    assert definition.digest(json.dumps(d, indent=4), None) == \
        definition.digest(json.dumps(d, sort_keys=True, separators=(",", ":")), None)


def test_committed_digests_match():
    """The gateway's twin checks the same file, so Python and Node agree byte for byte."""
    want = json.loads((FIX / "digests.json").read_text())
    for name, cases in want.items():
        text = (FIX / "valid" / name).read_text()
        for case in cases:
            assert definition.digest(text, case["transform"], case.get("files")) == case["digest"], name


def test_word_list_reason_is_named():
    d = weather()
    d["query_note"] = None  # an unknown field too: the word list is still reported on its own
    d["episodes"][0]["tags"] = ["sunny", "cloudy", "rainy", "windy"]
    assert any("words" in r and "episodes[0].tags" in r for r in reasons(d))


def test_word_list_inside_a_template_refused():
    d = weather()
    d["episodes"][0]["body"] = "Sky: sunny, cloudy, rainy, windy. High {temperature_2m_max}."
    assert any("episodes[0].body" in r for r in reasons(d))


def test_scopes_and_domains_are_not_word_lists():
    definition.load(json.dumps(oura()), custom=False)  # four scopes


def test_oauth_urls_must_be_inside_domains():
    d = oura()
    d["domains"] = ["api.ouraring.com"]
    assert any("auth[0].authorize" in r and "cloud.ouraring.com" in r for r in reasons(d, custom=False))


def test_userinfo_in_url_refused():
    d = weather()
    d["fetch"][0]["url"] = "https://user@api.open-meteo.com/v1/forecast"
    assert reasons(d)


@pytest.mark.parametrize("host", ["printer.local", "db.internal", "app.localhost"])
def test_private_names_refused(host):
    d = weather()
    d["domains"] = [host]
    d["fetch"][0]["url"] = f"https://{host}/x"
    assert reasons(d)


@pytest.mark.parametrize("every,ok", [("30m", True), ("29m", False), ("7d", True), ("8d", False),
                                      ("168h", True), ("169h", False), ("6x", False)])
def test_every_bounds(every, ok):
    d = weather()
    d["fetch"][0]["every"] = every
    if ok:
        definition.load(json.dumps(d), custom=True)
    else:
        assert any("fetch[0].every" in r for r in reasons(d))


def test_wildcard_needs_a_real_domain_under_it():
    d = weather()
    d["domains"] = ["*.com"]
    assert reasons(d)


def test_from_must_name_a_fetch():
    d = weather()
    d["episodes"][0]["from"] = "hourly"
    assert any("episodes[0].from" in r and "hourly" in r for r in reasons(d))


def test_fetch_ids_unique():
    d = weather()
    d["fetch"].append(copy.deepcopy(d["fetch"][0]))
    assert any("fetch[1].id" in r for r in reasons(d))


def test_items_and_zip_exclusive():
    d = weather()
    d["fetch"][0]["items"] = "data"
    assert any("fetch[0]" in r for r in reasons(d))


@pytest.mark.parametrize("change", [
    {"kind": "mcp"}, {"kind": "keys", "keys": ["SOME_API_KEY"]}, {"adapter": "adapter"},
    {"keys": ["SOME_API_KEY"]}, {"brief": {"from": ["daily"], "line": "{daily.time}"}},
])
def test_catalog_only_fields_refused_for_custom(change):
    d = weather()
    d.update(change)
    assert reasons(d)


def test_transform_is_custom_only():
    d = oura()
    d["transform"] = True
    assert any("transform" in r for r in reasons(d, custom=False))
    w = weather()
    w["transform"] = True
    definition.load(json.dumps(w), custom=True)


def test_catalog_metadata_kinds_load():
    mcp = {"id": "slack", "version": 1, "title": "Slack", "kind": "mcp", "multiple": True,
           "blurb": "Your Slack workspaces, for the assistant to read and search.",
           "reads": "Reads the channels and messages your Slack account can see.",
           "steps": ["Open the link: Slack makes a small app for your workspace."],
           "link": {"title": "Create the Slack app", "url": "https://api.slack.com/apps"}}
    definition.load(json.dumps(mcp), custom=False)
    keys = {"id": "flights", "version": 1, "title": "Flight prices", "kind": "keys",
            "blurb": "Flight prices for the trips you ask about.", "keys": ["SERPAPI_KEY", "TRAVELPAYOUTS_TOKEN"]}
    definition.load(json.dumps(keys), custom=False)
    keys.pop("keys")
    assert any("keys" in r for r in reasons(keys, custom=False))
    mcp["fetch"] = weather()["fetch"]
    assert any("fetch" in r for r in reasons(mcp, custom=False))


def test_adapter_definition_needs_no_fetch():
    d = oura()
    for k in ("fetch", "episodes", "facts", "brief"):
        d.pop(k)
    d["adapter"] = "adapter"
    definition.load(json.dumps(d), custom=False)
    d.pop("adapter")
    assert any("fetch" in r for r in reasons(d, custom=False))


def test_numbers_are_whole():
    d = weather()
    d["fetch"][0]["backfillDays"] = 7.5
    assert any("fetch[0].backfillDays" in r for r in reasons(d))


def test_token_format_needs_the_token():
    d = oura()
    d["auth"][1]["format"] = "Bearer"
    assert any("auth[1].format" in r for r in reasons(d, custom=False))


def test_auth_shape_follows_its_kind():
    d = oura()
    d["auth"][1].pop("header")
    assert any("auth[1].header" in r for r in reasons(d, custom=False))
    d = oura()
    d["auth"][0]["kind"] = "carrier-pigeon"
    assert any("auth[0]" in r for r in reasons(d, custom=False))


def test_invalid_json_is_a_reason():
    with pytest.raises(definition.Invalid) as e:
        definition.load("{", custom=True)
    assert e.value.reasons


def test_example_loads():
    definition.load((ROOT / "connectors" / "examples" / "open-meteo" / "connector.json").read_text(), custom=True)


def test_schema_closes_every_object():
    """additionalProperties:false everywhere, except the free-form query map (whose values it types)."""
    schema = json.loads((ROOT / "connectors" / "schema.json").read_text())

    def walk(node, where):
        if isinstance(node, dict):
            if node.get("type") == "object":
                assert "additionalProperties" in node, where
                assert node["additionalProperties"] is False or isinstance(node["additionalProperties"], dict), where
            for k, v in node.items():
                walk(v, f"{where}.{k}")
        elif isinstance(node, list):
            for i, v in enumerate(node):
                walk(v, f"{where}[{i}]")
    walk(schema, "schema")
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"


@pytest.mark.parametrize("url,says", [("https://1.2.3.4/x", "IP address"), ("https://0x7f.1/x", "IP address"),
                                      ("https://[::1]/x", "IP address"), ("https://localhost/x", "host name"),
                                      ("https://{region}.api.open-meteo.com/x", "host name")])
def test_url_hosts_are_written_out_names(url, says):
    d = weather()
    d["fetch"][0]["url"] = url
    assert any(says in r for r in reasons(d))


def test_pattern_reasons_say_the_form():
    d = weather()
    d["fetch"][0]["url"] = "http://api.open-meteo.com/v1/forecast"
    assert any("fetch[0].url must be an https:// address" in r for r in reasons(d))


def test_committed_reasons_match():
    """The gateway's twin gives the same reasons for the invalid fixtures (reasons.json)."""
    want = json.loads((FIX / "reasons.json").read_text())
    assert sorted(want) == sorted(p.name for p in (FIX / "invalid").glob("*.json"))
    for name, expected in want.items():
        with pytest.raises(definition.Invalid) as e:
            definition.load((FIX / "invalid" / name).read_text(), custom=True)
        assert e.value.reasons == expected, name


def test_gateway_schema_copy_is_identical():
    """The gateway image is built from suslik/ alone, so it carries a copy of the schema."""
    assert (ROOT / "suslik" / "connectors" / "schema.json").read_bytes() == (ROOT / "connectors" / "schema.json").read_bytes()


def test_memory_group_is_the_connectors_own_namespace():
    d = weather()
    assert definition.namespace_for(d["id"]) == d["memory"]["group"] == "cx_my_weather"
    d["memory"]["group"] = "cx_oura"
    assert reasons(d) == [definition.group_reason("my-weather")]


def test_catalog_groups_are_their_own_namespace():
    for p in sorted((ROOT / "connectors" / "catalog").glob("*/connector.json")):
        d = definition.load(p.read_text(), custom=False)
        group = (d.get("memory") or {}).get("group")
        assert group in (None, definition.namespace_for(d["id"])), p
    d = oura()
    d["memory"]["group"] = "cx_my_weather"
    assert reasons(d, custom=False) == [definition.group_reason("oura")]
