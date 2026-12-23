# SPDX-License-Identifier: AGPL-3.0-only
"""Checks of WhatsApp job, source, key-scope, backup-list and compose settings. The proxy tests use partial requests
modelled on compose entries. These tests don't start a service or container."""
import importlib.util
import pathlib
import re
import sys

import pytest

yaml = pytest.importorskip("yaml")

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import backup as b  # noqa: E402
import connectors_registry as cr  # noqa: E402
import instance_settings  # noqa: E402
import jobs  # noqa: E402
import sources  # noqa: E402


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


proxy = _load("dockerproxy_whatsapp", "stack/dockerproxy/proxy.py")
init = _load("stack_init_whatsapp", "scripts/stack-init.py")

INSIDE = "/srv/bot/data/whatsapp"            # under DATA_DIR, as a new installation has it
OUTSIDE = "/srv/bot/whatsapp"                # beside DATA_DIR
SETTINGS = {"PROJECT_ROOT": "/opt/suslik", "VAULT_HOST_DIR": "/srv/bot/vault", "DATA_DIR": "/srv/bot/data"}
PROJECT = "bot"
_VAR = re.compile(r"\$\{([A-Z_][A-Z0-9_]*)(?::?([-?])([^${}]*))?\}")      # an innermost ${...}


# ── jobs, memory, the key ────────────────────────────────────────────────────────────────
def test_the_jobs_keep_their_names_times_and_runners():
    made = jobs.load()
    imp, graph = made["whatsapp-import"], made["whatsapp-graph"]
    assert (imp.module, imp.run, imp.cwd, imp.cron) == \
        ("whatsapp", [["scripts/whatsapp-daily.sh"]], ".", ["30 16 * * *"])
    assert (imp.timeout, imp.jitter) == (jobs.parse_span("4h"), jobs.parse_span("5m"))
    assert (imp.catch_up, imp.on_failure, imp.runner, imp.systemd) == (True, "notify", "scheduler", "whatsapp-import")
    assert (graph.module, graph.run, graph.cwd, graph.cron) == \
        ("whatsapp", [["./whatsapp-graph-incremental.sh"]], ".", ["15 1,5,17,21 * * *"])
    assert (graph.timeout, graph.jitter, graph.on_failure) == (None, 0, "health")
    assert (graph.catch_up, graph.runner, graph.systemd) == (True, "host", "whatsapp-graph")


def test_whatsapp_job_lists_by_runner():
    made = jobs.load()
    mine = {"whatsapp-import", "whatsapp-graph"}
    assert mine & set(jobs.active(made, {"whatsapp"})) == {"whatsapp-import"}
    assert mine & set(jobs.active(made, {"whatsapp"}, runner="host")) == {"whatsapp-graph"}
    assert not mine & set(jobs.active(made, set())) and not mine & set(jobs.active(made, set(), runner="host"))


def test_whatsapp_source_settings():
    mine = sources.static_spec()["whatsapp"]
    assert mine["backup"] == {"job": "whatsapp-import"}
    assert mine["memory"] == {"job": "whatsapp-graph", "lock": ".whatsapp-graph.lock", "prefixes": ("wa_", "wachat_"),
                              "state": ("whatsapp-feeder-state.json",), "since": True, "priority": True}


def test_scoped_whatsapp_key_names():
    lines = {k: f"{k}=invented" for k in ("WHATSAPP_DECRYPTION_KEY", "WHATSAPP_DECRYPTION_KEY_12025550143",
                                          "WHATSAPP_DECRYPTION_KEY_X", "OPENAI_API_KEY")}
    table = init.scopes()
    got = {scope: [line.split("=")[0] for line in init.scoped(lines, scope, True, table)] for scope in table}
    assert got.pop("whatsapp") == ["WHATSAPP_DECRYPTION_KEY", "WHATSAPP_DECRYPTION_KEY_12025550143"]
    assert [k for keys in got.values() for k in keys if k.startswith("WHATSAPP_")] == []


# ── the backup ───────────────────────────────────────────────────────────────────────────
def _lists(wa, tmp_path):
    values = {**instance_settings.parse((ROOT / "tests/fixtures/instance.env").read_text(encoding="utf-8")),
              **SETTINGS, "WHATSAPP_DATA_DIR": wa, "STACK_LAYOUT": "hardened", "HOME": "/home/example"}
    return b.lists(values, "/home/example", cr.catalogue(cr.Roots(custom_root=None)), str(tmp_path))


def _covered(path, trees):
    return any(path == t or path.startswith(t.rstrip("/") + "/") for t in trees)


@pytest.mark.parametrize("wa, backed_up", [(INSIDE, True), (OUTSIDE, False)])
def test_whatsapp_backup_sources_and_excludes(wa, backed_up, tmp_path):
    """Checks path lists only. Excludes aren't applied as patterns, and no backup runs."""
    lists = _lists(wa, tmp_path)
    assert _covered(wa, lists["sources"]) is backed_up
    assert sorted(x for x in lists["excludes"] if x.startswith(wa)) == \
        [f"{wa}/backups/*/Media", f"{wa}/backups/*/thumbnails"]
    for kept in ("tokens", "whatsapp-messages.jsonl", "backups/12025550143-decrypted/Databases/msgstore.db"):
        assert not _covered(f"{wa}/{kept}", lists["excludes"]), kept


# ── compose bind mounts and env files ──────────────────
def _filled(text, env):
    """`text` filled from `env`, innermost first (${A:-${B}/x})."""
    def one(m):
        return env.get(m.group(1)) or (m.group(3) if m.group(2) == "-" else "") or ""
    while True:
        done = _VAR.sub(one, text)
        if done == text:
            return done
        text = done


def _services():
    return yaml.safe_load((ROOT / "stack/compose.yml").read_text(encoding="utf-8"))["services"]


def _binds(service, wa):
    """[(source, target, mode)] modelled from a service's short-form volumes."""
    env = {**SETTINGS, "WHATSAPP_DATA_DIR": wa}
    out = []
    for volume in service.get("volumes") or []:
        assert isinstance(volume, str), "a long-form volume: this test doesn't read those"
        source, target, *mode = _filled(volume, env).split(":")
        if source.startswith("."):
            source = f"{SETTINGS['PROJECT_ROOT']}/{source[1:].lstrip('/')}".rstrip("/")
        elif not source.startswith("/"):
            source = f"{PROJECT}_{source}"                  # a named volume
        out.append((source, target, mode[0] if mode else "rw"))
    return out


def _sees(wa):
    """{service: "rw" or "ro"} of every service with a bind that holds `wa`, is it, or is inside it."""
    out = {}
    for name, service in _services().items():
        modes = [mode for source, _, mode in _binds(service, wa) if _covered(wa, [source]) or _covered(source, [wa])]
        if modes:
            out[name] = "rw" if "rw" in modes else "ro"
    return out


def test_compose_binds_overlapping_the_data_paths():
    """Only bind mounts in the standard stack's compose file."""
    assert _sees(INSIDE) == {"whatsapp-importer": "rw", "media-upload": "rw", "scheduler": "rw",
                             "suslik-connect": "rw", "docker-proxy": "ro", "backup": "ro"}
    assert _sees(OUTSIDE) == {"whatsapp-importer": "rw", "media-upload": "rw"}


def test_whatsapp_env_file_entries():
    def files(service):
        raw = service.get("env_file") or []
        return [e["path"] if isinstance(e, dict) else e for e in ([raw] if isinstance(raw, (str, dict)) else raw)]
    assert [n for n, s in _services().items() if any(f.endswith("/secrets/whatsapp.env") for f in files(s))] == \
        ["whatsapp-importer"]


# ── proxy rules on modelled requests ────────────────────────────────────────────────────
def _create(name, wa):
    """A partial request for `name`, modelled on its compose entry."""
    service = _services()[name]
    return {"Labels": {"com.docker.compose.project": PROJECT, "com.docker.compose.service": name},
            "HostConfig": {"SecurityOpt": list(service["security_opt"]), "CapDrop": list(service["cap_drop"]),
                           "NetworkMode": f"{PROJECT}_{list(service['networks'])[0]}",
                           "Binds": [":".join(bind) for bind in _binds(service, wa)]}}


def _refusal(name, wa, seal=None, entries=True):
    store = {"name": "history", "at": {"setting": "WHATSAPP_DATA_DIR", "default": "data:whatsapp"}, "path": wa}
    if seal:
        store["seal"] = seal
    entry = {"id": "whatsapp", "place": "catalog", "keys": [], "exports": [], "service": None, "stores": [store]}
    policy = proxy.Policy(PROJECT, list(SETTINGS.values()), realpath=lambda p: p,
                          connectors_root=f"{SETTINGS['DATA_DIR']}/home/.local/state/suslik/connectors",
                          extensions=lambda: [entry] if entries else None)
    return policy.create_ok(_create(name, wa))


# the services whose partial modelled requests are checked against the proxy's rules below
THROUGH_PROXY = ["whatsapp-importer", "media-upload", "backup", "scheduler", "suslik-connect"]


@pytest.mark.parametrize("name", THROUGH_PROXY)
def test_modelled_requests_with_no_live_seal(name):
    for seal in (None, "at-rest"):
        assert _refusal(name, INSIDE, seal) == "", seal
    assert _refusal(name, INSIDE, entries=False) == ""


@pytest.mark.parametrize("name", THROUGH_PROXY)
def test_modelled_requests_with_a_live_seal(name):
    assert _refusal(name, INSIDE, "live").startswith("a live store of whatsapp is bound only into its own containers")


@pytest.mark.parametrize("name", ["whatsapp-importer", "media-upload"])
def test_bind_path_outside_the_given_roots(name):
    assert _refusal(name, OUTSIDE).startswith("bind mount outside the installation's directories")


def test_memory_follows_the_import_and_never_reads_notes_it_rewrites():
    """The graph's daily run comes after the import (16:30 + its jitter), and no pass runs from WA_GRAPH_STOP_AT
    until WA_GRAPH_RESUME_AT, a window around the import. Owner: the phone uploads its backup
    early afternoon, so an import at 13:00 always read the day before's."""
    made = jobs.load()
    imp, graph = made["whatsapp-import"], made["whatsapp-graph"]
    (line,) = imp.cron
    minute, hour = (int(x) for x in line.split()[:2])
    start = hour * 60 + minute
    end = start + imp.jitter // 60
    assert start >= 15 * 60                                      # after an early-afternoon upload
    fires = sorted(h * 60 + m for c in graph.cron for h in jobs.parse_cron(c).hours for m in jobs.parse_cron(c).minutes)
    first_after = min((f for f in fires if f > end), default=None)
    assert first_after is not None and first_after - end >= 30   # the notes are written by then
    assert not [f for f in fires if start - 60 <= f <= end]      # no run starts around the import
    sh = (ROOT / "whatsapp-graph-incremental.sh").read_text(encoding="utf-8")
    stop = re.search(r'STOP_AT="\$\{WA_GRAPH_STOP_AT:-(\d+):(\d+)\}"', sh)
    resume = re.search(r'RESUME_AT="\$\{WA_GRAPH_RESUME_AT:-(\d+):(\d+)\}"', sh)
    stop, resume = (int(m[1]) * 60 + int(m[2]) for m in (stop, resume))
    assert stop < start and resume == first_after


def test_meta_passes_each_backup_as_a_separate_option(tmp_path):
    import subprocess
    sh = (ROOT / "whatsapp-graph-incremental.sh").read_text()
    script = sh[sh.index("stores=()"):sh.index("  --people-db")].replace(
        "nice -n 19 python3 graphiti-feeder/whatsapp_feeder.py", "printf '%s\\n'")
    backups = [tmp_path / "backups" / f"phone {i}-decrypted/Databases/msgstore.db" for i in range(2)]
    for db in backups:
        db.parent.mkdir(parents=True)
        db.touch()
    args = subprocess.check_output(["bash", "-c", 'WA_DATA=$1; META=meta; ' + script, "bash", str(tmp_path)], text=True)
    assert args.splitlines() == ["--write-meta", "meta", "--msgstore", str(backups[0]), "--msgstore", str(backups[1])]
