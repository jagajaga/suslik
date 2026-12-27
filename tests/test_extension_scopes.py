# SPDX-License-Identifier: AGPL-3.0-only
"""Secret scopes and compose fragments come from descriptions (docs: the one extension standard, §4.5, §5, §8.1, D11).
A skill's keys go to the scope it names (skill.scope); an extension with runs or a service gets ext-<id>, one file per
key (mode 600) that its compose fragment mounts as a secret. stack-init.py's SCOPES keeps only the keys no description
declares, and what it renders is byte for byte what it rendered before (the golden, captured from that code with the
invented secrets.env beside it). The registry lists the fragments of the service extensions that are on in
state/extensions.compose.yml, and scripts/stack includes those, and only those, that are a catalog extension's own
compose.yml. Every value here is invented; none is printed."""
import hashlib
import importlib.util
import json
import os
import pathlib
import shutil
import stat
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import connectors_registry as r  # noqa: E402
import extension_gen as g  # noqa: E402

GOLD = pathlib.Path(__file__).parent / "fixtures/extensions/golden/scopes"
TREE = os.path.join(ROOT, "tests", "fixtures", "extensions", "tree")


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


init = _load("stack_init_scopes", "scripts/stack-init.py")


def _roots(tree) -> r.Roots:
    tree = str(tree)
    return r.Roots(catalog=os.path.join(tree, "catalog"), platform=os.path.join(tree, "platform"),
                   destinations=os.path.join(tree, "destinations"), custom_root=os.path.join(tree, "custom"))


@pytest.fixture
def today():
    return r.catalogue(r.Roots())


@pytest.fixture
def fixture_cat():
    return r.catalogue(_roots(TREE))


def _install(tmp_path):
    shutil.copy(GOLD / "invented-secrets.env", tmp_path / "secrets.env")
    shutil.copy(GOLD / "invented-dot.env", tmp_path / ".env")
    return str(tmp_path / "state")


def _values() -> list[str]:
    out = []
    for name in ("invented-secrets.env", "invented-dot.env"):
        for line in (GOLD / name).read_text().splitlines():
            if "=" in line and not line.startswith("#") and line.split("=", 1)[1]:
                out.append(line.split("=", 1)[1].strip('"'))
    return out


# ── the scopes of today's catalogue ─────────────────────────────────────────────────────────────
def test_todays_catalogue_names_the_skill_keys_in_their_scopes(today):
    assert today.refused == []
    assert g.scopes(today) == {"gateway": ["SERPAPI_KEY", "TRAVELPAYOUTS_TOKEN"], "meetings": ["FIREFLIES_API_KEY"]}


def test_the_merged_scopes_are_todays(today):
    golden = json.loads((GOLD / "scopes.json").read_text())
    assert init.scopes(today) == golden["scopes"]
    assert init.scope_services(today) == golden["services"]


def test_scopes_keeps_only_keys_no_description_declares(today):
    assert init.declared_in_scopes(today) == []


def test_a_declared_key_left_in_scopes_is_named(today, monkeypatch):
    """The guard above can fail: a key a description declares that SCOPES still lists by hand."""
    monkeypatch.setitem(init.SCOPES, "gateway", [*init.SCOPES["gateway"], "SERPAPI_KEY"])
    assert init.declared_in_scopes(today) == ["gateway: SERPAPI_KEY"]


@pytest.mark.parametrize("google", [False, True])
def test_the_rendered_scope_files_are_byte_for_byte_todays(tmp_path, google, today):
    golden = json.loads((GOLD / "scopes.json").read_text())["rendered"]["google_in_gateway" if google else "default"]
    state = _install(tmp_path)
    report, changed = init.write_secret_scopes(state, google, root=str(tmp_path), cat=today)
    assert (report, changed) == (golden["report"], golden["changed"])
    d = os.path.join(state, "secrets")
    got = {}
    for name in sorted(os.listdir(d)):
        data = open(os.path.join(d, name), "rb").read()
        got[name] = {"keys": [line.split("=", 1)[0] for line in data.decode().splitlines()],
                     "sha256": hashlib.sha256(data).hexdigest(), "mode": oct(os.stat(os.path.join(d, name)).st_mode & 0o777)}
    assert got == golden["files"]


# ── generated ext-<id> scopes (the fixture tree) ───────────────────────────────────────────────
def test_jobs_and_services_get_a_scope_of_their_own(fixture_cat):
    got = g.scopes(fixture_cat)
    assert got == {"ext-chatapp": ["CHAT_API_ID", "CHAT_API_HASH"], "ext-recorder": ["RECORDER_UPLOAD_TOKEN"]}
    assert init.scope_services(fixture_cat)["ext-recorder"] == ["recorder"]
    assert init.scope_services(fixture_cat)["ext-chatapp"] == []


def test_a_skill_scope_takes_the_skill_keys():
    cat = r.Catalogue(extensions=[
        {"id": "maps", "place": "catalog", "keys": ["MAPS_KEY"], "skill": {"name": "maps", "keys": ["MAPS_KEY"],
                                                                          "scope": "gateway"}},
        {"id": "notes", "place": "catalog", "keys": ["NOTES_KEY"], "skill": {"keys": ["NOTES_KEY"]}},
        {"id": "watch", "place": "catalog", "runs": [{"id": "copy", "run": ["x"]}]}], destinations=[])
    assert g.scopes(cat) == {"gateway": ["MAPS_KEY"]}       # no scope: the skill's keys go nowhere; no keys: no scope


def test_ext_scope_files_are_one_private_file_per_key(tmp_path, fixture_cat, capsys):
    state = _install(tmp_path)
    with open(tmp_path / "secrets.env", "a") as f:
        f.write("RECORDER_UPLOAD_TOKEN=invented-recorder-token\n")
    report, changed = init.write_secret_scopes(state, False, root=str(tmp_path), cat=fixture_cat)
    base = pathlib.Path(state) / "secrets"
    assert {"ext-chatapp", "ext-recorder"} <= set(changed)
    assert (base / "ext-recorder" / "RECORDER_UPLOAD_TOKEN").read_text() == "invented-recorder-token"
    assert (base / "ext-chatapp" / "CHAT_API_ID").read_text() == "invented-chat-api-id"
    assert not (base / "ext-chatapp" / "CHAT_API_HASH").exists()                    # no value: no file
    for f in (base / "ext-recorder" / "RECORDER_UPLOAD_TOKEN", base / "ext-chatapp" / "CHAT_API_ID"):
        assert stat.S_IMODE(os.stat(f).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(base / "ext-recorder").st_mode) == 0o700
    assert not (base / "ext-recorder.env").exists()
    assert "ext-recorder: 1 key(s)" in report
    # unchanged: nothing to restart; a key that loses its value loses its file
    assert init.write_secret_scopes(state, False, root=str(tmp_path), cat=fixture_cat)[1] == []
    text = (tmp_path / "secrets.env").read_text().replace("invented-recorder-token", "")
    (tmp_path / "secrets.env").write_text(text)
    assert init.write_secret_scopes(state, False, root=str(tmp_path), cat=fixture_cat)[1] == ["ext-recorder"]
    assert not (base / "ext-recorder" / "RECORDER_UPLOAD_TOKEN").exists()
    out = capsys.readouterr()
    assert not any(v in out.out + out.err + "".join(report) for v in _values() + ["invented-recorder-token"])


def test_nothing_but_the_scope_files_holds_a_value(tmp_path, fixture_cat):
    state = _install(tmp_path)
    init.write_secret_scopes(state, False, root=str(tmp_path), cat=fixture_cat)
    reg = r.Registry(str(tmp_path / "connectors"), _roots(TREE).catalog, roots=_roots(TREE), modules=None, switch=None,
                     fragments_file=str(tmp_path / "state" / "extensions.compose.yml"))
    reg.write_registry_json()
    for dirpath, _, files in os.walk(tmp_path):
        for name in files:
            path = os.path.join(dirpath, name)
            if path.startswith(os.path.join(state, "secrets")) or name in ("secrets.env", ".env"):
                continue
            data = open(path, "rb").read()
            assert not any(v.encode() in data for v in _values()), path


def test_a_skill_scope_no_service_reads_is_named(today):
    assert init.unknown_scopes(today) == []
    cat = r.Catalogue(extensions=[{"id": "maps", "place": "catalog", "keys": ["MAPS_KEY"],
                                   "skill": {"name": "maps", "keys": ["MAPS_KEY"], "scope": "elsewhere"}}],
                      destinations=[])
    assert init.unknown_scopes(cat) == ["maps: elsewhere"]
    assert "elsewhere" not in init.scopes(cat)


def test_the_key_files_of_a_scope_that_went_are_removed(tmp_path, fixture_cat):
    state = _install(tmp_path)
    init.write_secret_scopes(state, False, root=str(tmp_path), cat=fixture_cat)
    base = pathlib.Path(state) / "secrets"
    assert (base / "ext-chatapp" / "CHAT_API_ID").exists()
    (base / "ext-gone").mkdir()
    (base / "ext-gone" / "OLD_KEY").write_text("invented-old")
    report, _ = init.write_secret_scopes(state, False, root=str(tmp_path), cat=r.catalogue(r.Roots()))
    assert not (base / "ext-chatapp").exists() and not (base / "ext-gone").exists()
    assert {"ext-chatapp: removed", "ext-gone: removed"} <= set(report)
    assert (base / "gateway.env").exists()


# ── fragments ───────────────────────────────────────────────────────────────────────────────────
def test_todays_catalogue_has_no_fragment(today):
    assert g.fragments(today, {d["id"] for d in today.extensions}) == []


def test_the_fragment_of_a_service_that_is_on(fixture_cat):
    assert g.fragments(fixture_cat, {"recorder", "chatapp"}) == ["connectors/catalog/recorder/compose.yml"]
    assert g.fragments(fixture_cat, {"chatapp"}) == []


def test_the_registry_writes_the_fragment_list(tmp_path):
    shutil.copytree(TREE, tmp_path / "tree")
    roots = _roots(tmp_path / "tree")
    out = tmp_path / "state" / "extensions.compose.yml"
    os.makedirs(out.parent)
    reg = r.Registry(roots.custom_root, roots.catalog, roots=roots, modules=None, switch=None, fragments_file=str(out))
    reg.write_registry_json()
    assert g.read_fragments(out.read_text()) == []
    os.makedirs(os.path.join(roots.custom_root, "recorder"), exist_ok=True)
    open(os.path.join(roots.custom_root, "recorder", r.ON), "w").close()
    reg.write_registry_json()
    assert g.read_fragments(out.read_text()) == ["connectors/catalog/recorder/compose.yml"]
    assert out.read_text().splitlines()[-1] == "- connectors/catalog/recorder/compose.yml"


def test_without_a_fragments_file_the_registry_writes_none(tmp_path):
    roots = _roots(TREE)
    r.Registry(str(tmp_path / "c"), roots.catalog, roots=roots, modules=None, switch=None).write_registry_json()
    assert not list(tmp_path.rglob("extensions.compose.yml"))


def test_the_fragments_file_sits_in_the_stacks_state_directory(tmp_path):
    assert r.fragments_file({"STATE_DIR": str(tmp_path)}, "/nonexistent") == str(tmp_path / "extensions.compose.yml")
    assert r.fragments_file({}, str(tmp_path)) is None                      # no state/ in the checkout
    os.makedirs(tmp_path / "state")
    assert r.fragments_file({}, str(tmp_path)) == str(tmp_path / "state" / "extensions.compose.yml")
    # STATE_DIR in the instance's settings, as scripts/stack reads it there
    os.makedirs(tmp_path / "config")
    os.makedirs(tmp_path / "elsewhere")
    (tmp_path / "config" / "instance.env").write_text(f'STATE_DIR="{tmp_path}/elsewhere"\n')
    assert r.fragments_file({}, str(tmp_path)) == str(tmp_path / "elsewhere" / "extensions.compose.yml")
    (tmp_path / "other.env").write_text(f"STATE_DIR={tmp_path}/state\n")
    assert r.fragments_file({"MYBOT_INSTANCE_ENV": str(tmp_path / "other.env")}, str(tmp_path)) == \
        str(tmp_path / "state" / "extensions.compose.yml")


# ── scripts/stack includes the listed fragments, and nothing else ──────────────────────────────
def _stack(tmp_path, listed, *, extra=None, state_dir=None, modules="auth", args=("up", "-d")):
    root = tmp_path / "root"
    for d in ("scripts", "config", "stack", "state", "connectors/catalog/recorder", "connectors/catalog/other"):
        (root / d).mkdir(parents=True, exist_ok=True)
    shutil.copy(os.path.join(ROOT, "scripts", "stack"), root / "scripts" / "stack")
    shutil.copy(os.path.join(ROOT, "config", "instance_settings.sh"), root / "config" / "instance_settings.sh")
    shutil.copy(os.path.join(TREE, "catalog", "recorder", "compose.yml"), root / "connectors/catalog/recorder/compose.yml")
    (root / "outside.yml").write_text("services: {}\n")
    if not (root / "connectors/catalog/other/compose.yml").is_symlink():
        (root / "connectors/catalog/other/compose.yml").symlink_to(root / "outside.yml")
    for setup in extra or []:
        setup(root)
    state = pathlib.Path(state_dir) if state_dir else root / "state"
    state.mkdir(parents=True, exist_ok=True)
    (state / "extensions.compose.yml").write_text(g.fragments_text(listed))
    fake = tmp_path / "bin"
    fake.mkdir(exist_ok=True)
    (fake / "docker").write_text('#!/bin/sh\n[ "$1 $2" = "compose version" ] && exit 0\necho "ARGS=$*"\n')
    (fake / "docker").chmod(0o755)
    (tmp_path / "instance.env").write_text(f"STACK_LAYOUT=hardened\nMODULES={modules}\n"
                                           + (f"STATE_DIR={state_dir}\n" if state_dir else ""))
    env = {"PATH": f"{fake}:{os.environ['PATH']}", "MYBOT_INSTANCE_ENV": str(tmp_path / "instance.env"),
           "HOME": str(tmp_path)}
    p = subprocess.run([str(root / "scripts" / "stack"), *args], capture_output=True, text=True, env=env)
    return p, root


def test_the_stack_includes_a_listed_fragment_and_its_profile(tmp_path):
    p, root = _stack(tmp_path, ["connectors/catalog/recorder/compose.yml"])
    assert p.returncode == 0, p.stderr
    assert f"-f {root}/stack/compose.yml -f {root}/connectors/catalog/recorder/compose.yml" in p.stdout
    assert "--profile ext-recorder" in p.stdout


def test_the_stack_reads_the_list_where_state_dir_says(tmp_path):
    p, root = _stack(tmp_path, ["connectors/catalog/recorder/compose.yml"], state_dir=str(tmp_path / "srv-state"))
    assert p.returncode == 0 and f"-f {root}/connectors/catalog/recorder/compose.yml" in p.stdout


def _cloud(root):
    for name in ("dropbox-files", "linked"):
        (root / "connectors/cloud" / name).mkdir(parents=True, exist_ok=True)
    shutil.copy(os.path.join(ROOT, "connectors/cloud/dropbox-files/compose.yml"), root / "connectors/cloud/dropbox-files")
    if not (root / "connectors/cloud/linked/compose.yml").is_symlink():
        (root / "connectors/cloud/linked/compose.yml").symlink_to(root / "outside.yml")


def test_a_storage_services_file_joins_only_with_its_module(tmp_path):
    p, root = _stack(tmp_path, [], extra=[_cloud])
    assert p.returncode == 0 and "connectors/cloud" not in p.stdout                    # off
    p, _ = _stack(tmp_path, [], extra=[_cloud], modules="auth,dropbox-files,linked")
    assert p.stdout.count(f"-f {root}/connectors/cloud/dropbox-files/compose.yml") == 1 and "--profile dropbox-files" in p.stdout
    assert "cloud/linked" not in p.stdout                                                # never through a link
    # switched off already: whoever removes its container names its profile
    p, _ = _stack(tmp_path, [], extra=[_cloud], args=("--profile", "dropbox-files", "rm", "-sf", "dropbox-files"))
    assert p.returncode == 0 and f"-f {root}/connectors/cloud/dropbox-files/compose.yml" in p.stdout


def test_a_storage_services_file_defines_its_own_hardened_service_alone():
    import yaml
    for d in sorted(pathlib.Path(ROOT, "connectors", "cloud").iterdir()):
        doc = yaml.safe_load((d / "compose.yml").read_text())
        assert set(doc) == {"services"} and set(doc["services"]) == {d.name}
        svc = doc["services"][d.name]
        assert svc["profiles"] == [d.name] and svc["read_only"] is True and svc["cap_drop"] == ["ALL"]
        assert svc["security_opt"] == ["no-new-privileges:true"] and "ports" not in svc
        assert all(v.endswith(":ro") for v in svc["volumes"])


def test_the_stack_without_fragments_runs_as_today(tmp_path):
    p, root = _stack(tmp_path, [])
    assert p.returncode == 0 and p.stderr == ""
    assert p.stdout.strip() == (f"ARGS=compose --project-directory {root} -f {root}/stack/compose.yml "
                                f"--env-file {tmp_path}/instance.env --profile auth --profile embedder up -d")


@pytest.mark.parametrize("entry", [
    "connectors/catalog/../../outside.yml",          # climbs out
    "/etc/compose.yml",                             # absolute
    "connectors/platform/graph/compose.yml",        # not a catalog extension's
    "connectors/catalog/recorder/other.yml",        # not its compose.yml
    "connectors/catalog/missing/compose.yml",       # not there
    "connectors/catalog/other/compose.yml",         # a link out of its directory
    "connectors/catalog/Recorder/compose.yml",      # not an id
])
def test_the_stack_refuses_any_other_fragment(tmp_path, entry):
    p, root = _stack(tmp_path, ["connectors/catalog/recorder/compose.yml", entry])
    assert p.returncode == 0, p.stderr
    assert "refused" in p.stderr and entry[:40] in p.stderr
    args = p.stdout.split()
    files = [args[i + 1] for i, a in enumerate(args) if a == "-f"]
    assert files == [f"{root}/stack/compose.yml", f"{root}/connectors/catalog/recorder/compose.yml"]


# ── every fragment is its own service only, and has the extension shape (§8.1, D9) ─────────────────────────────
# scripts/stack hands fragments to compose on the host, where the docker proxy sees only the containers it makes; so
# each catalog fragment is checked here: what it may define, and that the container compose makes of it passes the
# proxy's extension policy.
import extension_fragments  # noqa: E402

FRAGMENT_ENV = {"DATA_DIR": "/srv/example/data", "VAULT_HOST_DIR": "/srv/example/vault",
                "STATE_DIR": "/srv/example/suslik/state", "PUID": "1000", "PGID": "1000"}
CROOT = "/srv/example/data/home/.local/state/suslik/connectors"
_spec = importlib.util.spec_from_file_location("dockerproxy_s", os.path.join(ROOT, "stack/dockerproxy/proxy.py"))
proxy = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(proxy)


def _entries(roots, monkeypatch):
    for k, v in FRAGMENT_ENV.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("MYBOT_ROOT", "/srv/example/suslik")
    reg = r.Registry(CROOT, roots.catalog, roots=roots, modules=None, switch=None)
    return reg.extension_entries()


def _check(d, text, entries) -> list[str]:
    doc = extension_fragments.load(text, FRAGMENT_ENV)
    problems = g.fragment_problems(d, doc)
    if problems:
        return problems
    policy = proxy.Policy("example", ["/srv/example/suslik", "/srv/example/vault", "/srv/example/data"],
                          realpath=lambda p: p, connectors_root=CROOT, extensions=lambda: entries, puid="1000:1000",
                          ext_secrets="/srv/example/suslik/state/secrets")
    why = policy.create_ok(extension_fragments.create_body(doc, d["service"]["name"], "example"))
    return [f"{d['id']}: {why}"] if why else []


@pytest.mark.parametrize("tree", ["checkout", "fixture"])
def test_every_fragment_defines_its_own_service_with_the_extension_shape(tree, monkeypatch):
    roots = r.Roots() if tree == "checkout" else _roots(TREE)
    cat = r.catalogue(roots)
    entries = _entries(roots, monkeypatch)
    services = [d for d in cat.extensions if d.get("service")]
    assert tree == "checkout" or services                      # the fixture tree has one: the guard sees something
    for d in services:
        assert d["place"] == "catalog"
        path = os.path.join(roots.catalog, d["id"], g.FRAGMENT)
        assert os.path.isfile(path) and not os.path.islink(path), d["id"]
        assert _check(d, open(path, encoding="utf-8").read(), entries) == []


@pytest.mark.parametrize("change,reason", [
    (lambda t: t.replace("services:\n", "services:\n  scheduler:\n    image: example/other\n", 1),
     "exactly the service"),                                                                   # merges into a core one
    (lambda t: t.replace("services:\n", "services:\n  openclaw-gateway:\n    environment: {X: y}\n", 1),
     "exactly the service"),
    (lambda t: t + "networks:\n  edge:\n    internal: false\n", "networks"),
    (lambda t: t + "volumes:\n  extra: {}\n", "volumes"),
    (lambda t: t.replace('profiles: ["ext-recorder"]', 'profiles: ["ext-recorder", "suslik"]'), "profile"),
    (lambda t: t.replace("suslik.extension: recorder", "suslik.extension: chatapp"), "labelled"),
    (lambda t: t.replace("secrets/ext-recorder/RECORDER_UPLOAD_TOKEN", "secrets/gateway.env"), "key files"),
    (lambda t: t.replace("read_only: true", "read_only: false"), "read-only root"),             # loosens the shape
    (lambda t: t.replace("mem_limit: 1g", "mem_limit: 5g"), "4 GB"),
    (lambda t: t.replace("- edge", "- edge\n      - graph"), "networks"),
    (lambda t: t.replace("connectors/recorder/state:/inbox", "connectors/chatapp/state:/inbox"), "not its own"),
])
def test_a_fragment_that_reaches_further_is_refused(change, reason, monkeypatch):
    roots = _roots(TREE)
    d = r.catalogue(roots).get("recorder")
    text = open(os.path.join(TREE, "catalog", "recorder", g.FRAGMENT), encoding="utf-8").read()
    changed = change(text)
    assert changed != text
    got = _check(d, changed, _entries(roots, monkeypatch))
    assert any(reason in line for line in got), got


# ── no two extensions' stores overlap (a platform part's tree may hold others') ────────────────────────────────
@pytest.mark.parametrize("tree", ["checkout", "fixture"])
def test_no_two_extensions_stores_overlap(tree, monkeypatch):
    roots = r.Roots() if tree == "checkout" else _roots(TREE)
    entries = _entries(roots, monkeypatch)
    assert any(s["path"] for e in entries for s in e["stores"])
    assert g.store_overlaps(entries) == []


def test_a_store_inside_another_extensions_is_named():
    entries = [{"id": "a", "place": "catalog", "stores": [{"name": "x", "path": "/srv/example/data/a"}]},
               {"id": "b", "place": "catalog", "stores": [{"name": "y", "path": "/srv/example/data/a/inner"}]},
               {"id": "c", "place": "catalog", "stores": [{"name": "z", "path": "/srv/example/data/a"}]},
               {"id": "p", "place": "platform", "stores": [{"name": "all", "path": "/srv/example/data"}]}]
    assert g.store_overlaps(entries) == ["the store a/x holds b/y", "the store a/x is the same directory as c/z",
                                         "the store b/y is inside c/z"]


# ── the meetings file: its keys, and never one without the upload token ─────────────────────────────────


def _meetings_install(tmp_path, secrets, token_file=None):
    state, keys = tmp_path / "state", tmp_path / "data" / "suslik" / "keys"
    keys.mkdir(parents=True)
    (tmp_path / ".env").write_text("NEO4J_PASSWORD=x\n", encoding="utf-8")
    (tmp_path / "secrets.env").write_text("".join(f"{k}={v}\n" for k, v in secrets.items()), encoding="utf-8")
    if token_file is not None:
        (keys / "meetings.token").write_text(token_file, encoding="utf-8")
    return str(state), str(keys)


def _meetings_env(state):
    return (pathlib.Path(state) / "secrets" / "meetings.env").read_text(encoding="utf-8")


def test_the_meetings_file_carries_the_fireflies_key(tmp_path):
    """meeting-sync polls Fireflies; the key reaches its file through the fireflies description's scope."""
    state, keys = _meetings_install(tmp_path, {"UPLOAD_TOKEN": "invented-upload", "FIREFLIES_API_KEY": "invented-ff"})
    init.write_secret_scopes(state, False, root=str(tmp_path), cat=None, modules=frozenset({"meetings"}),
                             keys_dir=keys)
    assert "FIREFLIES_API_KEY=invented-ff\n" in _meetings_env(state)
    assert "FIREFLIES_API_KEY" not in (pathlib.Path(state) / "secrets" / "gateway.env").read_text(encoding="utf-8")


def test_a_lost_upload_token_comes_from_the_servers_key_file(tmp_path):
    """Live, 2026-12-01: secrets.env had no UPLOAD_TOKEN, the file was rewritten without it, and meeting-sync
    crash-looped ("UPLOAD_TOKEN must be set"). The Suslik server's meetings.token holds the same secret."""
    state, keys = _meetings_install(tmp_path, {"ANTHROPIC_API_KEY": "invented-a"}, token_file="invented-upload\n")
    init.write_secret_scopes(state, False, root=str(tmp_path), cat=None, modules=frozenset({"meetings"}),
                             keys_dir=keys)
    assert "UPLOAD_TOKEN=invented-upload\n" in _meetings_env(state)
    # secrets.env still wins over the file
    (tmp_path / "secrets.env").write_text("UPLOAD_TOKEN=invented-newer\n", encoding="utf-8")
    init.write_secret_scopes(state, False, root=str(tmp_path), cat=None, modules=frozenset({"meetings"}),
                             keys_dir=keys)
    assert "UPLOAD_TOKEN=invented-newer\n" in _meetings_env(state)


def test_no_upload_token_anywhere_keeps_the_old_file_and_fails(tmp_path):
    state, keys = _meetings_install(tmp_path, {"UPLOAD_TOKEN": "invented-upload"})
    init.write_secret_scopes(state, False, root=str(tmp_path), cat=None, modules=frozenset({"meetings"}),
                             keys_dir=keys)
    before = _meetings_env(state)
    (tmp_path / "secrets.env").write_text("ANTHROPIC_API_KEY=invented-a\n", encoding="utf-8")
    with pytest.raises(init.MissingKeys) as e:
        init.write_secret_scopes(state, False, root=str(tmp_path), cat=None, modules=frozenset({"meetings"}),
                                 keys_dir=keys)
    assert "UPLOAD_TOKEN" in e.value.args[0] and "invented" not in str(e.value.args)
    assert _meetings_env(state) == before
    assert "gateway" in e.value.args[2]                     # the other files were still written
    # the meetings module off: no token needed, the file follows secrets.env as before
    init.write_secret_scopes(state, False, root=str(tmp_path), cat=None, modules=frozenset(), keys_dir=keys)
    assert "UPLOAD_TOKEN" not in _meetings_env(state)
