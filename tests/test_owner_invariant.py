# SPDX-License-Identifier: AGPL-3.0-only
"""G11, the owner invariant (docs: the one extension standard, §10 G11, §11.2 step 7, §11.5, D49): for anyone already
running Suslik nothing changes. tests/fixtures/owner-shape is a synthetic installation shaped like a long-running one
(every value invented): MODULES with every service, memory on for every source but one paused, Garmin signed in with
its password sealed and its session saved, a Slack-style workspace whose token opens, a registry.json from before the standard (the bare v1 list), feeder
watermarks. The test snapshots it, runs the migration (the registry's first read, Garmin's move-and-verify, the
generators and registry.json), snapshots again and asserts nothing differs; each mutant plants one change an owner
would notice and asserts the comparison names it. scripts/extension_invariant.py is the same check, read-only, for a
live server around a deploy.

Every later step adds to the migration (MIGRATION) and, in scripts/extension_invariant.py, a collector."""
import hashlib
import json
import os
import pathlib
import shutil
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import connectors_more  # noqa: E402
import connectors_registry as cr  # noqa: E402
import extension_invariant as ei  # noqa: E402
import garmin_migrate  # noqa: E402
import jobs  # noqa: E402
import memory_import  # noqa: E402
import extension_api as ext_api  # noqa: E402
import sources  # noqa: E402
from connector_vault import Vault  # noqa: E402

FIXTURE = os.path.join(ROOT, "tests", "fixtures", "owner-shape")
SCRIPT = os.path.join(ROOT, "scripts", "extension_invariant.py")


# ── the installation, and the code it runs ──────────────────────────────────────────────────────
@pytest.fixture
def install(tmp_path):
    """A copy of the fixture, with a fresh vault key and, for every connector that is on there and signs in with a
    form (Garmin), each of its fields sealed with an invented value, and a token for each workspace the fixture has
linked (state/slack/<label>.json): no key or token file is committed."""
    home = tmp_path / "install"
    shutil.copytree(FIXTURE, home, symlinks=True)
    key = home / "state" / "secrets" / "connector-vault.key"
    os.makedirs(key.parent, mode=0o700)
    fd = os.open(key, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.write(fd, os.urandom(32))
    os.close(fd)
    root = home / "state" / "connectors"
    vault = Vault(str(key), str(root))
    for d in cr.catalogue(cr.Roots(custom_root=None)).extensions:
        if (root / d["id"] / cr.ON).exists() and connectors_more.has_form(d):
            for a in d["auth"]:
                for f in a.get("fields", []):
                    vault.seal(d["id"], f["name"], f"invented {d['id']} {f['name']} {os.urandom(4).hex()}".encode())
    for meta in (home / "state" / "slack").glob("*.json"):      # each linked workspace's token, which opens
        fd = os.open(meta.with_suffix(".token"), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.write(fd, f"invented-workspace-token-{os.urandom(8).hex()}".encode())
        os.close(fd)
    return home


def environ_of(home) -> dict:
    """The environment the installation's services and the snapshot see. HOME is the installation's too (the backup
    lists the owner's rclone config and user units under it), so no caller's HOME or account home leaks in."""
    return {"HOME": str(home.parent / "owner-home"), "MYBOT_ROOT": str(home), "MYBOT_STATE_DIR": str(home / "state"),
            "MYBOT_INSTANCE_ENV": str(home / "config" / "instance.env"), "DATA_DIR": str(home / "data"),
            "SUSLIK_SOURCES_DIR": str(home / "sources"), "CX_FEEDER_STATE_DIR": str(home / "feeder-state"),
            "CX_VAULT_KEY": str(home / "state" / "secrets" / "connector-vault.key"),
            "CX_SECRETS_ENV": str(home / "secrets.env")}


def code_copy(tmp_path) -> dict:
    """A copy of the checkout's descriptions and job manifest, for a mutant to change."""
    code = tmp_path / "code"
    for part in ("catalog", "platform"):
        shutil.copytree(os.path.join(ROOT, "connectors", part), code / "connectors" / part,
                        ignore=shutil.ignore_patterns("__pycache__"))
    os.makedirs(code / "config")
    shutil.copy(jobs.MANIFEST, code / "config" / "jobs.toml")
    return {"catalog": str(code / "connectors" / "catalog"), "platform": str(code / "connectors" / "platform"),
            "destinations": str(code / "connectors" / "destinations"), "manifest": str(code / "config" / "jobs.toml")}


def env_of(home, **code) -> "ei.Env":
    return ei.Env.from_environ(environ_of(home), **code)


# ── the migration, as production runs it ────────────────────────────────────────────────────────
def first_read_and_registry_json(env):
    """The connector service's registry: knows MODULES (its first read seeds the extensions with a legacy module) and
    writes registry.json v2 over the v1 list."""
    with ei.installed(env):
        modules = set(sources.instance().get("MODULES", "").replace(" ", "").split(",")) - {""}
        reg = cr.Registry(os.path.join(env.state_dir, "connectors"), env.catalog, roots=env.roots(),
                          sources=cr.Sources(sources.sources_dir()), modules=lambda: set(modules), switch=None)
        cat = reg.catalogue()
        for e in cat.extensions:
            reg.ext_on(e["id"], cat)
        reg.write_registry_json()


def move_and_verify(env):
    """Every move-and-verify that exists: Garmin's plain login into the vault (nothing to do once it is sealed)."""
    with ei.installed(env):
        cat = cr.catalogue(env.roots())
        root = os.path.join(env.state_dir, "connectors")
        for d in cat.extensions:
            if d.get("publish") and connectors_more.has_form(d):
                garmin_migrate.migrate(os.path.join(env.state_dir, d["id"]), Vault(env.vault_key, root), root,
                                       lambda: True)


def generators(env):
    with ei.installed(env):
        jobs.load_all(env.manifest, cr.catalogue(env.roots()), strict=True)


MIGRATION = [first_read_and_registry_json, move_and_verify, generators]


def migrate(env):
    for step in MIGRATION:
        step(env)


# ── G11 ──────────────────────────────────────────────────────────────────────────────────────────
def test_the_migration_changes_nothing_an_owner_sees(install):
    env = env_of(install)
    before = ei.snapshot(env)
    asks = {c.name for c in ei.COLLECTORS if c.mode == "no_new"}       # the owner is asked for nothing today
    assert all(before[c.name] for c in ei.COLLECTORS if c.name not in asks), "every part sees the fixture"
    assert not any(before[name] for name in asks)
    assert ei.inconclusive(before) == []
    assert_covered(env, before)
    migrate(env)
    assert json.loads((install / "state" / "connectors" / "registry.json").read_text())["v"] == cr.REGISTRY_VERSION
    after = ei.snapshot(env)
    assert ei.inconclusive(after) == []
    assert ei.compare(before, after) == []


def assert_covered(env, snap):
    """The fixture holds what each service it runs needs, so a migration that moves a credential or a store is seen:
    every catalog description that is on, or whose legacy module the fixture has, and signs in, has a credential that
    opens; every store has a directory. A migration that adds a service plants its legacy credential here."""
    modules = set(env.settings()["MODULES"].split(","))
    for d in cr.catalogue(env.roots()).extensions:
        if d["place"] != "catalog":
            continue
        used = snap["extensions_on"].get(d["id"]) or (d.get("legacy") or {}).get("module") in modules
        if used and d.get("auth"):
            mine = [k for k, v in snap["credentials"].items() if v and k.startswith(d["id"] + "/")]
            assert mine, f"{d['id']} is on in the fixture but none of its credentials opens"
    assert all(snap["data_dirs"].values()), [k for k, v in snap["data_dirs"].items() if not v]


def test_the_snapshot_sees_the_installation_as_it_is(install):
    """What the fixture holds shows up where the owner would notice it: a guard that sees nothing proves nothing."""
    snap = ei.snapshot(env_of(install))
    settings = json.loads((install / "sources" / "settings.json").read_text())["sources"]
    paused = {sid for sid, s in settings.items() if s.get("memory") is False}
    assert paused and {sid for sid, v in snap["memory"].items() if v == "paused"} >= paused
    modules = ei.Env.from_environ(environ_of(install)).settings()["MODULES"].split(",")
    assert all(snap["extensions_on"][f"module:{m}"] for m in modules)
    assert set(snap["watermarks"]) == set(os.listdir(install / "feeder-state"))
    sealed = {f"{cid}/{os.path.splitext(n)[0]}" for cid in os.listdir(install / "state" / "connectors")
              if os.path.isdir(install / "state" / "connectors" / cid / "sealed")
              for n in os.listdir(install / "state" / "connectors" / cid / "sealed")}
    assert sealed and all(snap["credentials"][name] for name in sealed)
    assert set(snap["jobs"]) >= set(jobs.load(jobs.MANIFEST))
    home = environ_of(install)["HOME"]                  # the installation's own backup additions (config/rules)
    assert snap["backup"][f"sources:{home}/apps/example-sync/data"] is True
    # every source of before the descriptions took some over (captured from that code) is still a memory source
    today = json.loads((pathlib.Path(__file__).parent / "fixtures/extensions/golden/sources/ids.json").read_text())
    assert set(snap["memory"]) >= set(today) and set(snap["namespaces"]) >= set(today)


def test_no_secret_is_in_the_snapshot(install):
    env = env_of(install)
    text = json.dumps(ei.snapshot(env)).encode()
    vault = Vault(env.vault_key, os.path.join(env.state_dir, "connectors"))
    values = [vault.open(cid, os.path.splitext(n)[0]) for cid in os.listdir(install / "state" / "connectors")
              if os.path.isdir(install / "state" / "connectors" / cid / "sealed")
              for n in os.listdir(install / "state" / "connectors" / cid / "sealed")]
    values += [line.partition("=")[2].encode() for line in (install / "secrets.env").read_text().splitlines()
               if "=" in line and not line.startswith("#")]
    values += [p.read_bytes() for p in (install / "state" / "slack").glob("*.token")]
    assert values and all(v and v not in text for v in values)


def test_a_vault_key_that_does_not_open_is_inconclusive(install, tmp_path):
    os.chmod(install / "state" / "secrets" / "connector-vault.key", 0o644)     # the vault refuses a key others read
    assert any("sealed secrets" in line for line in ei.inconclusive(ei.snapshot(env_of(install))))
    out = run_cli(install, "snapshot")
    assert out.returncode == 2 and "inconclusive" in out.stderr and "vault key" in out.stderr
    saved = tmp_path / "before.json"
    saved.write_text(out.stdout)
    os.chmod(install / "state" / "secrets" / "connector-vault.key", 0o600)
    again = run_cli(install, "compare", str(saved))
    assert again.returncode == 2, again.stdout + again.stderr


def test_a_feeder_state_that_cannot_be_read_is_inconclusive(install):
    shutil.rmtree(install / "feeder-state")
    out = run_cli(install, "snapshot")
    assert out.returncode == 2 and "feeder state directory" in out.stderr
    (install / "feeder-state").mkdir()
    (install / "feeder-state" / "feeder-state.json").mkdir()               # a watermark that is not a readable file
    out = run_cli(install, "snapshot")
    assert out.returncode == 2 and "feeder-state.json cannot be read" in out.stderr


# ── the mutants: each change an owner would notice is named ─────────────────────────────────────
def carried_description(code: dict, home) -> str:
    """The catalog directory of a description that carries today's memory state over (memory.default carry, with a
    legacy module). Until a migrated service has one, one is planted for a source that is on in the fixture."""
    for name in sorted(os.listdir(code["catalog"])):
        d = json.load(open(os.path.join(code["catalog"], name, "connector.json")))
        if (d.get("memory") or {}).get("default") == "carry" and (d.get("legacy") or {}).get("module"):
            return name
    installed = ei.Env.from_environ(environ_of(home)).settings()["MODULES"].split(",")
    on = ei.snapshot(env_of(home))["memory"]
    source = next(s for s, (module, _) in memory_import.LEGACY_SOURCES.items() if module in installed and on.get(s) == "on")
    module = memory_import.LEGACY_SOURCES[source][0]
    mem = sources.LEGACY_SPEC[source]["memory"]
    feeder = sources.LEGACY_SPEC[source]["memory"]["job"] + ".sh"
    d = {"id": source, "version": 1, "title": source.capitalize(), "blurb": "Planted by the owner invariant's mutant.",
         "owns": [feeder], "runs": [{"id": "feed", "role": "memory", "run": [f"./{feeder}"]}],
         "memory": {"source": source, "prefixes": list(mem["prefixes"]), "feeder": "feed", "default": "carry"},
         "legacy": {"module": module}}
    os.makedirs(os.path.join(code["catalog"], source))
    with open(os.path.join(code["catalog"], source, "connector.json"), "w") as f:
        json.dump(d, f)
    return source


@pytest.mark.parametrize("default", ["carry", "off"])
def test_a_carry_default_flipped_to_off_is_a_difference(install, tmp_path, default):
    """The description carries memory over (carry) when the snapshot is taken; the migration's copy says off. The
    validators refuse off beside legacy.module (D25), so the service drops out of the catalogue, which the owner sees
    as a service that was on and is not listed any more; carry left as it is changes nothing."""
    code = code_copy(tmp_path)
    name = carried_description(code, install)
    env = env_of(install, **code)
    before = ei.snapshot(env)
    path = os.path.join(code["catalog"], name, "connector.json")
    d = json.load(open(path))
    d["memory"]["default"] = default
    with open(path, "w") as f:
        json.dump(d, f)
    migrate(env)
    diff = ei.compare(before, ei.snapshot(env))
    if default == "carry":
        assert diff == []
    else:
        assert any(name in r and "refused" in r for r in cr.catalogue(env.roots()).refused)
        assert f"{name} was on and is no longer listed" in diff, diff


def test_a_changed_watermark_byte_is_a_difference(install):
    env = env_of(install)
    before = ei.snapshot(env)
    migrate(env)
    name = sorted(before["watermarks"])[0]
    path = install / "feeder-state" / name
    data = bytearray(path.read_bytes())
    data[len(data) // 2] ^= 0x01
    path.write_bytes(bytes(data))
    diff = ei.compare(before, ei.snapshot(env))
    assert any(name in line for line in diff), diff


def test_a_reset_watermark_is_a_difference(install):
    env = env_of(install)
    before = ei.snapshot(env)
    migrate(env)
    name = sorted(before["watermarks"])[-1]
    (install / "feeder-state" / name).unlink()
    assert any(name in line for line in ei.compare(before, ei.snapshot(env)))


def test_a_moved_credential_is_a_difference(install):
    """Garmin's sealed password moved away from where its run opens it: the run would ask for a sign-in again."""
    env = env_of(install)
    before = ei.snapshot(env)
    migrate(env)
    cat = cr.catalogue(env.roots())
    form = next(d for d in cat.extensions if connectors_more.has_form(d))
    secret = next(f["name"] for a in form["auth"] if a["kind"] == "form" for f in a["fields"] if f.get("secret"))
    sealed = install / "state" / "connectors" / form["id"] / "sealed" / f"{secret}.bin"
    os.makedirs(install / "state" / "moved", exist_ok=True)
    os.rename(sealed, install / "state" / "moved" / sealed.name)
    diff = ei.compare(before, ei.snapshot(env))
    assert any(f"{form['id']}/{secret}" in line for line in diff), diff


def test_a_renamed_namespace_is_a_difference(install):
    """A connector's graph namespace as registry.json gives it to the feeder and the Memory page."""
    env = env_of(install)
    before = ei.snapshot(env)
    migrate(env)
    path = install / "state" / "connectors" / "registry.json"
    doc = json.loads(path.read_text())
    entry = next(e for e in doc["connectors"] if before["namespaces"].get(e["source"]) == [e["namespace"]])
    entry["namespace"] += "_renamed"
    path.write_text(json.dumps(doc))
    diff = ei.compare(before, ei.snapshot(env))
    assert any(entry["source"] in line and "namespaces" in line for line in diff), diff


def test_a_changed_job_schedule_is_a_difference(install, tmp_path):
    before = ei.snapshot(env_of(install))
    code = code_copy(tmp_path)
    name = next(n for n, j in jobs.load(code["manifest"]).items() if j.cron)
    text = open(code["manifest"]).read()
    head, sep, rest = text.partition(f"[jobs.{name}]\n")
    first = jobs.load(code["manifest"])[name].cron[0]
    minute, others = first.split(" ", 1)
    changed = f"{(int(minute.split(',')[0]) + 1) % 60 if minute[0].isdigit() else 3} {others}"
    with open(code["manifest"], "w") as f:
        f.write(head + sep + rest.replace(json.dumps(first), json.dumps(changed), 1))
    assert jobs.load(code["manifest"])[name].cron[0] == changed
    env = env_of(install, **code)
    migrate(env)
    diff = ei.compare(before, ei.snapshot(env))
    assert any(name in line and "schedule" in line for line in diff), diff


def test_a_service_that_was_on_and_is_off_is_a_difference(install):
    env = env_of(install)
    before = ei.snapshot(env)
    migrate(env)
    os.unlink(install / "state" / "connectors" / "garmin" / "on")
    assert any("garmin" in line and "off" in line for line in ei.compare(before, ei.snapshot(env)))


def test_a_workspace_token_that_no_longer_opens_is_a_difference(install):
    """An extension whose sign-in kind has no on-switch (a token, one per workspace) is on while it is usable, as the
    API shows it: the fixture's workspace token opens, so it is on; without the token it is off, and that is named."""
    env = env_of(install)
    before = ei.snapshot(env)
    cat = cr.catalogue(env.roots())
    tokened = [d["id"] for d in cat.extensions if connectors_more.has_accounts({**d, "facets": ext_api.facets(d)})
               and not ext_api.on_switch(d)]
    assert tokened and all(before["extensions_on"][cid] for cid in tokened), before["extensions_on"]
    migrate(env)
    for cid in tokened:
        for token in (install / "state" / cid).glob("*.token"):
            token.unlink()
    diff = ei.compare(before, ei.snapshot(env))
    assert all(f"{cid} was on and is now off" in diff for cid in tokened), diff


def test_a_new_sign_in_is_a_difference(install):
    env = env_of(install)
    before = ei.snapshot(env)
    migrate(env)
    status = install / "state" / "connectors" / "garmin" / "out" / "status.json"
    status.write_text(json.dumps({**json.loads(status.read_text()), "result": "needs_signin: the session expired"}))
    diff = ei.compare(before, ei.snapshot(env))
    assert any("garmin" in line and "needs_signin" in line for line in diff), diff


def test_a_writer_the_backup_no_longer_waits_for_is_a_difference(install, tmp_path):
    """The graph's quiesce block lists today's writers: without it the snapshot would be taken mid-write."""
    before = ei.snapshot(env_of(install))
    code = code_copy(tmp_path)
    path = os.path.join(code["platform"], "graph", "connector.json")
    d = json.load(open(path))
    del d["backup"]["quiesce"]
    with open(path, "w") as f:
        json.dump(d, f)
    env = env_of(install, **code)
    migrate(env)
    diff = ei.compare(before, ei.snapshot(env))
    assert any("writer_jobs" in line and "link-people" in line and "gone" in line for line in diff), diff


def test_a_path_the_backup_no_longer_reads_is_a_difference(install, monkeypatch):
    env = env_of(install)
    before = ei.snapshot(env)
    migrate(env)
    import backup
    monkeypatch.setattr(backup, "LEGACY_PARTS", {k: v for k, v in backup.LEGACY_PARTS.items() if k != "vault-history"})
    diff = ei.compare(before, ei.snapshot(env))
    assert any("sources" in line and "vault-snapshots.git" in line and "gone" in line for line in diff), diff


def test_a_moved_data_directory_is_a_difference(install):
    env = env_of(install)
    before = ei.snapshot(env)
    environ = {**environ_of(install), "DATA_DIR": str(install / "elsewhere")}
    diff = ei.compare(before, ei.snapshot(ei.Env.from_environ(environ)))
    assert any("moved" in line for line in diff), diff


def test_a_key_that_no_longer_reaches_its_container_is_a_difference(install, tmp_path):
    """A skill's key the descriptions moved out of the scope its service reads: the service would lose the key."""
    code = code_copy(tmp_path)
    env = env_of(install, **code)
    before = ei.snapshot(env)
    assert before["secret_scopes"]["meetings/FIREFLIES_API_KEY"] is True
    path = os.path.join(code["catalog"], "fireflies", "connector.json")
    d = json.loads(open(path).read())
    d["skill"]["scope"] = "graph-ui"
    open(path, "w").write(json.dumps(d))
    diff = ei.compare(before, ei.snapshot(env))
    assert any("FIREFLIES_API_KEY" in line and "meetings" in line for line in diff), diff


# ── what compare counts ──────────────────────────────────────────────────────────────────────────
def test_compare_counts_losses_not_gains():
    base = {c.name: {} for c in ei.COLLECTORS}
    before = {**base, "credentials": {"a/x": True, "b/y": False}, "needs": {"c": "needs_keys"},
              "extensions_on": {"module:m": True}, "jobs": {"j": ["cron 0 1 * * *", 60, None]}}
    after = {**base, "credentials": {"a/x": True, "b/y": True, "n/z": True}, "needs": {"c": "needs_keys"},
             "extensions_on": {"module:m": True, "e": False}, "jobs": {"j": ["cron 0 1 * * *", 60, None]}}
    assert ei.compare(before, after) == []
    assert ei.compare(before, {**after, "needs": {"c": "needs_keys", "d": "needs_signin"}})
    assert ei.compare(before, {**after, "credentials": {"a/x": False}})
    assert ei.compare(before, {**after, "jobs": {}})
    assert ei.compare(before, {**after, "jobs": {**after["jobs"], "k": ["every 60s", None, None]}})
    assert ei.compare(before, {**after, "extensions_on": {"module:m": False}})
    assert ei.compare(before, {k: v for k, v in after.items() if k != "credentials"})


# ── read-only, and the command line ─────────────────────────────────────────────────────────────
def tree_state(root) -> dict:
    out = {}
    for d, dirs, files in os.walk(root):
        for name in dirs + files:
            p = os.path.join(d, name)
            st = os.lstat(p)
            digest = None
            if os.path.isfile(p) and not os.path.islink(p):
                with open(p, "rb") as f:
                    digest = hashlib.sha256(f.read()).hexdigest()
            out[os.path.relpath(p, root)] = (st.st_mtime_ns, st.st_mode, st.st_size, digest)
    return out


def run_cli(install, *args, cwd=None, script=SCRIPT, drop=()):
    environ = {**{k: v for k, v in os.environ.items() if k in ("PATH", "LANG")}, **environ_of(install)}
    for k in drop:
        environ.pop(k)
    return subprocess.run([sys.executable, script, *args], capture_output=True, text=True, env=environ, cwd=cwd,
                          timeout=120)


def test_the_snapshot_writes_nothing(install):
    seen = tree_state(install)
    ei.snapshot(env_of(install))
    assert tree_state(install) == seen
    out = run_cli(install, "snapshot")
    assert out.returncode == 0, out.stderr
    assert tree_state(install) == seen


def test_the_command_line_snapshots_and_compares(install, tmp_path):
    out = run_cli(install, "snapshot")
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == json.loads(json.dumps(ei.snapshot(env_of(install))))
    saved = tmp_path / "before.json"
    saved.write_text(out.stdout)
    same = run_cli(install, "compare", str(saved))
    assert same.returncode == 0, same.stdout + same.stderr
    name = sorted(json.loads(out.stdout)["watermarks"])[0]
    (install / "feeder-state" / name).write_bytes(b"{}")
    changed = run_cli(install, "compare", str(saved))
    assert changed.returncode == 1 and name in changed.stdout



# ── the installation's own settings, and a snapshot that is whole ───────────────────────────────
def copied_code(tmp_path) -> str:
    """The code, copied elsewhere (as a deploy's checkout of another revision), with an instance.env and backup
    additions of its own that are not the installation's (invented: a different owner, no MODULES, another path)."""
    code = tmp_path / "elsewhere"
    shutil.copytree(ROOT, code, ignore=shutil.ignore_patterns(".git", "node_modules", "__pycache__", "tests", "docs"))
    (code / "config" / "instance.env").write_text("# Invented: the code copy's own settings, not the installation's.\n"
                                                  "OWNER_NAME=Someone Else\nSTACK_LAYOUT=legacy\n")
    (code / "config" / "rules" / "backup-extra.json").write_text('{"sources": ["~/apps/not-this-installation"]}')
    return str(code / "scripts" / "extension_invariant.py")


def test_the_settings_are_the_installations_when_the_code_runs_from_elsewhere(install, tmp_path):
    """Only MYBOT_ROOT names the installation: its config/instance.env is read, not the code copy's."""
    script = copied_code(tmp_path)
    out = run_cli(install, "snapshot", script=script, drop=("MYBOT_INSTANCE_ENV",))
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == json.loads(json.dumps(ei.snapshot(env_of(install))))


@pytest.mark.parametrize("named", [True, False])
def test_no_settings_is_inconclusive(install, tmp_path, named):
    """No instance.env where the installation's should be (MYBOT_INSTANCE_ENV, else <MYBOT_ROOT>/config): exit 2."""
    script = copied_code(tmp_path)
    saved = tmp_path / "before.json"
    saved.write_text(run_cli(install, "snapshot").stdout)
    os.unlink(install / "config" / "instance.env")
    drop = () if named else ("MYBOT_INSTANCE_ENV",)
    out = run_cli(install, "snapshot", script=script, drop=drop)
    assert out.returncode == 2 and "inconclusive" in out.stderr and "instance.env cannot be read" in out.stderr, out.stderr
    again = run_cli(install, "compare", str(saved), script=script, drop=drop)
    assert again.returncode == 2 and "instance.env cannot be read" in again.stderr, again.stdout + again.stderr


def test_settings_without_modules_are_inconclusive(install):
    path = install / "config" / "instance.env"
    path.write_text("".join(line for line in path.read_text().splitlines(keepends=True)
                            if not line.startswith("MODULES=")))
    out = run_cli(install, "snapshot")
    assert out.returncode == 2 and "inconclusive" in out.stderr and "MODULES" in out.stderr, out.stderr


def test_an_extension_off_with_credentials_that_open_is_a_warning(install):
    """The owner may turn a service off and keep its sign-in: the snapshot says so (a warning naming it), and is
    still a baseline (exit 0). The fixture as it is has none."""
    out = run_cli(install, "snapshot")
    assert out.returncode == 0 and "warning" not in out.stderr, out.stderr
    os.unlink(install / "state" / "connectors" / "garmin" / "on")
    out = run_cli(install, "snapshot")
    assert out.returncode == 0, out.stderr
    assert any("warning" in line and "garmin" in line for line in out.stderr.splitlines()), out.stderr


def test_a_backup_plan_with_a_problem_is_inconclusive(install):
    """The backup plan says why it cannot be trusted (here: its additions are not JSON): so is the snapshot."""
    (install / "config" / "rules" / "backup-extra.json").write_text("{not json")
    out = run_cli(install, "snapshot")
    assert out.returncode == 2 and "inconclusive" in out.stderr and "backup-extra.json" in out.stderr, out.stderr


def test_a_symlinked_settings_file_is_said_to_be_one(install):
    path = install / "config" / "instance.env"
    os.rename(path, install / "config" / "real.env")
    os.symlink("real.env", path)
    out = run_cli(install, "snapshot", drop=("MYBOT_INSTANCE_ENV",))
    assert out.returncode == 2 and "is a symlink" in out.stderr and "MYBOT_CONFIG_DIR" in out.stderr, out.stderr


def test_a_usable_view_that_cannot_be_read_is_inconclusive(install, monkeypatch):
    def refuse(*a, **k):
        raise PermissionError("planted")
    monkeypatch.setattr(connectors_more, "More", refuse)
    lines = ei.inconclusive(ei.snapshot(env_of(install)))
    assert any("usable" in line and "PermissionError" in line for line in lines), lines


def test_an_unlisted_extension_without_an_on_switch_is_inconclusive(install, monkeypatch):
    listed = ext_api.listed
    monkeypatch.setattr(ext_api, "listed", lambda d: listed(d) and d["id"] != "slack")
    lines = ei.inconclusive(ei.snapshot(env_of(install)))
    assert any("slack" in line and "does not list" in line for line in lines), lines
