#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""The owner invariant, G11 (docs: the one extension standard, §10 G11, §11.2 step 7, §11.5, D49): for anyone
already running Suslik a migration changes nothing. Everything on stays on, nothing is re-imported, nothing asks
for a sign-in again.

    extension_invariant.py snapshot > before.json      what the installation looks like now, as JSON
    extension_invariant.py compare before.json         the differences since, one sentence each; exit 1 on any

Exit 2 means inconclusive: something it checks could not be read (the installation's instance.env, or MODULES in it,
sealed secrets with a vault key that does not open, a feeder state directory that cannot be listed, a watermark file
that cannot be read); a sentence on stderr says what. That is never a pass. The installation's settings are
MYBOT_INSTANCE_ENV, else <MYBOT_ROOT>/config/instance.env, and its rule files MYBOT_RULES_DIR, else
<MYBOT_ROOT>/config/rules, whichever checkout the code runs from; a backup plan with a problem is inconclusive too. snapshot warns (on
stderr, exit 0) about an extension that reads as off while a credential of its own opens: an owner may keep a sign-in
of a service he turned off, so it is not a failure, but it is worth a look before the snapshot is a baseline.

Around a deploy: `snapshot` runs before it, from the checkout that is deployed now (the old revision, so the snapshot
is what the old code shows), and `compare` runs after it, from the new revision once it is deployed (what the new
code shows). Both read the same installation. Read-only: every file is opened O_RDONLY, nothing is written, no run is
started. Run both as the installation's user (the vault key opens only for its owner), with the environment the
installation's services have (MYBOT_ROOT, MYBOT_STATE_DIR, DATA_DIR, SUSLIK_SOURCES_DIR or the instance's layout,
CX_VAULT_KEY, CX_SECRETS_ENV). The feeder's watermark files live in the feeder state volume: CX_FEEDER_STATE_DIR
names its directory (by default the Docker volume's, which needs read access to it). A feeder pass between the two
would change a watermark, so run both while the feeders are idle.

The snapshot is computed by the code paths production uses, never by a copy of them: what is on comes from the
registry (scripts/connectors_registry.py, read without seeding) and from MODULES, memory and namespaces from the
sources settings (scripts/sources.py), states from the registry's view, jobs from the manifest and the generated
ones (scripts/jobs.py), directories from the descriptions' locations (connectors_run.Paths.place), credentials by
opening them (the connector vault) or reading them (plain files), never by keeping or printing a value. A store
in the vault (`vault:<folder>`) is left out of the data directories: its place is the vault's own store's.

Each part is one collector in COLLECTORS: a name, the function that reads it, and how compare counts a change
(`kept`: whatever was there is the same; `same`: also nothing new; `no_new`: nothing that was not there;
`still_opens`: what opened still opens). A migration that keeps something new adds one collector here; none is per
service: each reads the descriptions and the sources.
"""
from __future__ import annotations

import contextlib
import dataclasses
import fnmatch
import hashlib
import json
import os
import stat
import sys
from typing import Callable, NamedTuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import backup  # noqa: E402
import connectors_more  # noqa: E402
import connectors_registry as cr  # noqa: E402
import extension_api  # noqa: E402
import jobs as manifest_module  # noqa: E402
import memory_import  # noqa: E402
import sources  # noqa: E402
from connector_vault import Vault, VaultError  # noqa: E402
from connectors.engine import definition  # noqa: E402

orch = cr.orch
CONNECTOR_STATE = "connectors-feeder-state-*.json"   # one per connector (sources.spec() names those the registry lists)
SESSION = "tokens"           # a password sign-in's saved session: <state>/<id>/tokens before the vault, then
                             # connectors/<id>/state/tokens (scripts/garmin_migrate.py moves it)
OLD_LOGIN = "credentials.json"   # the plain login of the old layout, until the move into the vault (connectors_run.old_login)
READ_MAX = 1 << 26
UNREAD = "unread"            # the snapshot's sentences about what could not be read (exit 2)


# ── the installation ─────────────────────────────────────────────────────────────────────────────
@dataclasses.dataclass(frozen=True)
class Env:
    """An installation (its environment) and the code it runs (descriptions and the job manifest)."""
    environ: dict
    catalog: str
    platform: str
    destinations: str
    manifest: str

    @classmethod
    def from_environ(cls, environ=None, *, catalog: str | None = None, platform: str | None = None,
                     destinations: str | None = None, manifest: str | None = None) -> "Env":
        return cls(environ=dict(os.environ if environ is None else environ),
                   catalog=catalog or cr.CATALOG_DIR, platform=platform or cr.PLATFORM_DIR,
                   destinations=destinations or cr.DESTINATIONS_DIR, manifest=manifest or manifest_module.MANIFEST)

    @property
    def checkout(self) -> str:
        return self.environ.get("MYBOT_ROOT") or ROOT

    @property
    def instance_env(self) -> str:
        """The installation's settings: MYBOT_INSTANCE_ENV, else <MYBOT_ROOT>/config/instance.env (also when this code
        runs from another checkout, which has an instance.env of its own)."""
        return self.environ.get("MYBOT_INSTANCE_ENV") or os.path.join(self.checkout, "config", "instance.env")

    @property
    def rules_dir(self) -> str:
        """The installation's rule files (the backup's additions, backup-extra.json, among them): MYBOT_RULES_DIR,
        else <MYBOT_ROOT>/config/rules, not the code's own."""
        return self.environ.get("MYBOT_RULES_DIR") or os.path.join(self.checkout, "config", "rules")

    def settings(self) -> dict[str, str]:
        """config/instance.env with the environment winning, as the sources code reads it."""
        with installed(self):
            return sources.instance()

    @property
    def state_dir(self) -> str:
        """MYBOT_STATE_DIR, found as the readers of registry.json find it."""
        with installed(self):
            return str(memory_import.registry_path(sources.instance()).parent.parent)

    @property
    def vault_key(self) -> str:
        return self.environ.get("CX_VAULT_KEY") or os.path.join(self.state_dir, "secrets", "connector-vault.key")

    def roots(self) -> "cr.Roots":
        return cr.Roots(catalog=self.catalog, platform=self.platform, destinations=self.destinations,
                        custom_root=os.path.join(self.state_dir, "connectors"))


@contextlib.contextmanager
def installed(env: Env):
    """The process environment is the installation's while production code reads it (the readers of registry.json,
    the sources directory and instance.env look there). Nothing outside this process changes."""
    saved = dict(os.environ)
    os.environ.clear()
    os.environ.update(env.environ)
    os.environ["MYBOT_INSTANCE_ENV"] = env.instance_env
    os.environ["MYBOT_RULES_DIR"] = env.rules_dir
    _reload_instance()
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)
        _reload_instance()


def _reload_instance() -> None:
    with contextlib.suppress(Exception):
        import instance_settings
        instance_settings.reload()


# ── reading, read-only ───────────────────────────────────────────────────────────────────────────
def _read(path: str, limit: int = READ_MAX) -> bytes | None:
    """A regular file's bytes (opened O_RDONLY, never through a link), or None when it cannot be read."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        chunks, left = [], limit
        while left > 0:
            got = os.read(fd, min(left, 1 << 20))
            if not got:
                break
            chunks.append(got)
            left -= len(got)
        return b"".join(chunks)
    except OSError:
        return None
    finally:
        os.close(fd)


def _readable(path: str) -> bool:
    """A plain credential file is there, readable and not empty (its value is not kept)."""
    data = _read(path, 1)
    return bool(data)


def _nonempty_dir(path: str) -> bool:
    try:
        return stat.S_ISDIR(os.lstat(path).st_mode) and bool(os.listdir(path))
    except OSError:
        return False


class Seen:
    """What the collectors share, each read once: the installation's settings, the catalogue, the registry (one
    that knows MODULES, asked without seeding, and one that does not, for its view), the paths and the vault."""

    def __init__(self, env: Env):
        self.env = env
        self.settings = sources.instance()
        self.state_dir = str(memory_import.registry_path(self.settings).parent.parent)
        self.root = os.path.join(self.state_dir, "connectors")
        self.cat = cr.catalogue(env.roots())
        given = self.settings.get("MODULES")
        self.modules = None if given is None else {m.strip() for m in given.split(",") if m.strip()}
        self.sources_dir = sources.sources_dir(self.settings)
        self.registry = cr.Registry(self.root, env.catalog, roots=env.roots(), sources=cr.Sources(self.sources_dir),
                                    modules=lambda: None if self.modules is None else set(self.modules), switch=None)
        self.unseeded = cr.Registry(self.root, env.catalog, roots=env.roots(), sources=cr.Sources(self.sources_dir),
                                    modules=None, switch=None)
        self.view = self.unseeded.registry_doc()
        names: set = set()
        for d in self.cat.extensions + self.cat.destinations:
            orch.location_settings(d, names)
        held = {k: env.environ[k] for k in names if k in env.environ}
        self.paths = dataclasses.replace(orch.Paths.from_env(env.environ), repo=env.checkout, catalog=env.catalog,
                                         root=self.root, environ=held, key=env.vault_key)
        self.spec = sources.spec(self.settings)
        self.unread: list[str] = []
        if _read(env.instance_env, 1) is None:
            why = "is a symlink, which is not followed" if os.path.islink(env.instance_env) else "cannot be read"
            self.unread.append(f"the installation's settings {env.instance_env} {why}; set MYBOT_INSTANCE_ENV to its "
                               "instance.env (the one its services read, in MYBOT_CONFIG_DIR when they set it), or "
                               "MYBOT_ROOT to the installation")
        elif self.modules is None:
            self.unread.append(f"the installation's settings {env.instance_env} have no MODULES, so what was on "
                               "before the extensions cannot be read")
        self._usable: dict | None = None
        self.usable_read = False

    def usable(self) -> dict[str, bool]:
        """Per extension, `on` as the API shows it (scripts/extension_api.py, with connectors_more's rows of the
        sign-ins it keeps): for a kind without an on-switch, whether it is usable (a key set, a sign-in held)."""
        if self._usable is None:
            try:
                more = connectors_more.More(_Conn(self), base=self.state_dir)
                more.registry = self.unseeded
                ctx = extension_api.Context(secrets=lambda: dict.fromkeys(self.secrets(), True),
                                            settings=lambda: self.settings, more=more, state_dir=self.state_dir)
                view = extension_api.ExtensionApi(self.unseeded, ctx).overview()["extensions"]
                self._usable = {e["id"]: e["on"] for e in view}
                self.usable_read = True
            except Exception as e:  # noqa: BLE001 - whatever stops the view, the snapshot is partial: said, exit 2
                where = getattr(e, "filename", None)   # the class and the path only: an error's text could hold a value
                self.unread.append("the extensions' usable on-state cannot be read "
                                   f"({e.__class__.__name__}{f': {where}' if where else ''})")
                self._usable = {}
        return self._usable

    def secrets(self) -> set[str]:
        """The names secrets.env has a value for (the values are not kept)."""
        return {k for k, v in orch.Env(self.paths).secrets_env().items() if v}

    def vault(self) -> Vault | None:
        """The connector vault; None when its key does not open (said once in `unread` when there are sealed
        secrets it would have to open)."""
        try:
            return Vault(self.paths.key, self.root)
        except VaultError as e:
            if self.sealed_any():
                self.unread.append(f"the sealed secrets cannot be checked: {e}")
            return None

    def sealed_any(self) -> bool:
        try:
            ids = os.listdir(self.root)
        except OSError:
            return False
        for cid in ids:
            with contextlib.suppress(OSError):
                if any(n.endswith(".bin") for n in os.listdir(os.path.join(self.root, cid, "sealed"))):
                    return True
        return False

    def feeder_state(self) -> str:
        project = self.settings.get("COMPOSE_PROJECT_NAME") or self.paths.project
        return self.env.environ.get("CX_FEEDER_STATE_DIR") or \
            f"/var/lib/docker/volumes/{project}_graphiti_feeder_state/_data"


class _Host:
    """What connectors_more reads of the connector service's host, read-only: the settings, the names secrets.env
    has a value for (never a value), and the checkout."""

    def __init__(self, seen: Seen):
        self.seen, self.root = seen, seen.env.checkout

    def settings(self) -> dict:
        return dict(self.seen.settings)

    def secrets(self) -> dict:
        return dict.fromkeys(self.seen.secrets(), True)


class _Conn:
    """The connector service as connectors_more.More reads it, without its effects (no module switch, no run)."""

    def __init__(self, seen: Seen):
        self.host = _Host(seen)

    @staticmethod
    def key_labels() -> dict:
        return {}

    @staticmethod
    def load_script(name: str, rel: str):
        import importlib.util
        spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod


# ── the collectors ───────────────────────────────────────────────────────────────────────────────
def extensions_on(seen: Seen) -> dict:
    """Every extension's on-state as the registry's first read gives it (one without an on-switch, a keys or token
    kind: whether it is usable, as the API shows it), and every module of MODULES: a module an extension took over
    (legacy.module) is on while all of those extensions are, any other while MODULES has it."""
    out, claimed = {}, {}
    for d in seen.cat.extensions:
        if extension_api.on_switch(d):
            on = seen.registry.ext_on(d["id"], seen.cat, seed=False)
        else:
            usable = seen.usable()
            on = usable.get(d["id"], False)
            if d["id"] not in usable and seen.usable_read:
                seen.unread.append(f"{d['id']} has no on-switch and the API's view does not list it, so whether it "
                                   "is in use cannot be read")
        out[d["id"]] = on
        module = (d.get("legacy") or {}).get("module")
        if module:
            claimed.setdefault(module, []).append(on)
    for module in sorted((seen.modules or set()) | set(claimed)):
        out[f"module:{module}"] = all(claimed[module]) if module in claimed else True
    return out


def memory(seen: Seen) -> dict:
    """Per memory source: on or paused (the Memory page's switch, defaults filled in)."""
    out = {sid: "on" if c["memory"] else "paused" for sid, c in sources.settings(seen.sources_dir).items()}
    for e in seen.view["extensions"]:
        m = e.get("memory")
        if m:
            out.setdefault(m["source"], "on" if m["on"] else "paused")
    return dict(sorted(out.items()))


def _needs_states() -> list[str]:
    """The row states that ask the owner for something ($defs.state of the schema: needs_*)."""
    schema = json.loads(_read(os.path.join(ROOT, "connectors", "schema.json")) or b"{}")
    return [s for s in schema["$defs"]["state"]["enum"] if s.startswith("needs_")]


def needs(seen: Seen) -> dict:
    """The extensions that ask the owner for something (a sign-in, a key) in the registry's view: its state, or, for
    one that is on, a key it names that secrets.env has no value for."""
    asks = _needs_states()
    have = seen.secrets()
    out = {}
    for e in seen.view["extensions"]:
        if e["state"] in asks:
            out[e["id"]] = e["state"]
        elif e["on"] and any(k not in have for k in e["keys"]):
            out[e["id"]] = next(s for s in asks if s.endswith("keys"))
    return out


def watermarks(seen: Seen) -> dict:
    """sha256 of every feeder watermark file the sources name (each source's memory.state, and every connector's)."""
    folder = seen.feeder_state()
    patterns = {p for spec in seen.spec.values() for p in (spec.get("memory") or {}).get("state", ())}
    patterns.add(CONNECTOR_STATE)
    try:
        names = sorted(os.listdir(folder))
    except OSError as e:
        seen.unread.append(f"the feeder state directory {folder} cannot be listed ({e.__class__.__name__}); "
                           "set CX_FEEDER_STATE_DIR to it")
        return {}
    out = {}
    for name in names:
        if any(fnmatch.fnmatchcase(name, p) for p in patterns):
            data = _read(os.path.join(folder, name))
            if data is None:
                seen.unread.append(f"the feeder watermark {name} cannot be read")
                continue
            out[name] = hashlib.sha256(data).hexdigest()
    return out


def namespaces(seen: Seen) -> dict:
    """Per memory source: its graph namespaces (exact) and prefixes (shown with *), as a removal would delete them."""
    out = {}
    for sid in seen.spec:
        prefixes, exact = sources.namespaces_of(sid, seen.settings)
        out[sid] = [p + "*" for p in prefixes] + list(exact)
    for e in seen.view["extensions"]:
        m = e.get("memory")
        if m and m["source"] not in out:
            out[m["source"]] = [p + "*" for p in m["prefixes"]] + list(m["namespaces"])
    return out


def job_list(seen: Seen) -> dict:
    """Every job there is (the manifest's and the generated ones): [schedule, timeout in seconds, systemd unit]."""
    every = manifest_module.load_all(seen.env.manifest, seen.cat, strict=False, refused=[])
    return {name: ["cron " + "; ".join(j.cron) if j.cron else f"every {j.every}s", j.timeout, j.systemd]
            for name, j in sorted(every.items())}


def data_dirs(seen: Seen) -> dict:
    """Every store's and every published store's directory, as its description's location resolves here: `state` is
    the extension's connectors/<id>/state; a vault folder is left out (it is inside the vault's own store)."""
    out = {}
    for d in seen.cat.extensions + seen.cat.destinations:
        for s in d.get("stores", []):
            at = s["at"]
            if isinstance(at, str) and at.startswith("vault:"):
                continue
            out[f"{d['id']}/{s['name']}"] = os.path.join(seen.root, d["id"], "state") if at == "state" \
                else seen.paths.place(at)
        for p in d.get("publish", []):
            out[f"{d['id']}/publish/{p['from']}"] = seen.paths.place(p["to"])
    return out


def _sealed_names(d: dict) -> list[str]:
    """The secrets a description's sign-in seals (connectors_registry.Registry.signed_in reads the same)."""
    names = []
    for a in d.get("auth", []):
        if a["kind"] == "token":
            names.append("token")
        elif a["kind"] == "oauth2":
            names += ["access_token", "refresh_token"]
        elif a["kind"] == "form":
            names += [f["name"] for f in a["fields"]]
    return list(dict.fromkeys(names))


def _opens(vault: Vault | None, cid: str, name: str) -> bool:
    if vault is None:
        return False
    try:
        return bool(vault.open(cid, name))
    except VaultError:
        return False


def credentials(seen: Seen) -> dict:
    """Whether each credential a run needs still opens for it: every secret a description's sign-in seals (opened
    with the vault key, or still in the old layout's plain login, until the move), a password sign-in's saved
    session, every account token file, and every secrets.env key a description names (present)."""
    vault, have, out = seen.vault(), seen.secrets(), {}
    for d in seen.cat.extensions:
        cid = d["id"]
        engine = orch.runs_in_engine(d) or d["place"] == "custom"
        old = os.path.join(seen.state_dir, cid)
        pending = bool(d.get("publish")) and connectors_more.has_form(d) and _readable(os.path.join(old, OLD_LOGIN))
        for name in _sealed_names(d) if engine else []:
            form = any(name in [f["name"] for f in a.get("fields", [])] for a in d.get("auth", []) if a["kind"] == "form")
            out[f"{cid}/{name}"] = _opens(vault, cid, name) or (form and pending)
        if engine and connectors_more.has_form(d):
            out[f"{cid}/session"] = _nonempty_dir(os.path.join(seen.root, cid, "state", SESSION)) or \
                _nonempty_dir(os.path.join(old, SESSION))
        if connectors_more.has_accounts({**d, "facets": definition.facets(cr.bare(d))}):
            try:
                files = sorted(os.listdir(old))
            except OSError:
                files = []
            for f in files:
                if f.endswith(".token"):
                    out[f"{cid}/{f}"] = _readable(os.path.join(old, f))
        keys = list(d.get("keys", []))
        for a in d.get("auth", []):
            keys += list((a.get("clientKeys") or {}).values())
            pattern = (a.get("tokens") or {}).get("key")
            if pattern:
                keys += sorted(k for k in have if fnmatch.fnmatchcase(k, pattern.replace("{LABEL}", "*")))
        for k in dict.fromkeys(keys):
            out[f"secrets.env/{k}"] = k in have
    return dict(sorted(out.items()))


def backup_lists(seen: Seen) -> dict:
    """What the nightly backup reads (scripts/backup.py's lists, as it computes them for this installation): every
    source, exclude, restore-test sample (its check), SQLite root and graph writer it waits for."""
    import instance_settings
    values = {**instance_settings.load(), **os.environ}
    values["HOME"] = os.environ.get("HOME") or os.path.expanduser("~")
    lists = backup.lists(values, values["HOME"], seen.cat, backup.rules_dir())
    out = {f"samples:{p}": kind for p, kind in lists.pop("samples")}
    seen.unread += [f"the backup plan cannot be trusted: {problem}" for problem in lists.pop("problems")]
    for key, values in lists.items():
        out.update({f"{key}:{p}": True for p in values})
    return out


def _stack_init():
    """scripts/stack-init.py of this checkout (the code that renders the scopes), loaded once."""
    global _STACK_INIT
    if _STACK_INIT is None:
        import importlib.util
        spec = importlib.util.spec_from_file_location("stack_init", os.path.join(ROOT, "scripts", "stack-init.py"))
        _STACK_INIT = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(_STACK_INIT)
    return _STACK_INIT


_STACK_INIT = None


def secret_scopes(seen: Seen) -> dict:
    """Which secret reaches which container (`<scope>/<KEY>`), as stack-init.py renders the scope files from this
    installation's .env and secrets.env and the descriptions (names only; a value is never kept)."""
    init = _stack_init()
    checkout = seen.env.checkout
    secrets_env = seen.env.environ.get("CX_SECRETS_ENV") or os.path.join(checkout, "secrets.env")
    lines = {**init.read_env_lines(os.path.join(checkout, ".env")), **init.read_env_lines(secrets_env)}
    google = (seen.settings.get("GATEWAY_GOOGLE_ACTIONS") or "off").lower() in ("on", "1", "true", "yes")
    return {f"{scope}/{key}": True for scope, keys in init.rendered_keys(lines, google, seen.cat).items() for key in keys}


# ── how a change is said ─────────────────────────────────────────────────────────────────────────
GONE = object()


def _onoff(v) -> str:
    return "on" if v is True else "off" if v is False else json.dumps(v)


def _text(v) -> str:
    return "nothing" if v is GONE else json.dumps(v)


def say_on(k, a, b) -> str:
    return f"{k} was {_onoff(a)} and is no longer listed" if b is GONE else f"{k} was {_onoff(a)} and is now {_onoff(b)}"


def say_memory(k, a, b) -> str:
    return f"the memory of {k} was {a} and is no longer listed" if b is GONE else f"the memory of {k} was {a} and is now {b}"


def say_needs(k, a, b) -> str:
    return f"{k} now asks for {b}" + ("" if a is GONE else f" (it was {a})")


def say_watermark(k, a, b) -> str:
    return f"the feeder watermark {k} is gone" if b is GONE else f"the feeder watermark {k} changed"


def say_namespaces(k, a, b) -> str:
    return f"the namespaces of {k} changed from {_text(a)} to {_text(b)}"


def say_job(k, a, b) -> str:
    if a is GONE:
        return f"the job {k} is new"
    if b is GONE:
        return f"the job {k} is gone"
    parts = [f"its {what} from {json.dumps(x)} to {json.dumps(y)}"
             for what, x, y in zip(("schedule", "timeout", "systemd unit"), a, b) if x != y]
    return f"the job {k} changed " + "; ".join(parts)


def say_dir(k, a, b) -> str:
    return f"the data directory of {k} moved from {_text(a)} to {_text(b)}"


def say_backup(k, a, b) -> str:
    what, _, path = k.partition(":")
    if b is GONE:
        return f"the backup's {what} {path or '(empty)'} is gone"
    if a is GONE:
        return f"the backup's {what} {path or '(empty)'} is new"
    return f"the backup's {what} {path or '(empty)'} changed from {_text(a)} to {_text(b)}"


def say_scope(k, a, b) -> str:
    scope, _, key = k.partition("/")
    return f"the secret {key} no longer reaches {scope}"


def say_credential(k, a, b) -> str:
    return f"{k} opened before and does not open now"


class Collector(NamedTuple):
    name: str
    collect: Callable[[Seen], dict]
    mode: str                       # kept | same | no_new | still_opens
    say: Callable[[str, object, object], str]


COLLECTORS: list[Collector] = [
    Collector("extensions_on", extensions_on, "kept", say_on),
    Collector("memory", memory, "kept", say_memory),
    Collector("needs", needs, "no_new", say_needs),
    Collector("watermarks", watermarks, "kept", say_watermark),
    Collector("namespaces", namespaces, "kept", say_namespaces),
    Collector("jobs", job_list, "same", say_job),
    Collector("data_dirs", data_dirs, "kept", say_dir),
    Collector("credentials", credentials, "still_opens", say_credential),
    Collector("backup", backup_lists, "same", say_backup),
    Collector("secret_scopes", secret_scopes, "kept", say_scope),
]


def snapshot(env: Env | dict | None = None) -> dict:
    """{collector: {key: value}} of the installation `env` describes (an Env, or an environment: the checkout's code)."""
    env = env if isinstance(env, Env) else Env.from_environ(env)
    with installed(env):
        seen = Seen(env)
        snap = {c.name: c.collect(seen) for c in COLLECTORS}
        snap[UNREAD] = list(dict.fromkeys(seen.unread))
        return json.loads(json.dumps(snap))


def off_but_signed_in(snap: dict) -> list[str]:
    """The extensions that read as off (or are not listed) while a credential of theirs opens: the owner may have
    turned one off and kept its sign-in, or the snapshot misread it; said, not failed."""
    on = snap.get("extensions_on", {})
    ids = sorted({k.partition("/")[0] for k, v in snap.get("credentials", {}).items()
                  if v is True and not k.startswith("secrets.env/")})
    return [f"{cid} reads as {'off' if cid in on else 'not listed'} while its credentials open"
            for cid in ids if on.get(cid) is not True]


def inconclusive(*snaps: dict) -> list[str]:
    """What the snapshots could not read: a comparison over them proves nothing."""
    return list(dict.fromkeys(line for snap in snaps for line in snap.get(UNREAD, [])))


def compare(before: dict, after: dict) -> list[str]:
    """What changed for the owner between two snapshots, one sentence each; [] when nothing did. A part the earlier
    snapshot does not have (taken by older code) is not compared."""
    out = []
    for c in COLLECTORS:
        if c.name not in before:
            continue
        a, b = before[c.name], after.get(c.name, {})
        if c.mode == "no_new":
            out += [c.say(k, a.get(k, GONE), v) for k, v in b.items() if a.get(k, GONE) != v]
            continue
        if c.mode == "still_opens":
            out += [c.say(k, True, b.get(k, GONE)) for k, v in a.items() if v is True and b.get(k) is not True]
            continue
        out += [c.say(k, v, b.get(k, GONE)) for k, v in a.items() if b.get(k, GONE) != v]
        if c.mode == "same":
            out += [c.say(k, GONE, v) for k, v in b.items() if k not in a]
    return out


def _inconclusive(lines: list[str]) -> int:
    for line in lines:
        print(f"extension_invariant: inconclusive: {line}", file=sys.stderr)
    return 2 if lines else 0


def main(argv: list[str]) -> int:
    if argv[:1] == ["snapshot"] and len(argv) == 1:
        snap = snapshot()
        print(json.dumps(snap, indent=1, sort_keys=True))
        for line in off_but_signed_in(snap):
            print(f"extension_invariant: warning: {line}", file=sys.stderr)
        return _inconclusive(inconclusive(snap)) or 0
    if argv[:1] == ["compare"] and len(argv) == 2:
        data = _read(argv[1])
        if data is None:
            print(f"extension_invariant: {argv[1]} cannot be read", file=sys.stderr)
            return 2
        before = json.loads(data)
        for name in [c.name for c in COLLECTORS if c.name not in before]:
            print(f"extension_invariant: {name} is not in {argv[1]} (an older snapshot); not compared", file=sys.stderr)
        after = snapshot()
        diff = compare(before, after)
        print("\n".join(diff) if diff else "no difference")
        return _inconclusive(inconclusive(before, after)) or (1 if diff else 0)
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
