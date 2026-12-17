# SPDX-License-Identifier: AGPL-3.0-only
"""One registry over four directories (docs: the one extension standard, §3, §5, §5.3, §9.2): the catalog, the
platform's own parts, the backup destinations and the owner's own connectors load into one catalogue; the on-state
of an extension with a legacy module is seeded once from MODULES and then written to both places; registry.json is
v2 and keeps the v1 list for the readers that still expect it; the platform's own parts are described, valid and
always on. The fixture tree (tests/fixtures/extensions/tree) holds invented ids only."""
import json
import os
import shutil
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import connectors_registry as r  # noqa: E402
from connectors.engine import definition  # noqa: E402

TREE = os.path.join(ROOT, "tests", "fixtures", "extensions", "tree")
PLATFORM = os.path.join(ROOT, "connectors", "platform")
V1_KEYS = {"id", "title", "on", "memory_on", "namespace", "source", "kind"}


class FakeSources:
    def __init__(self):
        self.memory = {}

    def memory_on(self, source):
        return self.memory.get(source, False)

    def set_memory(self, source, on, by):
        self.memory[source] = on


class Modules:
    """installer.modules() as the registry is given it: what MODULES holds, and how often it was read."""

    def __init__(self):
        self.now, self.reads = set(), 0

    def set(self, names):
        self.now = set(names)

    def __call__(self):
        self.reads += 1
        return set(self.now)


@pytest.fixture
def ext_roots(tmp_path):
    shutil.copytree(TREE, tmp_path / "tree")
    t = tmp_path / "tree"
    return r.Roots(catalog=str(t / "catalog"), platform=str(t / "platform"), destinations=str(t / "destinations"),
                   custom_root=str(t / "custom"))


@pytest.fixture
def modules():
    return Modules()


@pytest.fixture
def switched():
    return []


@pytest.fixture
def registry(ext_roots, modules, switched):
    return r.Registry(ext_roots.custom_root, ext_roots.catalog, roots=ext_roots, sources=FakeSources(),
                      modules=modules, switch=lambda module, on, done: (switched.append((module, on)), done(True)))


# ── the catalogue ────────────────────────────────────────────────────────────────────────────────
def test_catalogue_loads_four_places(ext_roots):
    c = r.catalogue(ext_roots)
    assert {e["place"] for e in c.extensions} == {"catalog", "platform", "custom"}
    assert [d["id"] for d in c.destinations] == ["disk"]


def test_extensions_are_sorted_by_order_then_id_and_accounts_are_those_of_kind_account(ext_roots):
    c = r.catalogue(ext_roots)
    assert [e["id"] for e in c.extensions] == ["chatapp", "skyfeed", "recorder", "mailco", "my-steps", "notebook"]
    assert [a["id"] for a in c.accounts] == ["mailco"]
    assert c.get("disk")["place"] == "destination" and c.get("notebook")["kind"] == "platform"
    assert c.get("nothing") is None


def test_stores_and_the_owner_of_a_path_come_from_the_descriptions(ext_roots):
    c = r.catalogue(ext_roots)
    assert [s["name"] for s in c.stores("chatapp")] == ["session", "archive", "notes"]
    assert c.stores("skyfeed") == [] and c.stores("nothing") == []
    assert c.owner_of_path("chat-backup/bin/daily.sh") == "chatapp"         # a directory it owns
    assert c.owner_of_path("chat-feeder.sh") == "chatapp"                   # a file it owns
    assert c.owner_of_path("./scripts/notebook-snapshot.sh") == "notebook"
    assert c.owner_of_path("notebook") == "notebook"
    assert c.owner_of_path("chat-feeder.sh.bak") is None and c.owner_of_path("scripts/other.sh") is None


def test_a_refused_description_or_one_in_the_wrong_directory_is_left_out(ext_roots, capsys):
    bad = os.path.join(ext_roots.platform, "broken")
    os.makedirs(bad)
    with open(os.path.join(bad, "connector.json"), "w") as f:
        f.write("{}")
    shutil.copytree(os.path.join(ext_roots.catalog, "skyfeed"), os.path.join(ext_roots.platform, "skyfeed"))
    r._warned.clear()
    ids = [e["id"] for e in r.catalogue(ext_roots).extensions]
    assert "broken" not in ids and ids.count("skyfeed") == 1
    err = capsys.readouterr().err
    assert "platform/broken is refused" in err and "platform/skyfeed is refused" in err


def test_an_id_is_one_thing_and_the_platform_keeps_it(ext_roots, capsys):
    sky = json.load(open(os.path.join(ext_roots.catalog, "skyfeed", "connector.json")))
    os.makedirs(os.path.join(ext_roots.catalog, "notebook"))
    with open(os.path.join(ext_roots.catalog, "notebook", "connector.json"), "w") as f:
        json.dump({**sky, "id": "notebook"}, f)                # a valid catalog description with a platform part's id
    r._warned.clear()
    c = r.catalogue(ext_roots)
    assert [e["place"] for e in c.extensions if e["id"] == "notebook"] == ["platform"]
    assert "catalog/notebook is left out" in capsys.readouterr().err


def test_catalog_specs_is_the_catalog_place_only_in_the_old_shape(ext_roots):
    specs = r.catalog_specs(ext_roots.catalog)
    assert [d["id"] for d in specs] == ["chatapp", "skyfeed", "recorder", "mailco"]
    assert all("place" not in d for d in specs)


def test_the_registry_finds_the_platform_and_destinations_beside_its_catalog(ext_roots):
    reg = r.Registry(ext_roots.custom_root, ext_roots.catalog, sources=FakeSources())
    assert reg.roots.platform == ext_roots.platform and reg.roots.destinations == ext_roots.destinations
    assert [d["id"] for d in reg.catalogue().destinations] == ["disk"]


# ── on and off ───────────────────────────────────────────────────────────────────────────────────
def test_platform_parts_are_always_on(registry):
    assert all(registry.ext_on(e["id"]) for e in registry.catalogue().extensions if e["place"] == "platform")


def test_legacy_module_seeds_on_state_once(registry, modules):
    modules.set({"chatapp"})                                  # fixture installer.modules() stub
    assert registry.ext_on("chatapp") is True
    modules.set(set())
    assert registry.ext_on("chatapp") is True                 # seeded; MODULES no longer read


def test_a_legacy_module_that_is_not_installed_seeds_off_once(registry, modules):
    assert registry.ext_on("chatapp") is False and modules.reads == 1
    modules.set({"chatapp"})
    assert registry.ext_on("chatapp") is False and modules.reads == 1
    base = os.path.join(registry.root, "chatapp")
    assert os.path.isfile(os.path.join(base, ".seeded")) and not os.path.exists(os.path.join(base, "on"))


def test_a_read_that_does_not_seed_answers_what_seeding_would_and_writes_nothing(registry, modules):
    """The owner invariant's snapshot (scripts/extension_invariant.py) reads the registry without changing it."""
    modules.set({"chatapp"})
    assert registry.ext_on("chatapp", seed=False) is True
    assert not os.path.exists(os.path.join(registry.root, "chatapp"))
    assert registry.ext_on("chatapp") is True                 # the real first read seeds the same answer


def _with_memory(registry, **memory):
    """The catalogue with chatapp's memory changed in memory only: the validators refuse a legacy description without
    carry, and the first read must hold whatever is loaded."""
    cat = registry.catalogue()
    d = cat.get("chatapp")
    d["memory"] = {k: v for k, v in {**d["memory"], **memory}.items() if v is not None}
    return cat, d["memory"]["source"]


@pytest.mark.parametrize("default", ["carry", None, "off"])
def test_an_installed_module_keeps_its_memory_whatever_the_description_says(registry, modules, default):
    """D25, G11: a service the installation has keeps its memory on; a missing default means carry."""
    cat, source = _with_memory(registry, default=default)
    registry.sources.memory[source] = True
    modules.set({"chatapp"})
    assert registry.ext_on("chatapp", cat) is True and registry.sources.memory[source] is True


def test_a_legacy_description_without_a_default_carries_memory_over(registry, modules):
    cat, source = _with_memory(registry, default=None)
    assert "default" not in cat.get("chatapp")["memory"]
    registry.sources.memory[source] = True
    modules.set({"chatapp"})
    assert registry.ext_on("chatapp", cat) is True and registry.sources.memory[source] is True


def test_off_starts_memory_off_only_for_a_module_new_to_the_installation(registry, modules):
    cat, source = _with_memory(registry, default="off")
    registry.sources.memory[source] = True
    assert registry.ext_on("chatapp", cat) is False and registry.sources.memory[source] is False
    registry.sources.memory[source] = True                   # the owner turns it on: seeded, so it stays
    assert registry.ext_on("chatapp", cat) is False and registry.sources.memory[source] is True


def test_without_a_modules_reader_nothing_is_seeded(ext_roots):
    """The scheduler rewrites registry.json every tick without knowing MODULES: it must not seed an off state."""
    reg = r.Registry(ext_roots.custom_root, ext_roots.catalog, roots=ext_roots, sources=FakeSources())
    assert reg.ext_on("chatapp") is False
    reg.write_registry_json()
    assert not os.path.exists(os.path.join(ext_roots.custom_root, "chatapp", ".seeded"))


def test_an_extension_without_a_legacy_module_is_its_on_file(registry, modules):
    modules.set({"skyfeed"})
    assert registry.ext_on("skyfeed") is False and modules.reads == 0
    assert registry.ext_on("my-steps") is True
    assert registry.ext_on("nothing") is False


def test_switch_writes_both_places(registry, modules, switched):
    registry.set_ext_on("chatapp", False)
    assert not registry.ext_on("chatapp") and switched == [("chatapp", False)]


def test_switching_on_writes_both_places_and_ends_the_seeding(registry, modules, switched):
    registry.set_ext_on("chatapp", True)
    assert switched == [("chatapp", True)] and registry.ext_on("chatapp") is True and modules.reads == 0
    registry.set_ext_on("chatapp", False)
    modules.set({"chatapp"})
    assert registry.ext_on("chatapp") is False and switched[-1] == ("chatapp", False)


def test_a_switch_that_fails_leaves_the_on_file_as_it_was(ext_roots, modules):
    def refuse(module, on, done):
        raise r.Refused(409, "busy", "Something is being switched; try again in a moment")
    reg = r.Registry(ext_roots.custom_root, ext_roots.catalog, roots=ext_roots, sources=FakeSources(),
                     modules=modules, switch=refuse)
    modules.set({"chatapp"})
    with pytest.raises(r.Refused):
        reg.set_ext_on("chatapp", False)
    assert reg.ext_on("chatapp") is True


def test_a_switch_that_fails_after_it_started_leaves_the_registry_as_it_was(ext_roots, modules):
    """The connector service's switch runs in the background: the registry waits for its answer."""
    pending = []
    reg = r.Registry(ext_roots.custom_root, ext_roots.catalog, roots=ext_roots, sources=FakeSources(), modules=modules,
                     switch=lambda module, on, done: pending.append(done))
    modules.set({"chatapp"})
    assert reg.ext_on("chatapp") is True
    reg.set_ext_on("chatapp", False)
    assert reg.ext_on("chatapp") is True                     # not yet: MODULES has not changed
    pending.pop()(False)                                     # undone there
    assert reg.ext_on("chatapp") is True
    reg.set_ext_on("chatapp", False)
    pending.pop()(True)
    assert reg.ext_on("chatapp") is False


def test_an_unknown_modules_answer_defers_the_seeding(ext_roots):
    """instance.env without MODULES answers None: not trusted to mean that nothing is installed."""
    answers = [None, {"chatapp"}]
    reg = r.Registry(ext_roots.custom_root, ext_roots.catalog, roots=ext_roots, sources=FakeSources(),
                     modules=lambda: answers[0])
    assert reg.ext_on("chatapp") is False
    assert not os.path.exists(os.path.join(ext_roots.custom_root, "chatapp", ".seeded"))
    answers.pop(0)
    assert reg.ext_on("chatapp") is True


def test_without_a_switch_only_the_registry_is_written(ext_roots, modules):
    reg = r.Registry(ext_roots.custom_root, ext_roots.catalog, roots=ext_roots, sources=FakeSources(), modules=modules)
    reg.set_ext_on("chatapp", True)
    assert reg.ext_on("chatapp") is True


def test_a_platform_part_and_an_unknown_id_have_no_switch(registry, switched):
    with pytest.raises(r.Refused) as e:
        registry.set_ext_on("notebook", False)
    assert e.value.status == 400
    with pytest.raises(r.Refused) as e:
        registry.set_ext_on("nothing", True)
    assert e.value.status == 404
    with pytest.raises(r.Refused) as e:
        registry.set_ext_on("chatapp", "yes")
    assert e.value.status == 400 and switched == []


def test_an_engine_connector_is_switched_with_its_digest_not_here(registry):
    """set_on checks the digest of what is installed; a switch without it would turn on a changed definition."""
    for cid in ("skyfeed", "my-steps"):
        with pytest.raises(r.Refused) as e:
            registry.set_ext_on(cid, True)
        assert e.value.status == 400


# ── registry.json v2 ─────────────────────────────────────────────────────────────────────────────
def test_registry_json_v2_keeps_v1_list(registry, tmp_path):
    registry.write_registry_json()
    doc = json.loads((registry.root / "registry.json").read_text())
    assert doc["v"] == 2 and isinstance(doc["connectors"], list)
    assert {"id", "title", "on", "memory_on", "namespace", "source", "kind"} <= set(doc["connectors"][0])


def test_the_v1_list_is_the_engine_connectors_exactly_as_before(registry):
    registry.write_registry_json()
    doc = json.loads(open(os.path.join(registry.root, "registry.json")).read())
    assert doc["connectors"] == registry.entries()
    assert [e["id"] for e in doc["connectors"]] == ["skyfeed", "my-steps"]
    assert all(set(e) == V1_KEYS for e in doc["connectors"])


def test_each_extension_carries_its_place_facets_memory_jobs_keys_exports_and_backup(registry, modules):
    modules.set({"chatapp"})
    registry.sources.memory["chatapp"] = True
    registry.write_registry_json()
    doc = json.loads(open(os.path.join(registry.root, "registry.json")).read())
    ext = {e["id"]: e for e in doc["extensions"]}
    assert list(ext) == ["chatapp", "skyfeed", "recorder", "mailco", "my-steps", "notebook"]
    chat = ext["chatapp"]
    assert set(chat) == {"id", "title", "kind", "place", "on", "facets", "memory", "jobs", "keys", "exports", "backup",
                         "state", "stores", "service"}
    assert (chat["kind"], chat["place"], chat["on"], chat["state"]) == ("fetch", "catalog", True, "connected")
    assert chat["facets"] == definition.facets(json.load(open(os.path.join(TREE, "catalog", "chatapp", "connector.json"))))
    assert chat["memory"] == {"source": "chatapp", "on": True, "namespaces": [], "prefixes": ["chat_", "chatroom_"],
                              "assistant": True, "feeder": "feed", "state": ["feeder-state.json"], "since": True,
                              "priority": True}
    assert chat["jobs"] == ["telegram-backup", "telegram-incremental"]
    assert chat["keys"] == ["CHAT_API_ID", "CHAT_API_HASH"]
    assert chat["exports"] == [{"name": "chat-archive", "store": "archive", "readers": ["gateway:dossier"]}]
    assert chat["backup"]["stores"] == ["session", "archive", "notes"]
    # the stores with the paths they resolve to here (the docker proxy binds nothing else, §8.1)
    assert [(st["name"], st["at"]) for st in chat["stores"]] == [
        ("session", "state"), ("archive", {"setting": "CHAT_BACKUP_DIR", "default": "data:chat-backup"}),
        ("notes", "vault:Chats")]
    assert chat["stores"][0]["path"] == os.path.join(registry.root, "chatapp", "state")
    assert chat["service"] is None
    assert ext["recorder"]["service"] == {"name": "recorder", "inbound": "/upload"}
    sky = ext["skyfeed"]
    assert sky["memory"]["source"] == "cx-skyfeed" and sky["memory"]["namespaces"] == ["cx_skyfeed"]
    assert sky["memory"]["on"] is False and sky["backup"] is None and sky["state"] == "off"
    assert ext["mailco"]["keys"] == ["MAILCO_OAUTH_CLIENT_ID", "MAILCO_OAUTH_CLIENT_SECRET"]
    assert ext["mailco"]["memory"] is None and ext["mailco"]["jobs"] == ["mailco-token-check"]
    assert (ext["notebook"]["on"], ext["notebook"]["place"], ext["notebook"]["state"]) == (True, "platform", "running")
    assert ext["my-steps"]["place"] == "custom" and ext["my-steps"]["on"] is True


def test_the_public_copy_is_the_same_v2_document(registry):
    registry.write_registry_json()
    pub = os.path.join(registry.root, "_registry", "registry.json")
    assert open(pub).read() == open(os.path.join(registry.root, "registry.json")).read()
    assert json.loads(open(pub).read())["v"] == 2


# ── the platform's own parts ─────────────────────────────────────────────────────────────────────
PLATFORM_IDS = {"graph", "vault", "vault-history", "suslik", "assistant", "media", "connectors", "backup", "keyring",
                "federation", "circles"}


def _platform():
    out = {}
    for name in sorted(os.listdir(PLATFORM)):
        path = os.path.join(PLATFORM, name, "connector.json")
        out[name] = (definition.load(open(path, encoding="utf-8").read(), custom=False, place="platform",
                                     base_dir=os.path.dirname(path)), open(path, encoding="utf-8").read())
    return out


def test_the_platform_parts_are_exactly_these_and_each_validates_in_its_place():
    got = _platform()
    assert set(got) == PLATFORM_IDS
    assert all(d["id"] == name and d["kind"] == "platform" for name, (d, _) in got.items())


def test_every_platform_part_says_what_it_keeps_and_how_it_is_backed_up_and_names_its_memory_source():
    for name, (d, _) in _platform().items():
        assert "backup" in d, name
        assert "memory" not in d or d["memory"].get("source"), name     # the vault's notes, the other namespaces
        if "none" not in d["backup"]:
            # a store the backup does not name is left out of it (the backup's own key, cache and scratch)
            assert d["stores"] and set(d["backup"]["stores"]) <= {s["name"] for s in d["stores"]}, name


def test_the_platform_parts_are_written_in_english_only():
    for name, (_, text) in _platform().items():
        assert all(ch.isascii() for ch in text if ch.isalpha()), name


def test_the_real_catalogue_holds_the_platform_parts_always_on(tmp_path):
    reg = r.Registry(str(tmp_path), os.path.join(ROOT, "connectors", "catalog"), sources=FakeSources())
    platform = [e["id"] for e in reg.catalogue().extensions if e["place"] == "platform"]
    assert set(platform) == PLATFORM_IDS and all(reg.ext_on(cid) for cid in platform)
    assert not os.listdir(tmp_path)                       # reading writes nothing


def test_the_catalog_and_the_platform_never_share_an_id():
    """Registry.find and connectors_run read the catalog directory directly: a platform id there would be two things."""
    catalog = {n for n in os.listdir(os.path.join(ROOT, "connectors", "catalog"))
               if os.path.isfile(os.path.join(ROOT, "connectors", "catalog", n, "connector.json"))}
    platform = set(os.listdir(PLATFORM))
    assert catalog and platform and not catalog & platform


def test_tick_does_not_run_an_extension_the_engine_does_not_run(ext_roots, registry, monkeypatch):
    """A legacy extension switched on in the registry has an `on` beside the connectors': its runs are not the engine's."""
    import connectors_run as orch
    registry.set_ext_on("chatapp", True)
    assert os.path.isfile(os.path.join(ext_roots.custom_root, "chatapp", "on"))
    paths = orch.Paths(root=ext_roots.custom_root, engine=os.path.join(ROOT, "connectors/engine"),
                       schema=os.path.join(ROOT, "connectors/schema.json"), catalog=ext_roots.catalog,
                       key="/nonexistent", secrets_env="/nonexistent", control="/nonexistent",
                       docker_host="tcp://127.0.0.1:1")
    ran = []
    monkeypatch.setattr(orch, "run", lambda cid, **kw: (ran.append(cid), orch.RunResult("ok"))[1])
    monkeypatch.setattr(orch, "write_registry", lambda env: None)
    orch.tick(orch.Env(paths, paused=lambda source: False))
    assert "chatapp" not in ran and "my-steps" in ran
    with pytest.raises(orch.NotEngine):
        orch.load_definition("chatapp", paths)
    assert sorted(os.listdir(os.path.join(ext_roots.custom_root, "chatapp"))) == [".seeded", "on"]



def test_a_failure_writing_the_fragments_file_says_so_and_not_that_registry_json_failed(ext_roots, tmp_path, capsys):
    blocked = tmp_path / "blocked"
    blocked.write_text("a file, not a directory")
    reg = r.Registry(ext_roots.custom_root, ext_roots.catalog, roots=ext_roots, sources=FakeSources(),
                     fragments_file=str(blocked / "extensions.compose.yml"))
    reg.refresh()
    err = capsys.readouterr().err
    assert "extensions.compose.yml was not written" in err and "registry.json was not written" not in err
    assert (tmp_path / "tree" / "custom" / "registry.json").exists() or os.path.exists(os.path.join(reg.root, "registry.json"))
