# SPDX-License-Identifier: AGPL-3.0-only
"""The one extension standard's schema (facets, kinds, places) and the rules next to it.

Every fixture under tests/fixtures/extensions runs through the engine's loader here and through the
gateway's twin (suslik/test/extension-def.test.js), with the same reasons (reasons.json). A fixture's
file name says where it is read: <place>--<case>.json. Range sets an egress tcp grant names sit in
ranges/, the directory the loader is told the descriptions are in."""
import json
import pathlib

import pytest

from connectors.engine import definition

ROOT = pathlib.Path(__file__).resolve().parent.parent
FIX = pathlib.Path(__file__).parent / "fixtures" / "extensions"
RANGES = FIX / "ranges"
REASONS = json.loads((FIX / "reasons.json").read_text())


def _place(name):
    return name.split("--", 1)[0]          # file names: <place>--<case>.json


def _load(p, **kw):
    place = _place(p.stem)
    return definition.load(p.read_text(), custom=place == "custom", place=place, base_dir=RANGES, **kw)


@pytest.mark.parametrize("p", sorted((FIX / "valid").glob("*.json")), ids=lambda p: p.name)
def test_valid_descriptions_load(p):
    _load(p)


@pytest.mark.parametrize("p", sorted((FIX / "invalid").glob("*.json")), ids=lambda p: p.name)
def test_invalid_descriptions_refused_with_reasons(p):
    with pytest.raises(definition.Invalid) as e:
        _load(p)
    assert e.value.reasons == REASONS[p.name]


def test_every_invalid_fixture_has_its_reasons():
    assert sorted(REASONS) == sorted(p.name for p in (FIX / "invalid").glob("*.json"))


def test_facets_follow_schema_order():
    d = json.loads((FIX / "valid" / "catalog--telegram-shaped.json").read_text())
    assert definition.facets(d) == ["runs", "memory", "backup"]


def test_facets_come_from_the_schema():
    schema = json.loads(definition.SCHEMA_PATH.read_text())
    assert list(definition.FACETS) == schema["$defs"]["facet"]["enum"]


def test_older_kinds_stand_for_their_facets():
    catalog = ROOT / "connectors" / "catalog"
    assert definition.facets(json.loads((catalog / "slack" / "connector.json").read_text())) == ["tools"]
    assert definition.facets(json.loads((catalog / "flights" / "connector.json").read_text())) == ["skill"]
    assert definition.facets(json.loads((catalog / "oura" / "connector.json").read_text())) == ["fetch", "memory"]
    assert definition.facets(json.loads((catalog / "garmin" / "connector.json").read_text())) == ["adapter", "memory"]
    disk = json.loads((FIX / "valid" / "destination--disk.json").read_text())
    assert definition.facets(disk) == ["destination"]


def test_facets_name_only_facets():
    d = json.loads((FIX / "valid" / "catalog--product.json").read_text())
    assert set(definition.facets(d)) <= set(definition.FACETS)
    assert "stores" not in definition.facets(d) and "settings" not in definition.facets(d)


def test_existing_catalog_still_loads():
    paths = sorted((ROOT / "connectors" / "catalog").glob("*/connector.json"))
    assert paths
    for p in paths:
        definition.load(p.read_text(), custom=False, place="catalog")
        definition.load(p.read_text(), custom=False)              # the old call: place catalog


def test_custom_means_place_custom():
    text = (FIX / "valid" / "custom--tools.json").read_text()
    definition.load(text, custom=True)
    definition.load(text, custom=False, place="custom")
    with pytest.raises(definition.Invalid):                       # my- ids are not the catalog's
        definition.load(text, custom=False)


def test_unknown_place_is_a_programming_error():
    with pytest.raises(ValueError):
        definition.load((FIX / "valid" / "custom--tools.json").read_text(), custom=False, place="elsewhere")


def test_places_come_from_the_schema():
    schema = json.loads(definition.SCHEMA_PATH.read_text())
    assert list(definition.PLACES) == schema["$defs"]["place"]["enum"]


def test_range_set_is_checked_only_when_the_directory_is_known():
    text = (FIX / "invalid" / "catalog--range-missing.json").read_text()
    definition.load(text, custom=False, place="catalog")         # no base_dir: existence unchecked
    with pytest.raises(definition.Invalid):
        definition.load(text, custom=False, place="catalog", base_dir=RANGES)


def test_custom_schedule_bound_is_thirty_minutes():
    """runs is catalog-only, so the custom bound shows only beside that reason."""
    d = json.loads((FIX / "invalid" / "custom--runs.json").read_text())
    d["runs"][0]["schedule"] = {"every": "15m"}
    with pytest.raises(definition.Invalid) as e:
        definition.load(json.dumps(d), custom=True)
    assert "runs[0].schedule.every is 15m; it must be at least 30m." in e.value.reasons
    d["runs"][0]["schedule"] = {"every": "30m"}
    with pytest.raises(definition.Invalid) as e:
        definition.load(json.dumps(d), custom=True)
    assert e.value.reasons == ["runs is for the catalog's connectors only."]


def test_new_lists_of_names_are_not_word_lists():
    """provision, backup.stores and redirect hold names the schema defines: x-identifiers, so neither the
    loader nor scripts/check_vocabularies.py reads them as lists of words."""
    d = json.loads((FIX / "valid" / "catalog--telegram-shaped.json").read_text())
    d["stores"].append({"name": "media", "what": "Pictures", "at": "data:media"})
    d["backup"]["stores"].append("media")
    definition.load(json.dumps(d), custom=False, base_dir=RANGES)
    disk = json.loads((FIX / "valid" / "destination--disk.json").read_text())
    disk["provision"] = ["key", "bucket", "restricted-key", "repository", "first-backup", "test-restore"]
    definition.load(json.dumps(disk), custom=False, place="destination")


def test_schema_enums_other_steps_read():
    schema = json.loads(definition.SCHEMA_PATH.read_text())
    defs = schema["$defs"]
    assert defs["authKind"]["enum"] == ["none", "keys", "token", "form", "oauth2", "device-link", "embedded-web"]
    assert defs["state"]["enum"] == ["off", "needs_keys", "needs_signin", "connecting", "connected", "running",
                                     "late", "failed", "unavailable"]
    assert defs["role"]["enum"] == ["signin", "copy", "sync", "import", "memory", "check"]
    assert schema["properties"]["kind"]["enum"] == ["fetch", "mcp", "keys", "account", "platform", "destination"]
    # Every sign-in shape's kind is one of authKind, and every authKind has a shape.
    kinds = [defs[b["$ref"].rsplit("/", 1)[1]]["properties"]["kind"]["const"]
             for b in schema["properties"]["auth"]["items"]["oneOf"]]
    assert sorted(kinds) == sorted(defs["authKind"]["enum"])


def test_gateway_schema_copy_is_identical():
    assert (ROOT / "suslik" / "connectors" / "schema.json").read_bytes() == \
        (ROOT / "connectors" / "schema.json").read_bytes()


def _schema_nodes(node, where="schema"):
    if isinstance(node, dict):
        yield where, node
        for k, v in node.items():
            yield from _schema_nodes(v, f"{where}.{k}")
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from _schema_nodes(v, f"{where}[{i}]")


def unmarked_name_lists(schema: dict) -> list[str]:
    """Where `schema` has a list whose items are single strings (names, hosts, paths, ids, enum values) that
    is not x-identifiers; only prose (steps, whose items are $defs.text) may be read for words."""
    walker = definition._Walker(schema)
    prose = walker.resolve({"$ref": "#/$defs/text"})
    found = []
    for where, node in _schema_nodes(schema):
        if node.get("type") != "array" or "items" not in node:
            continue
        items = walker.resolve(node["items"])
        if (items.get("type") == "string" or "enum" in items) and not node.get("x-identifiers") and items != prose:
            found.append(where)
    return found


def facets_without_field(schema: dict) -> list[str]:
    """The facets in `schema` that neither a top-level field nor a kind's x-facets alias stands for."""
    aliases = set(schema["properties"]["kind"]["x-facets"].values())
    return [f for f in schema["$defs"]["facet"]["enum"] if f not in schema["properties"] and f not in aliases]


def _committed_schema() -> dict:
    return json.loads(definition.SCHEMA_PATH.read_text())


def test_every_list_of_names_is_marked_identifiers():
    """So the loader and scripts/check_vocabularies.py never read a list of names as a list of words."""
    assert unmarked_name_lists(_committed_schema()) == []


def test_an_unmarked_list_of_names_is_found():
    schema = _committed_schema()
    del schema["properties"]["provision"]["x-identifiers"]
    schema["$defs"]["run"]["properties"]["mounts"].pop("x-identifiers")
    assert unmarked_name_lists(schema) == ["schema.properties.provision", "schema.$defs.run.properties.mounts"]


def test_every_facet_is_a_field_or_a_kind():
    """A facet is present when its field is (facets()), or when a kind x-facets names stands for it."""
    assert facets_without_field(_committed_schema()) == []


def test_a_facet_without_a_field_is_found():
    schema = _committed_schema()
    schema["$defs"]["facet"]["enum"].append("telepathy")
    del schema["properties"]["kind"]["x-facets"]["destination"]
    assert facets_without_field(schema) == ["destination", "telepathy"]


def test_engine_connector_may_sign_in_with_keys():
    d = json.loads((ROOT / "tests" / "fixtures" / "connectors" / "valid" / "oura.json").read_text())
    d["auth"] = [{"kind": "keys"}]
    d["keys"] = ["SOME_API_KEY"]
    definition.load(json.dumps(d), custom=False)
