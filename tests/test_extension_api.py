# SPDX-License-Identifier: AGPL-3.0-only
"""scripts/extension_api.py and the connector's /v1/ext routes (docs: the one extension standard, §4.3, §4.7, §6,
§8.5): every extension answered in one shape (tests/fixtures/extensions/api/extension.schema.json, which the gateway's
tests and the apps read too), its on-state and state taken from where they really live (an engine connector's on
file, a Slack-style account's sign-ins, a keys extension's keys, the registry's switch), one sign-in handler per kind
(those not built yet answer 501), the unsigned changes of step 1 and nothing else, and no answer that holds a secret,
a key's value or a path. Every id in the fixtures is invented."""
import json
import os
import re
import shutil
import sys
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))
sys.path.insert(0, os.path.join(ROOT, "tests"))

import connectors_registry as r  # noqa: E402
import extension_api as api  # noqa: E402
import extension_gen  # noqa: E402
import jobs  # noqa: E402
from test_connectors_more import C, M, Host, Proc  # noqa: E402,F401  (the connector, loaded once, and its fakes)

TREE = os.path.join(ROOT, "tests", "fixtures", "extensions", "tree")
VALID = os.path.join(ROOT, "tests", "fixtures", "extensions", "valid")
RANGES = os.path.join(ROOT, "tests", "fixtures", "extensions", "ranges")
SHAPE_PATH = os.path.join(ROOT, "tests", "fixtures", "extensions", "api", "extension.schema.json")
SHAPE = json.load(open(SHAPE_PATH))
SCHEMA = json.load(open(os.path.join(ROOT, "connectors", "schema.json")))
LOGINS = json.load(open(os.path.join(ROOT, "tests", "fixtures", "extensions", "api", "logins.json")))

KEY_VALUE = "ffk-SECRETKEYVALUE-0042"           # a key's value: never in an answer
SLACK_TOKEN = "xoxp-" + "1234567890-" * 3 + "abcdef"
GARMIN_PASSWORD = "hunter2-SECRETPASSWORD"
OURA_SECRET = "oura-CLIENTSECRET-77"


# ── the JSON shape, checked by a small validator (the subset the shape fixture uses) ───────────
def problems(value, schema, root=SHAPE, where="$") -> list[str]:
    if "$ref" in schema:
        ref = schema["$ref"]
        target = root if ref == "#" else root["$defs"][ref.split("/")[-1]]
        return problems(value, target, root, where)
    if "anyOf" in schema:
        found = [problems(value, s, root, where) for s in schema["anyOf"]]
        return [] if any(not f for f in found) else min(found, key=len)
    out = []
    t = schema.get("type")
    ok = {"object": isinstance(value, dict), "array": isinstance(value, list), "string": isinstance(value, str),
          "boolean": isinstance(value, bool), "null": value is None,
          "integer": isinstance(value, int) and not isinstance(value, bool)}
    if t and not ok[t]:
        return [f"{where}: {value!r} is not {t}"]
    if "enum" in schema and value not in schema["enum"]:
        out.append(f"{where}: {value!r} is not one of {schema['enum']}")
    if "pattern" in schema and not re.search(schema["pattern"], value):
        out.append(f"{where}: {value!r} does not match {schema['pattern']}")
    if "minimum" in schema and value < schema["minimum"]:
        out.append(f"{where}: {value} < {schema['minimum']}")
    if t == "object":
        for k in schema.get("required", []):
            if k not in value:
                out.append(f"{where}: {k} is missing")
        for k, v in value.items():
            if k in schema.get("properties", {}):
                out += problems(v, schema["properties"][k], root, f"{where}.{k}")
            elif schema.get("additionalProperties") is False:
                out.append(f"{where}: {k} is not in the shape")
    if t == "array":
        for i, v in enumerate(value):
            out += problems(v, schema["items"], root, f"{where}[{i}]")
    return out


def assert_shape(value, schema=SHAPE):
    found = problems(value, schema)
    assert not found, "\n".join(found)


def test_the_shape_is_strict_and_its_enums_are_the_schemas():
    def objects(s):
        if isinstance(s, dict):
            if s.get("type") == "object":
                yield s
            for v in s.values():
                yield from objects(v)
        elif isinstance(s, list):
            for v in s:
                yield from objects(v)
    for o in objects(SHAPE):
        assert o.get("additionalProperties") is False and set(o["required"]) <= set(o["properties"])
    for name in ("facet", "authKind", "state", "role"):
        assert SHAPE["$defs"][name]["enum"] == SCHEMA["$defs"][name]["enum"]
    assert problems({"x": 1}, SHAPE)          # the validator itself fails on a wrong value


def test_the_handlers_are_keyed_by_the_schemas_sign_in_kinds():
    assert list(api.HANDLERS) == SCHEMA["$defs"]["authKind"]["enum"]
    assert all(issubclass(h, api.SignIn) for h in api.HANDLERS.values())


# ── a registry over the fixture tree ───────────────────────────────────────────────────────────
class FakeSources:
    def __init__(self):
        self.memory, self.set = {}, []

    def memory_on(self, source):
        return self.memory.get(source, False)

    def set_memory(self, source, on, by):
        self.memory[source] = on
        self.set.append((source, on, by))


class World:
    """What the api reads beside the registry, as a dict-backed fake: secrets.env, instance.env, the module switch
    in progress, the jobs started."""

    def __init__(self, tmp):
        self.secrets, self.settings = {}, {"OWNER_TZ": "UTC"}
        self.settings_set, self.ran, self.busy = [], [], set()
        self.job_runs = {}
        self.state_dir = str(tmp / "state")
        os.makedirs(self.state_dir, exist_ok=True)

    def context(self, more=None):
        return api.Context(secrets=lambda: dict(self.secrets), settings=lambda: dict(self.settings),
                           set_settings=lambda v: (self.settings_set.append(dict(v)), self.settings.update(v)),
                           more=more, switching=lambda module: module in self.busy, state_dir=self.state_dir,
                           run_job=self.ran.append, job_run=self.job_runs.get, key_labels={"CHAT_API_ID": "Chat app id"})


def tree_from(tmp, sources: list[str]):
    """A tree of descriptions: each source is a directory of the fixture tree or a file of valid/ (place--name.json)."""
    t = tmp / "tree"
    for place in ("catalog", "platform", "destinations", "custom"):
        (t / place).mkdir(parents=True, exist_ok=True)
    for src in sources:
        if os.path.isdir(src):
            shutil.copytree(src, t / os.path.relpath(src, TREE), dirs_exist_ok=True)
            continue
        place = os.path.basename(src).split("--")[0]
        d = json.load(open(src))
        folder = {"destination": "destinations"}.get(place, place)
        os.makedirs(t / folder / d["id"], exist_ok=True)
        name = "definition.json" if place == "custom" else "connector.json"
        shutil.copy(src, t / folder / d["id"] / name)
        for ranges in os.listdir(RANGES):                       # the range sets a tcp grant names, beside it
            shutil.copy(os.path.join(RANGES, ranges), t / folder / d["id"] / ranges)
        if place == "custom" and d.get("transform"):
            (t / folder / d["id"] / "transform.py").write_text("def transform(item):\n    return item\n")
    return r.Roots(catalog=str(t / "catalog"), platform=str(t / "platform"), destinations=str(t / "destinations"),
                   custom_root=str(t / "custom"))


@pytest.fixture
def roots(tmp_path):
    return tree_from(tmp_path, [os.path.join(TREE, p) for p in ("catalog", "platform", "destinations", "custom")])


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


@pytest.fixture
def switched():
    return []


@pytest.fixture
def reg(roots, switched):
    return r.Registry(roots.custom_root, roots.catalog, roots=roots, sources=FakeSources(),
                      modules=lambda: {"chatapp"}, launch=lambda cid: None,
                      switch=lambda module, on, done: (switched.append((module, on)), done(True)))


@pytest.fixture
def ext(reg, world):
    return api.ExtensionApi(reg, world.context())


def test_each_view_of_the_fixture_tree_has_the_shape(ext):
    out = ext.overview()
    assert_shape(out, SHAPE["$defs"]["overview"])
    ids = [e["id"] for e in out["extensions"]]
    assert ids == ["chatapp", "skyfeed", "recorder", "my-steps"]          # catalog and his own, in order
    assert [a["id"] for a in out["accounts"]] == ["mailco"]                 # an account is listed with the accounts
    assert [d["id"] for d in out["destinations"]] == ["disk"] and out["destinations"][0]["state"] == "off"
    for cid in ids + ["mailco"]:
        one = ext.one(cid)
        assert_shape(one)
        assert "summary" in one
    for nothing in ("notebook", "disk", "nope", "../x"):                    # the platform's parts, a destination
        with pytest.raises(r.Refused) as e:
            ext.one(nothing)
        assert e.value.status == 404


def test_each_valid_fixture_description_has_the_shape(tmp_path, world):
    sources = [os.path.join(VALID, f) for f in sorted(os.listdir(VALID))]
    roots = tree_from(tmp_path, sources)
    reg = r.Registry(roots.custom_root, roots.catalog, roots=roots, sources=FakeSources(), modules=lambda: set())
    got = api.ExtensionApi(reg, world.context())
    cat = reg.catalogue()
    listed = [d["id"] for d in cat.extensions if d["place"] in ("catalog", "custom")]
    assert len(listed) >= 6, listed
    for cid in listed:
        assert_shape(got.one(cid))
    assert_shape(got.overview(), SHAPE["$defs"]["overview"])


def test_a_view_comes_from_the_description(ext):
    chat = ext.one("chatapp")
    assert chat["source"] == "builtin" and chat["order"] == 5 and chat["icon"] == {"sf": "paperplane", "material": "send"}
    assert chat["facets"] == ["runs", "memory", "backup"]
    assert chat["signin"]["ways"] == [{"kind": "device-link", "label": "Link Suslik as a device",
                                      "steps": ["Open the chat app on your phone: Settings ▸ Devices ▸ Link Desktop Device.",
                                                "Scan the code."], "fields": []}]
    assert chat["stores"] == [{"what": "Chat app session: full access to your account", "sealed": True},
                              {"what": "Your chat history", "sealed": False},
                              {"what": "One note per chat and day", "sealed": False}]
    assert [(x["id"], x["role"]) for x in chat["runs"]] == [("signin", "signin"), ("backup", "copy"), ("feed", "memory")]
    assert chat["memory"]["source"] == "chatapp" and chat["backup"]["schedule"] == "daily"
    assert chat["settings"] == [{"key": "CHAT_EXPORT_SELF_ID", "label": "Your chat app user id", "type": "digits", "value": ""}]
    assert ext.one("my-steps")["source"] == "custom"
    assert ext.one("recorder")["account"] is None and ext.one("mailco")["facets"] == ["runs", "tools"]


def test_a_way_says_what_its_kinds_block_draws(ext, world):
    """keys: the key names it declares, never a value (and no "signin" action: keys are set in Secrets); an owner
    client: client "owner" and its setup checks, a sign-in variant and not where anything runs (D50); every other way
    gains nothing."""
    world.secrets["RECORDER_UPLOAD_TOKEN"] = KEY_VALUE
    rec = ext.one("recorder")
    assert rec["signin"]["ways"] == [{"kind": "keys", "label": "", "steps": [], "fields": [], "keys": ["RECORDER_UPLOAD_TOKEN"]}]
    assert "signin" not in rec["actions"] and KEY_VALUE not in json.dumps(rec)
    (mail,) = ext.one("mailco")["signin"]["ways"]
    assert mail["kind"] == "oauth2" and mail["client"] == "owner" and mail["checks"] == [
        {"name": "client", "label": "The OAuth client"}, {"name": "redirects", "label": "Redirect addresses"},
        {"name": "apis", "label": "Enabled APIs"}]
    assert all(c["label"] and c["label"] != c["name"] for c in mail["checks"])             # the apps never draw a raw name
    assert problems({**mail, "checks": ["client"]}, SHAPE["properties"]["signin"]["properties"]["ways"]["items"])
    for cid in ("chatapp", "skyfeed"):
        for way in ext.one(cid)["signin"]["ways"]:
            assert set(way) == {"kind", "label", "steps", "fields"}, way


def test_the_catalogue_is_off_and_needs_every_key_it_declares(reg, world):
    """The blank view (connectors/catalog.json): nothing set and nothing on, so every declared key is in needs, and
    the state stays off (needs_keys is a live state: on, but missing a key). Keys a host holds change nothing."""
    world.secrets.update(CHAT_API_ID="1", RECORDER_UPLOAD_TOKEN=KEY_VALUE)
    got = api.ExtensionApi(reg, world.context()).catalog(reg.catalogue())
    by = by_id(got["extensions"])
    assert by["chatapp"]["needs"] == [{"key": "CHAT_API_ID", "label": "Chat app id"}, {"key": "CHAT_API_HASH", "label": "key"}]
    assert by["recorder"]["needs"] == [{"key": "RECORDER_UPLOAD_TOKEN", "label": "key"}] and by["skyfeed"]["needs"] == []
    assert [w["keys"] for w in by["recorder"]["signin"]["ways"]] == [["RECORDER_UPLOAD_TOKEN"]]
    for e in got["extensions"]:
        assert_shape(e)
        assert e["state"] == "off" and e["on"] is False
    assert KEY_VALUE not in json.dumps(got)


def test_the_sign_in_progress_has_the_shape_of_each_state():
    """A device-link sign-in's progress (§4.3): qr {size, rows} and link, input {name, label, secret}, done; each state
    the shape allows has a valid case, and each invalid case breaks it."""
    login = SHAPE["$defs"]["login"]
    for case in LOGINS["valid"]:
        assert_shape(case, login)
    for case in LOGINS["invalid"]:
        assert problems(case, login), case
    assert {c["state"] for c in LOGINS["valid"]} == set(login["properties"]["state"]["enum"]) == {"open_url", "input", "qr", "done"}


def test_no_field_says_where_a_facet_runs(ext):
    """D50: the shape has no field naming a place, an image, a service or a container, and nothing answered does."""
    for e in ext.overview()["extensions"]:
        assert set(e) <= set(SHAPE["properties"])
    def keys(v):
        if isinstance(v, dict):
            for k, x in v.items():
                yield k
                yield from keys(x)
        elif isinstance(v, list):
            for x in v:
                yield from keys(x)
    views = [ext.overview()] + [ext.one(c) for c in ("chatapp", "skyfeed", "recorder", "my-steps", "mailco")]
    assert not set(keys(views)) & {"place", "image", "service", "runner", "container", "egress", "owns"}
    assert "connectors-proxy" not in json.dumps(views) and "mailco-actions" not in json.dumps(views)


# ── on and state, from where they live ─────────────────────────────────────────────────────────
def test_a_registry_switch_is_on_from_the_registry_and_needs_its_keys(ext, world):
    chat = ext.one("chatapp")                                  # seeded from MODULES (it has the module)
    assert chat["on"] is True and chat["state"] == "needs_keys"
    assert [n["key"] for n in chat["needs"]] == ["CHAT_API_ID", "CHAT_API_HASH"]
    assert chat["needs"][0]["label"] == "Chat app id"
    world.secrets.update(CHAT_API_ID="1", CHAT_API_HASH="2")
    chat = ext.one("chatapp")
    assert chat["state"] == "connected" and chat["needs"] == [] and "off" in chat["actions"]
    rec = ext.one("recorder")
    assert rec["on"] is False and rec["state"] == "off" and "on" in rec["actions"]


def test_the_reads_line_and_the_link_come_only_when_the_description_has_them(ext):
    sky = ext.one("skyfeed")
    assert sky["reads"] == "Reads your daily sky readings."
    assert sky["link"] == {"title": "Open Sky feed", "url": "https://example.com/account/tokens"}
    chat = ext.one("chatapp")
    assert "reads" not in chat and "link" not in chat
    assert_shape(sky)
    assert_shape(chat)
    assert problems({**sky, "link": {"title": "x", "url": "http://plain.example"}}, SHAPE)      # https only
    assert problems({**sky, "link": {"title": "x"}}, SHAPE)


def test_an_embedded_web_way_says_its_page_and_its_cookie_and_no_other_way_does(tmp_path, world):
    web = {"id": "webapp", "version": 1, "title": "Web app", "blurb": "Your web app notes.", "domains": ["api.example.com"],
           "auth": [{"kind": "embedded-web", "label": "Sign in on the web", "url": "https://login.example.com/start",
                     "cookie": "session_id"}],
           "fetch": [{"id": "notes", "url": "https://api.example.com/v1/notes", "items": "data", "key": "{id}", "every": "6h"}]}
    src = tmp_path / "src"
    src.mkdir()
    (src / "catalog--webapp.json").write_text(json.dumps(web))
    roots = tree_from(tmp_path, [str(src / "catalog--webapp.json"), os.path.join(TREE, "catalog", "skyfeed")])
    reg = r.Registry(roots.custom_root, roots.catalog, roots=roots, sources=FakeSources(), modules=lambda: set())
    got = api.ExtensionApi(reg, world.context())
    (way,) = got.one("webapp")["signin"]["ways"]
    assert way == {"kind": "embedded-web", "label": "Sign in on the web", "steps": [], "fields": [],
                   "url": "https://login.example.com/start", "cookie": "session_id"}
    assert_shape(got.one("webapp"))
    (token,) = got.one("skyfeed")["signin"]["ways"]
    assert "url" not in token and "cookie" not in token
    assert problems({**way, "cookie": "bad cookie"}, SHAPE["properties"]["signin"]["properties"]["ways"]["items"])
    assert problems({**way, "url": "http://login.example.com"}, SHAPE["properties"]["signin"]["properties"]["ways"]["items"])


def test_an_engine_connector_is_on_by_its_on_file_and_off_without_a_sign_in(ext, reg):
    sky = ext.one("skyfeed")
    assert sky["on"] is False and sky["state"] == "off" and "signin" in sky["actions"]
    assert [w["kind"] for w in sky["signin"]["ways"]] == ["token"]
    assert sky["signin"]["ways"][0]["fields"] == [{"name": "token", "label": "Sky feed token", "secret": True,
                                                   "placeholder": "", "pattern": "^[A-Za-z0-9_-]{20,200}$", "hint": ""}]
    mine = ext.one("my-steps")                                 # his own, with its on file in the tree
    assert mine["on"] is True


def test_a_switch_in_progress_shows_connecting_and_the_put_answers_at_once(roots, world):
    waiting = []
    reg = r.Registry(roots.custom_root, roots.catalog, roots=roots, sources=FakeSources(), modules=lambda: set(),
                     switch=lambda module, on, done: waiting.append(done))
    world.busy.add("chatapp")
    got = api.ExtensionApi(reg, world.context())
    out = got.put("chatapp", {"on": True})
    assert out["state"] == "connecting" and out["on"] is False and len(waiting) == 1
    world.busy.clear()
    waiting[0](True)
    assert got.one("chatapp")["on"] is True


# ── PUT ────────────────────────────────────────────────────────────────────────────────────────
def test_put_off_stops_its_generated_jobs(ext, reg, roots):
    def running():
        cat, on = jobs.registry_state(roots.custom_root, roots)
        return set(jobs.active(extension_gen.jobs(cat), set(), ext_on=on))
    assert ext.one("chatapp")["on"] is True
    assert {"telegram-backup", "telegram-incremental"} <= running()
    out = ext.put("chatapp", {"on": False})
    assert out["on"] is False and out["state"] == "off"
    assert not {"telegram-backup", "telegram-incremental"} & running()


def test_put_on_is_unsigned_for_the_catalog_and_refused_for_his_own(ext, reg, switched):
    ext.put("chatapp", {"on": False})
    assert ext.put("chatapp", {"on": True})["on"] is True and switched[-1] == ("chatapp", True)
    with pytest.raises(r.Refused) as e:
        ext.put("my-steps", {"on": True})
    assert e.value.status == 400 and e.value.code == "signed_required"
    assert ext.put("my-steps", {"on": False})["on"] is False          # off takes power away: unsigned
    assert ext.put("skyfeed", {"on": True})["on"] is True              # the catalog's own, by its installed digest


@pytest.mark.parametrize("body", [{}, {"on": "yes"}, {"on": True, "memory": {"on": True}}, {"digest": "x"},
                                  {"memory": True}, {"settings": []}, {"settings": {"CHAT_EXPORT_SELF_ID": 5}}])
def test_put_takes_one_change_of_the_documented_kinds(ext, body):
    with pytest.raises(r.Refused) as e:
        ext.put("chatapp", body)
    assert e.value.status == 400


def test_put_backup_is_not_built_yet(ext):
    with pytest.raises(r.Refused) as e:
        ext.put("chatapp", {"backup": {"on": True}})
    assert e.value.status == 501 and e.value.code == "not_enabled"


def test_put_memory_switches_the_source(ext, reg):
    out = ext.put("chatapp", {"memory": {"on": True}})
    assert out["memory"]["on"] is True and reg.sources.set[-1] == ("chatapp", True, "app")
    out = ext.put("skyfeed", {"memory": {"on": True}})
    assert out["memory"] == {"source": "cx-skyfeed", "on": True, "episodes": 0, "ready": 0}
    with pytest.raises(r.Refused):
        ext.put("recorder", {"memory": {"on": True}})                # no memory facet


def test_put_settings_writes_only_the_keys_it_declares(tmp_path, world):
    roots = tree_from(tmp_path, [os.path.join(TREE, p) for p in ("catalog", "platform", "destinations", "custom")])
    rec = os.path.join(roots.catalog, "recorder", "connector.json")
    d = json.load(open(rec))
    d["settings"] = [{"key": "RECORDER_LANGUAGE", "label": "Language", "type": "text"}]
    json.dump(d, open(rec, "w"))
    reg = r.Registry(roots.custom_root, roots.catalog, roots=roots, sources=FakeSources(), modules=lambda: set())
    got = api.ExtensionApi(reg, world.context())
    out = got.put("chatapp", {"settings": {"CHAT_EXPORT_SELF_ID": "123456"}})
    assert world.settings_set == [{"CHAT_EXPORT_SELF_ID": "123456"}] and out["settings"][0]["value"] == "123456"
    for body, code in (({"RECORDER_LANGUAGE": "en"}, "not_its_setting"),     # another extension declares it
                       ({"MODULES": "suslik"}, "not_its_setting"),           # nobody declares it
                       ({"CHAT_EXPORT_SELF_ID": "12a"}, "bad_value"),        # not digits
                       ({"CHAT_EXPORT_SELF_ID": "1\n2"}, "bad_value")):
        with pytest.raises(r.Refused) as e:
            got.put("chatapp", {"settings": body})
        assert e.value.status == 400 and e.value.code == code, body
    assert world.settings_set == [{"CHAT_EXPORT_SELF_ID": "123456"}]


# ── sign-in ────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("cid, way", [("chatapp", "device-link"), ("mailco", "oauth2")])
def test_a_sign_in_kind_not_built_yet_answers_501(ext, cid, way):
    with pytest.raises(api.NotYet) as e:
        ext.signin_start(cid, {"way": way})
    assert e.value.status == 501 and e.value.code == "not_enabled"
    with pytest.raises(api.NotYet):
        ext.signin_setup(cid, "client", {})


def test_a_sign_in_names_one_of_its_ways(ext):
    for body in ({}, {"way": "form"}, {"way": "token", "values": "x"}, {"way": "token", "values": {"token": 5}}):
        with pytest.raises(r.Refused) as e:
            ext.signin_start("skyfeed", body)
        assert e.value.status == 400, body


def test_a_token_sign_in_goes_to_the_registry_and_his_own_is_signed(ext, reg, monkeypatch):
    sealed = []
    monkeypatch.setattr(reg, "set_token", lambda cid, value: sealed.append((cid, value)))
    ext.signin_start("skyfeed", {"way": "token", "values": {"token": "A" * 24}})
    assert sealed == [("skyfeed", "A" * 24)]
    with pytest.raises(r.Refused) as e:
        ext.signin_start("my-steps", {"way": "token", "values": {"token": "A" * 24}})
    assert e.value.code == "signed_required"


def test_nothing_waits_when_no_sign_in_runs(ext):
    assert ext.signin("skyfeed") == {"ways": ext.one("skyfeed")["signin"]["ways"], "login": None}
    with pytest.raises(r.Refused) as e:
        ext.signin_input("skyfeed", {"values": {"code": "123456"}})
    assert e.value.status == 409


# ── runs ───────────────────────────────────────────────────────────────────────────────────────
def test_a_run_starts_its_job_when_on(ext, world):
    out = ext.run("chatapp", "backup")
    assert out["ok"] is True and out["job"] == "telegram-backup" and world.ran == ["telegram-backup"]
    assert out["state"] == "queued" and isinstance(out["since"], int) and out["result"] is None and out["reason"] is None
    for run, status in (("signin", 400), ("nope", 404)):
        with pytest.raises(r.Refused) as e:
            ext.run("chatapp", run)
        assert e.value.status == status
    ext.put("chatapp", {"on": False})
    with pytest.raises(r.Refused) as e:
        ext.run("chatapp", "backup")
    assert e.value.status == 409 and world.ran == ["telegram-backup"]


def test_a_runs_last_and_next_come_from_the_scheduler(ext, world):
    os.makedirs(os.path.join(world.state_dir, "scheduler"))
    with open(os.path.join(world.state_dir, "scheduler", "telegram-backup.json"), "w") as f:
        json.dump({"last_start": 1764331000.5, "last_end": 1764331440.2, "result": "success"}, f)
    runs = {x["id"]: x for x in ext.one("chatapp")["runs"]}
    assert runs["backup"]["lastRun"] == {"at": 1764331440, "ok": True, "state": "done", "reason": None, "result": None}
    assert runs["backup"]["running"] is None and runs["backup"]["now"] is None
    assert runs["feed"]["lastRun"] is None and runs["signin"]["next"] is None
    assert isinstance(runs["backup"]["next"], int) and runs["backup"]["next"] % 60 == 0


def test_a_run_says_why_it_failed_and_since_when_one_runs(ext, world):
    """ui-truth 3.10/2.5: a failed run had no reason and a running one no "since"; both are plain now, and a run asked
    for now carries what it did (the outcome the connector keeps) once its end is the scheduler's last end."""
    os.makedirs(os.path.join(world.state_dir, "scheduler"))
    path = os.path.join(world.state_dir, "scheduler", "telegram-backup.json")
    with open(path, "w") as f:
        json.dump({"last_start": 1764331000, "last_end": 1764331440, "result": "timeout"}, f)
    last = {x["id"]: x for x in ext.one("chatapp")["runs"]}["backup"]["lastRun"]
    assert last == {"at": 1764331440, "ok": False, "state": "failed", "reason": api.RUN_REASONS["timeout"], "result": None}
    assert "timeout" not in last["reason"]
    with open(path, "w") as f:
        json.dump({"last_start": 1764332000, "last_end": 1764331440, "result": "success", "running": True}, f)
    assert {x["id"]: x for x in ext.one("chatapp")["runs"]}["backup"]["running"] == {"since": 1764332000}
    done = {"state": "done", "since": 1764331000, "at": 1764331441, "result": {"count": 12, "unit": "messages"}, "reason": None}
    world.job_runs["telegram-backup"] = done
    with open(path, "w") as f:
        json.dump({"last_start": 1764331000, "last_end": 1764331440, "result": "success"}, f)
    run = {x["id"]: x for x in ext.one("chatapp")["runs"]}["backup"]
    assert run["lastRun"] == {"at": 1764331440, "ok": True, "state": "done", "reason": None, "result": {"count": 12, "unit": "messages"}}
    assert run["now"] == done


def test_a_scheduled_run_says_what_it_did_did_in_part_or_skipped(ext, world):
    """ui-truth: a scheduled run reported only ok. Its end is now done with what it said it did, partial or skipped with
    its own plain why (the scheduler keeps the run's `RESULT`, `partial:` and `skipped:` lines), or failed with why."""
    os.makedirs(os.path.join(world.state_dir, "scheduler"))
    path = os.path.join(world.state_dir, "scheduler", "telegram-backup.json")

    def last(**state):
        with open(path, "w") as f:
            json.dump({"last_start": 1764331000, "last_end": 1764331440, **state}, f)
        return {x["id"]: x for x in ext.one("chatapp")["runs"]}["backup"]["lastRun"]

    said = {"result": {"count": 7, "unit": "chat"}, "partial": None, "skipped": None}
    assert last(result="success", said=said) == {"at": 1764331440, "ok": True, "state": "done", "reason": None,
                                                 "result": {"count": 7, "unit": "chat"}}
    why = "2 of 3 accounts could not be read."
    assert last(result="success", said={**said, "partial": why}) == {
        "at": 1764331440, "ok": True, "state": "partial", "reason": why, "result": {"count": 7, "unit": "chat"}}
    skip = "The backup is paused: resume it first."
    assert last(result="success", said={"result": None, "partial": None, "skipped": skip}) == {
        "at": 1764331440, "ok": True, "state": "skipped", "reason": skip, "result": None}
    # what a failed run printed earlier says nothing: it failed, with the plain why
    got = last(result="failed", said={"result": {"count": 7, "unit": "chat"}, "partial": None, "skipped": skip})
    assert got == {"at": 1764331440, "ok": False, "state": "failed", "reason": api.RUN_REASONS["failed"], "result": None}
    # a run's sentence is one line, cut to 300 characters
    assert last(result="success", said={"partial": "a\nb " + "x" * 400})["reason"] == ("a b " + "x" * 400)[:300]


# ── the overview's backup ──────────────────────────────────────────────────────────────────────
UNKNOWN_KEY = {"state": "unknown", "lostAt": None, "inBackup": None, "exported": False}
# the Backups page's own fields (scripts/backup_page.py; tests/test_backup_page.py), on a server with nothing set up
PAGE = {"restore": None, "mirror": None, "running": None, "canBackUpNow": False, "backUpNowAfter": None,
        "canConfirmKey": False, "keyProblem": None, "keyConfirmed": False, "keyConfirmedAt": None,
        "destination": None, "canChangeDestination": False}


def test_the_backup_overview_says_where_and_when(ext, world, monkeypatch):
    monkeypatch.delenv("CX_VAULT_KEY", raising=False)
    assert ext.overview()["backup"] == {"keyExported": False, "offServer": False, "last": None, "verified": None,
                                        "problem": "not_set_up", "vaultKey": UNKNOWN_KEY, **PAGE}
    world.settings["BACKUP_REMOTE"] = "remote:bucket"
    with open(os.path.join(world.state_dir, "backup-status.json"), "w") as f:
        json.dump({"last_backup_ok": 1764303000.4, "last_backup_result": "ok"}, f)
    assert ext.overview()["backup"] == {"keyExported": False, "offServer": True,
                                        "last": {"at": 1764303000, "ok": True, "result": "ok"},
                                        "verified": None, "problem": "not_verified", "vaultKey": UNKNOWN_KEY,
                                        **PAGE, "destination": {"kind": "remote"}}
    with open(os.path.join(world.state_dir, "backup-status.json"), "w") as f:
        json.dump({"last_backup_ok": 1764303000, "last_backup_failed": 1764389400, "last_backup_result": "failed"}, f)
    assert ext.overview()["backup"]["last"] == {"at": 1764389400, "ok": False, "result": "failed"}
    assert ext.overview()["backup"]["problem"] == "failed"


def test_the_backup_overview_says_what_the_proof_shows(ext, world, monkeypatch, tmp_path):
    import server_proof
    import time as _t
    world.settings["BACKUP_REMOTE"] = "remote:bucket"
    k = tmp_path / "vault.key"
    k.write_bytes(os.urandom(32))
    monkeypatch.setenv("CX_VAULT_KEY", str(k))
    server_proof.ensure_identity(world.state_dir, str(k), fresh=True, key_made=True)
    status = os.path.join(world.state_dir, "backup-status.json")
    with open(status, "w") as f:
        json.dump({"last_backup_ok": 1, "last_backup_result": "ok", "last_restore_result": "ok"}, f)
    server_proof.record_verified(world.state_dir, snapshot_id="ab", snapshot_time="2026-11-30T03:00:00Z",
                                 repository="r", vault_key="same")
    b = ext.overview()["backup"]
    assert b["problem"] is None and b["verified"]["snapshotAt"] == "2026-11-30T03:00:00Z"
    assert b["vaultKey"] == {"state": "ok", "lostAt": None, "inBackup": True, "exported": False}
    server_proof.record_verified(world.state_dir, snapshot_id="ab", snapshot_time="t", repository="r",
                                 vault_key="absent", now=_t.time() - 4 * 86400)
    b = ext.overview()["backup"]
    assert b["problem"] == "out_of_date" and b["vaultKey"]["inBackup"] is False
    with open(status, "w") as f:
        json.dump({"last_backup_ok": 1, "last_backup_result": "ok", "last_restore_result": "failed"}, f)
    assert ext.overview()["backup"]["problem"] == "restore_failed"
    k.write_bytes(os.urandom(32))                                     # the key changed under the running server
    assert ext.overview()["backup"]["vaultKey"]["state"] == "lost"
    server_proof.ensure_identity(world.state_dir, str(k), fresh=False, key_made=True, now=42)
    assert ext.overview()["backup"]["vaultKey"]["lostAt"] == 42


# ── the real catalog, through the connector service ────────────────────────────────────────────
@pytest.fixture
def host(tmp_path):
    return Host(tmp_path)


@pytest.fixture
def conn(host, tmp_path, monkeypatch):
    key = tmp_path / "vault.key"
    key.write_bytes(os.urandom(32))
    key.chmod(0o600)
    monkeypatch.setenv("CX_VAULT_KEY", str(key))
    logs = []
    c = C.Connector(host, state_dir=str(tmp_path / "connect"), log=logs.append, more_dir=str(tmp_path / "state"))
    c.settle_s = 0
    c.logs = logs
    s = c.more.slack()
    monkeypatch.setattr(s, "auth_test", lambda token: ({"ok": True, "team_id": "T1", "team": "Acme", "user_id": "U1",
                                                        "user": "ann"}, ["search:read.public"]))
    monkeypatch.setattr(s, "_post", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(c.more.registry, "launch", lambda cid: None)
    return c


@pytest.fixture
def http(conn):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), C.make_handler(conn, lambda: "t0ken"))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    answers = []

    def call(method, path, body=None):
        req = urllib.request.Request(base + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                     headers={"authorization": "Bearer t0ken", "content-type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                raw, status = resp.read(), resp.status
        except urllib.error.HTTPError as e:
            raw, status = e.read(), e.code
        answers.append(raw)
        return status, json.loads(raw)
    call.answers = answers
    yield call
    srv.shutdown()


def by_id(items):
    return {e["id"]: e for e in items}


def test_the_state_gains_the_extensions_and_keeps_every_old_field(conn, host):
    st = conn.state()
    for old in ("keys", "catalog", "modules", "busy", "switched", "logins", "imports", "google", "whatsapp", "telegram",
                "bot", "tailnet", "more"):
        assert old in st
    assert_shape({k: st[k] for k in ("extensions", "accounts", "destinations", "backup")}, SHAPE["$defs"]["overview"])
    # a storage service signed in to through rclone is an extension only: the older list has no such sign-in
    assert [e["id"] for e in st["extensions"] if e["id"] != "dropbox-files"] == [c["id"] for c in st["more"]["connectors"]]


def test_the_catalogs_on_and_state_come_from_their_sign_ins_and_keys(conn, host, http):
    """The fix of registry.json's v2 entries for these: Slack-style accounts, keys and the engine's own."""
    ext = by_id(conn.state()["extensions"])
    assert all(ext[c]["on"] is False and ext[c]["state"] == "off" for c in ("slack", "fireflies", "flights", "oura", "garmin"))
    assert [n["key"] for n in ext["fireflies"]["needs"]] == ["FIREFLIES_API_KEY"]
    assert [(w["kind"], w["keys"]) for w in ext["flights"]["signin"]["ways"]] == [("keys", ["SERPAPI_KEY", "TRAVELPAYOUTS_TOKEN"])]
    assert "signin" not in ext["fireflies"]["actions"]
    host._secrets = {"FIREFLIES_API_KEY": KEY_VALUE}
    status, slack = http("POST", "/v1/ext/slack/signin", {"way": "token", "label": "work", "values": {"token": SLACK_TOKEN}})
    assert status == 200, slack
    assert slack["on"] is True and slack["state"] == "connected" and slack["accounts"] == [{"label": "work", "name": "Acme (ann)"}]
    ext = by_id(conn.state()["extensions"])
    assert ext["fireflies"]["on"] is True and ext["fireflies"]["state"] == "connected" and ext["fireflies"]["needs"] == []
    assert ext["flights"]["on"] is False
    status, slack = http("DELETE", "/v1/ext/slack/accounts/work")
    assert status == 200 and slack["on"] is False and slack["accounts"] == []
    for cid in ("slack", "fireflies"):
        status, err = http("PUT", f"/v1/ext/{cid}", {"on": False})
        assert status == 400 and err["code"] == "bad_request"


def test_the_form_sign_in_waits_for_its_code_and_can_be_cancelled(conn, host, http):
    host.procs.append(Proc({"state": "code"}, "WAIT", {"state": "done"}))
    status, g = http("POST", "/v1/ext/garmin/signin", {"way": "form", "values": {"email": "ann@example.com", "password": GARMIN_PASSWORD}})
    assert status == 200 and g["state"] == "connecting"
    login = g["signin"]["login"]
    assert login["kind"] == "form" and login["state"] == "input" and [f["name"] for f in login["fields"]] == ["code"]
    status, s = http("GET", "/v1/ext/garmin/signin")
    assert status == 200 and s["login"] == login
    status, g = http("POST", "/v1/ext/garmin/signin/input", {"values": {"code": "123456"}})
    assert status == 200 and g["on"] is True and g["state"] == "connected" and g["signin"]["login"] is None
    assert g["accounts"] == [{"label": "account", "name": "ann@example.com"}]
    host.procs.append(Proc({"state": "code"}, "WAIT"))
    http("POST", "/v1/ext/garmin/signin", {"way": "form", "values": {"email": "ann@example.com", "password": GARMIN_PASSWORD}})
    status, s = http("DELETE", "/v1/ext/garmin/signin")
    assert status == 200 and s["login"] is None


def test_the_routes_answer_their_errors_in_the_usual_shape(conn, http):
    assert http("GET", "/v1/ext/nope")[0] == 404
    status, err = http("POST", "/v1/ext/fireflies/signin", {"way": "keys"})          # its keys are set in Secrets
    assert status == 400 and "Secrets" in err["error"]
    status, err = http("POST", "/v1/ext/oura/signin/setup/client", {})
    assert status == 400 and set(err) == {"error", "code"}
    status, err = http("POST", "/v1/ext/oura/upload", {})
    assert status == 501 and err["code"] == "not_enabled"
    status, err = http("PUT", "/v1/ext/oura", {"settings": {"OURA_CLIENT_ID": "x"}})
    assert status == 400 and err["code"] == "not_its_setting"


def test_the_routes_need_the_bearer(conn):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), C.make_handler(conn, lambda: "t0ken"))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{srv.server_address[1]}/v1/ext", headers={"authorization": "Bearer no"})
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(req, timeout=10)
        assert e.value.code == 401
    finally:
        srv.shutdown()


def test_an_oauth_sign_in_answers_the_address_to_open(conn, host, http, monkeypatch):
    monkeypatch.setattr(conn.more.registry, "oauth_start",
                        lambda cid, device, redirect: f"https://cloud.example.com/authorize?state=s1&for={cid}&d={device}")
    status, o = http("POST", "/v1/ext/oura/signin", {"way": "oauth2", "device": "dev1", "redirect": "https://bot.example.com/cb"})
    assert status == 200 and o["signin"]["login"] == {"kind": "oauth2", "state": "open_url", "detail": "",
                                                      "fields": [], "url": "https://cloud.example.com/authorize?state=s1&for=oura&d=dev1"}
    assert http("POST", "/v1/ext/oura/signin", {"way": "oauth2"})[0] == 400                # no device or redirect


def test_no_answer_holds_a_secret_a_key_or_a_path(conn, host, http, tmp_path):
    host._secrets = {"FIREFLIES_API_KEY": KEY_VALUE, "OURA_CLIENT_ID": "oura-id-1", "OURA_CLIENT_SECRET": OURA_SECRET}
    host._settings["BACKUP_REMOTE"] = "remote:bucket"
    host.procs.append(Proc({"state": "done"}))
    calls = [("GET", "/v1/ext", None), ("GET", "/v1/state", None),
             ("POST", "/v1/ext/slack/signin", {"way": "token", "label": "work", "values": {"token": SLACK_TOKEN}}),
             ("POST", "/v1/ext/slack/signin", {"way": "token", "label": "work", "values": {"token": "xoxp-short"}}),
             ("POST", "/v1/ext/garmin/signin", {"way": "form", "values": {"email": "ann@example.com", "password": GARMIN_PASSWORD}}),
             ("POST", "/v1/ext/oura/signin", {"way": "token", "values": {"token": "A" * 24}}),
             ("POST", "/v1/ext/oura/signin", {"way": "token", "values": {"token": KEY_VALUE + " x"}}),
             ("PUT", "/v1/ext/oura", {"memory": {"on": True}}), ("PUT", "/v1/ext/oura", {"on": False}),
             ("PUT", "/v1/ext/oura", {"settings": {"OURA_CLIENT_SECRET": OURA_SECRET}})]
    calls += [("GET", f"/v1/ext/{c}", None) for c in ("slack", "garmin", "fireflies", "flights", "oura")]
    calls += [("GET", f"/v1/ext/{c}/signin", None) for c in ("slack", "garmin", "oura")]
    calls += [("DELETE", "/v1/ext/garmin/accounts/account", None), ("DELETE", "/v1/ext/slack/accounts/work", None),
              ("POST", "/v1/ext/oura/run/fetch", {}), ("DELETE", "/v1/ext/oura/signin", None)]
    for method, path, body in calls:
        http(method, path, body)
    assert len(http.answers) == len(calls)
    for raw in http.answers:
        for secret in (KEY_VALUE, SLACK_TOKEN, GARMIN_PASSWORD, OURA_SECRET):
            assert secret.encode() not in raw
        for prefix in (str(tmp_path), "/srv/suslik", "/home/", "/var/lib", "/run/"):
            assert prefix.encode() not in raw, raw[:300]
    for line in conn.logs:
        assert not any(s in line for s in (KEY_VALUE, SLACK_TOKEN, GARMIN_PASSWORD, OURA_SECRET))


def test_no_view_of_the_fixture_tree_holds_a_path(ext, roots, world, tmp_path):
    world.settings["CHAT_EXPORT_SELF_ID"] = "4242"
    text = json.dumps([ext.overview()] + [ext.one(c) for c in ("chatapp", "skyfeed", "recorder", "my-steps", "mailco")])
    assert str(tmp_path) not in text and "data:" not in text and "vault:" not in text and '"at": "state"' not in text


def test_next_of_an_every_job_is_its_last_start_plus_every_even_when_overdue(ext):
    class Every:
        every, calendars = 900, []
    assert ext._next(Every(), {"last_start": 1000}) == 1900                  # long past: answered as it is
    assert ext._next(Every(), {"last_start": 1000}) == 1900                  # and the same on the next read
    assert ext._next(Every(), {}) is None


@pytest.mark.parametrize("tz", ["UTC", "Pacific/Auckland", "America/New_York"])
def test_next_of_a_cron_job_is_the_first_minute_its_lines_hold(ext, world, roots, tz):
    import datetime as dt
    from zoneinfo import ZoneInfo
    world.settings["OWNER_TZ"] = tz
    for job in extension_gen.jobs(r.catalogue(roots)).values():
        got = ext._next(job, {})
        t = dt.datetime.now(ZoneInfo(tz)).replace(second=0, microsecond=0) + dt.timedelta(minutes=1)
        while not job.due(t):                                                  # the slow way, minute by minute
            t += dt.timedelta(minutes=1)
        assert got == int(t.timestamp()), job.name


def test_the_catalogue_names_keys_as_the_connector_does():
    """extension_gen reads the key labels from connector.py's source without importing it; they must agree."""
    import connector as C
    import extension_gen
    assert extension_gen.key_labels() == C.KEY_LABELS
