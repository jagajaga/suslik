# SPDX-License-Identifier: AGPL-3.0-only
"""The connector registry: the catalog, the owner's own connectors and the proposals waiting for his approval
(docs/superpowers/specs/2026-11-27-connectors-design.md §5, §9, §10, §11), for the connector service
(scripts/connector.py) and the apps behind it.

Three kinds of thing live here, each from definitions and never from code:

  the catalog     connectors/catalog/*/connector.json, in the checkout: what everyone has. `order` (a number in
                  the definition, lower first) says where the apps list it; one without a number follows those
                  with one, by id. scripts/connectors_more.py's CATALOG is a view over this.
  his own         MYBOT_STATE_DIR/connectors/<id>/definition.json (+ transform.py), `my-` ids, activated by an
                  approval. Nothing here runs a definition: scripts/connectors_run.py does, in its sandbox.
  proposals       MYBOT_STATE_DIR/connectors/.proposals/<id>.json (mode 600): definition and transform text, who
                  proposed it and when. Seven days, then gone; at most five open; at most twenty connectors of his
                  own. A proposal for a connector that already has one open is that proposal, changed: its
                  digest moves, so an approval of what he read before is stale.

The summary the apps show before an approval is built here from the definition's structure (counts, intervals,
hosts), never from text the assistant wrote beyond the title. An approval carries the digest of what he read; it
is refused if the proposal changed since. The secret a connector needs is typed by the owner into the approval
and sealed in the connector vault; the assistant never sees it.

`registry.json` (MYBOT_STATE_DIR/connectors/registry.json) lists every connector that can feed memory, for the
feeder, the sources page and the memory import: [{id, title, on, memory_on, namespace, source, kind}]. It is
rewritten whenever state changes and on every scheduler tick.

Memory on/off for a connector is the sources settings' (scripts/sources.py, source `cx-<id>`; Garmin keeps
`garmin`), default off: this module reads and writes it through the same settings.json the Memory page uses.

Stdlib only (plus what connectors_run imports)."""
from __future__ import annotations

import contextlib
import dataclasses
import datetime as dt
import json
import os
import re
import secrets
import shutil
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.append(str(ROOT))                 # appended: the repository never shadows the stdlib
sys.path.insert(0, str(Path(__file__).resolve().parent))

import check_vocabularies  # noqa: E402  (the same guard the tree is held to: a proposed script is scanned by it)
import connectors_run as orch  # noqa: E402
from connectors.engine import definition, out as engine_out  # noqa: E402

PROPOSAL_DAYS = 7
MAX_PROPOSALS = 5
MAX_CUSTOM = 20
DEFINITION_MAX = 64 * 1024
TRANSFORM_MAX = 16 * 1024
SECRET_MAX = 4096
RUN_WAIT_S = 30                                  # how long a delete waits for a run that is under way
ORDER_LAST = 1_000_000                          # a catalog connector without an `order`
PROPOSAL_RE = re.compile(r"^p[a-f0-9]{16}$")
HOST_RE = re.compile(r"^[a-z0-9.-]{1,253}$")
GARMIN = orch.GARMIN
ON = "on"
REGISTRY = "registry.json"
BRIEF = "brief.json"                    # beside it in _registry: {id: {at, line}} of the catalog connectors' brief lines
PUBLIC_DIR = "_registry"                 # connectors/_registry/registry.json: a copy for readers that may not see sealed/
PROPOSALS = ".proposals"


class Refused(Exception):
    """Answered as {error, code, ...extra} with `status` (the connector service's own Refused has the same shape)."""

    def __init__(self, status: int, code: str, message: str, **extra):
        super().__init__(message)
        self.status, self.code, self.extra = status, code, extra


class Stale(Refused):
    """The proposal changed after the owner read it (or is no longer the one he approved)."""

    def __init__(self, message: str = "This proposal changed after you read it: open it again."):
        super().__init__(409, "stale", message)


def _unknown(what: str = "No such connector") -> Refused:
    return Refused(404, "unknown", what)


# ── how the sources settings keep memory on/off ──────────────────────────────────────────────────
class Sources:
    """The memory switch and the removal request of a source, as scripts/sources.py's settings.json and requests/
    keep them (the Suslik server writes the same files). A connector's memory is off until the owner turns it on:
    unlike the fixed sources, a missing entry here means off."""

    def __init__(self, directory: str | os.PathLike | None = None, settings=None):
        self._dir = Path(directory) if directory else None
        self._settings_of = settings               # the instance's settings, when the caller has them (a callable)

    def _sources(self):
        scripts = str(Path(__file__).resolve().parent)
        if scripts not in sys.path:
            sys.path.insert(0, scripts)
        import sources
        return sources

    def dir(self) -> Path:
        return self._dir or self._sources().sources_dir(self._settings_of() if self._settings_of else None)

    def _settings(self) -> dict:
        try:
            raw = json.loads((self.dir() / "settings.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        given = raw.get("sources") if isinstance(raw, dict) else None
        return given if isinstance(given, dict) else {}

    def memory_on(self, source: str) -> bool:
        """A connector's source (cx-<id>, and Garmin's fixed `garmin`) is off until the owner turns it on (spec §8:
        fetching is not importing); the fixed sources of the Memory page keep their default (sources.py clean())."""
        entry = self._settings().get(source)
        if not source.startswith("cx-") and source != GARMIN:
            return self._sources().clean(source, entry)["memory"]
        return isinstance(entry, dict) and entry.get("memory") is True

    def set_memory(self, source: str, on: bool, by: str) -> None:
        mod = self._sources()
        d = self.dir()
        with mod._locked(d / ".settings.lock"):
            try:
                raw = json.loads((d / "settings.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                raw = {}
            raw = raw if isinstance(raw, dict) else {}
            given = raw["sources"] = raw.get("sources") if isinstance(raw.get("sources"), dict) else {}
            entry = given.get(source) if isinstance(given.get(source), dict) else {}
            entry["memory"] = bool(on)
            given[source] = entry
            raw.update(at=int(time.time()), by=by[:80])
            mod._save_json(d / "settings.json", raw)

    def request_remove(self, source: str, by: str, namespaces: list[str] | None = None, state: list[str] | None = None) -> str:
        """Queue the removal of a source from memory (what the Memory page's Remove does); returns the request's id.
        For a connector that is being deleted the registry no longer lists its source, so the request carries what
        the removal needs: the namespace to empty and the feeder's state file to put aside (scripts/sources.py
        deleted_connector() accepts exactly those of the id)."""
        mod = self._sources()
        d = self.dir()
        rid, now = secrets.token_hex(12), int(time.time())
        extra = {**({"namespaces": list(namespaces)} if namespaces else {}), **({"state": list(state)} if state else {})}
        mod._save_json(d / "requests" / f"{rid}.json", {"id": rid, "source": source, "action": "remove", "at": now,
                                                        "by": by[:80], **extra})
        mod._save_json(d / "results" / f"{rid}.json", {"id": rid, "source": source, "action": "remove", "state": "queued",
                                                       "message": "", "at": now})
        return rid


# ── the pieces of a definition, in words ─────────────────────────────────────────────────────────
def host_of(url: str) -> str:
    return url.split("://", 1)[-1].split("/", 1)[0].split("?", 1)[0].split(":", 1)[0].lower()


def every_words(minutes: int) -> str:
    """A schedule in words: Every 30 minutes, Every hour, Every 6 hours, Every day, Every 7 days."""
    if minutes % (24 * 60) == 0:
        n, unit = minutes // (24 * 60), "day"
    elif minutes % 60 == 0:
        n, unit = minutes // 60, "hour"
    else:
        n, unit = minutes, "minute"
    return f"Every {unit}" if n == 1 else f"Every {n} {unit}s"


def _once(lines: list[str]) -> list[str]:
    return list(dict.fromkeys(lines))


def summary(defn: dict, transform: str | None = None) -> dict:
    """What the approval sheet says, from the definition alone (spec §5.3): one line per fetch (the host it reads), every
    domain, the shortest schedule, one line per kind of thing stored, what it needs from the owner (a token says which
    hosts it is sent to) and the script's length. The title is the only text of the author's own that is used; the blurb is not."""
    title = defn.get("title", "")
    fetches = _once([f"Reads from {host_of(f['url'])}" for f in defn.get("fetch", [])])
    hosts = sorted({host_of(f["url"]) for f in defn.get("fetch", [])} or defn.get("domains", []))
    stores = ["Each item becomes a memory episode" for _ in defn.get("episodes", [])]
    stores += [f"A {f['every']}ly summary" for f in defn.get("facts", [])]
    needs = []
    for a in defn.get("auth", []):
        if a["kind"] == "token":
            needs.append({"kind": "token", "label": f"Your {title} token (sent to {', '.join(hosts)})"})
        elif a["kind"] in ("oauth2", "form"):
            needs.append({"kind": a["kind"], "label": f"Your {title} sign-in"})
    minutes = orch.shortest_every_minutes(defn) if ("fetch" in defn or "adapter" in defn) else 0
    lines = len(transform.splitlines()) if transform else None
    return {"fetches": fetches, "domains": sorted(defn.get("domains", [])), "every": every_words(minutes) if minutes else "",
            "stores": _once(stores), "needs": needs, "script": {"lines": lines} if lines is not None else None}


def auth_view(defn: dict) -> list[dict]:
    """`auth[]` as the apps read it: the way in, its label, a token's one field, and the steps to follow."""
    out = []
    for a in defn.get("auth", []):
        e = {"kind": a["kind"], "label": a.get("label") or ""}
        if a["kind"] == "token":
            f = a["field"]
            e["field"] = {"name": "token", "label": f["label"], "pattern": f.get("pattern", ""),
                          "placeholder": f.get("placeholder", ""), "hint": f.get("hint", "")}
        if a.get("steps"):
            e["steps"] = list(a["steps"])
        out.append(e)
    return out


def wildcard_reasons(defn: dict, psl=None) -> list[str]:
    """Why a wildcard domain of a custom definition is refused: `*.co.uk` or `*.github.io` would let it reach every
    site under a public suffix. Read from the host's public suffix list, the same reader cx-egress's vault matching
    uses (selfadmin/domains.py); with no list installed every wildcard is refused (fail closed). `psl` is for tests.
    The gateway's twin refuses only a wildcard over a single label; this is the authority for the rest."""
    wild = [(i, d) for i, d in enumerate(defn.get("domains", [])) if isinstance(d, str) and d.startswith("*.")]
    if not wild:
        return []
    if psl is None:
        from selfadmin import domains as site_domains
        try:
            psl = site_domains.suffixes()
        except site_domains.Refused:
            return [f"domains[{i}] is a wildcard, and this host cannot tell which names are public suffixes, so "
                    "wildcards are not accepted: name the host." for i, _ in wild]
    out = []
    for i, d in wild:
        rest = d[2:].lower()
        if psl.public_suffix(rest) == rest:
            out.append(f"domains[{i}] is {d}, a wildcard over a public suffix, which covers sites that are not "
                       "the connector's: name the site, such as *.example.com.")
    return out


def namespace_of(defn: dict) -> str:
    group = (defn.get("memory") or {}).get("group")
    return group if isinstance(group, str) and group else "cx_" + defn["id"].replace("-", "_")


def source_of(cid: str) -> str:
    """The memory source of a connector: cx-<id>; Garmin's was there before the framework and keeps `garmin`."""
    return cid if cid == GARMIN else f"cx-{cid}"


def _iso_epoch(text) -> int | None:
    try:
        d = dt.datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return int((d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)).timestamp())


_warned: set[str] = set()


def catalog_specs(catalog_dir: str | os.PathLike) -> list[dict]:
    """The catalog's definitions, checked, in the order the apps list them. A file that is refused is left out."""
    found = []
    try:
        names = sorted(os.listdir(catalog_dir))
    except OSError:
        return []
    for name in names:
        try:
            text = Path(catalog_dir, name, "connector.json").read_text(encoding="utf-8")
            defn = definition.load(text, custom=False)
        except (OSError, ValueError, definition.Invalid) as e:
            if name not in _warned:
                _warned.add(name)
                print(f"connectors: catalog/{name} is refused and left out ({str(e)[:160]})", file=sys.stderr)
            continue
        if defn["id"] == name:
            found.append(defn)
    return sorted(found, key=lambda d: (d.get("order", ORDER_LAST), d["id"]))


def catalog_view(catalog_dir: str | os.PathLike) -> list[dict]:
    """The catalog as connectors_more.CATALOG has always been: {id, title, kind form|keys, multiple, blurb, reads,
    steps, keys?, link?}. A definition's `kind` mcp and fetch are both forms (they take what the owner types)."""
    out = []
    for d in catalog_specs(catalog_dir):
        steps = d.get("steps") or next((a["steps"] for a in d.get("auth", []) if a.get("steps")), [])
        c = {"id": d["id"], "title": d["title"], "kind": "keys" if d.get("kind") == "keys" else "form",
             "multiple": bool(d.get("multiple", False)), "blurb": d["blurb"], "reads": d.get("reads", ""), "steps": list(steps)}
        if d.get("keys"):
            c["keys"] = list(d["keys"])
        if d.get("link"):
            c["link"] = dict(d["link"])
        out.append(c)
    return out


def orchestrator(root: str, catalog_dir: str, key: str | None = None) -> "orch.Env":
    """The orchestrator's Env for a state directory: its Docker, vault and paths, from the environment the stack gives
    this service, with `root` and `catalog_dir` (and the vault key, when given) as the caller keeps them."""
    paths = dataclasses.replace(orch.Paths.from_env(), root=str(root), catalog=str(catalog_dir), **({"key": key} if key else {}))
    return orch.Env(paths)


# ── the registry ─────────────────────────────────────────────────────────────────────────────────
class Registry:
    """`root` is MYBOT_STATE_DIR/connectors; `catalog_dir` the checkout's connectors/catalog. Every effect outside
    them is injected so tests need no Docker: `env` (the orchestrator's Docker, vault and paths), `sources` (the
    memory switches), `launch(cid)` (the first run after an approval), `cleaner(cid)` (empties a connector's
    sandbox-owned directories)."""

    def __init__(self, root: str, catalog_dir: str, *, env: "orch.Env | None" = None, sources: Sources | None = None,
                 launch=None, cleaner=None, episodes=None, clock=time.time):
        self.root = str(root)
        self.catalog_dir = str(catalog_dir)
        self._env = env
        self.sources = sources or Sources()
        self.launch = launch or self._launch
        self.cleaner = cleaner or self._clean_in_sandbox
        self.episodes = episodes or (lambda source: 0)     # what is in memory: the feeder's count, when there is one
        self.clock = clock
        self.lock = threading.RLock()

    @property
    def env(self) -> "orch.Env":
        if self._env is None:
            self._env = orchestrator(self.root, self.catalog_dir)
        return self._env

    # -- what there is
    def base(self, cid: str) -> str:
        return os.path.join(self.root, orch.check_id(cid))

    def catalog(self) -> list[dict]:
        return catalog_specs(self.catalog_dir)

    def custom(self) -> list[dict]:
        out = []
        try:
            names = sorted(os.listdir(self.root))
        except OSError:
            return out
        for name in names:
            if not name.startswith(definition.CUSTOM_PREFIX) or not orch.ID_RE.fullmatch(name):
                continue
            try:
                text, _ = self._installed_text(name)
                defn = definition.load(text, custom=True)
            except (OSError, ValueError, definition.Invalid):
                continue
            if defn["id"] == name:
                out.append(defn)
        return out

    def find(self, cid: str) -> tuple[dict, bool]:
        """(definition, is_custom) of an installed or catalog connector, else Refused 404."""
        if not isinstance(cid, str) or not orch.ID_RE.fullmatch(cid):
            raise _unknown()
        custom = cid.startswith(definition.CUSTOM_PREFIX)
        for d in self.custom() if custom else self.catalog():
            if d["id"] == cid:
                return d, custom
        raise _unknown()

    def _installed_text(self, cid: str) -> tuple[str, str | None]:
        """The text of the definition that is installed (a custom connector's files, the catalog's file) and its script."""
        if cid.startswith(definition.CUSTOM_PREFIX):
            base = self.base(cid)
            text = Path(base, "definition.json").read_text(encoding="utf-8")
            try:
                script = Path(base, "transform.py").read_text(encoding="utf-8")
            except OSError:
                script = None
            return text, script
        return Path(self.catalog_dir, cid, "connector.json").read_text(encoding="utf-8"), None

    def digest_of(self, cid: str) -> str:
        text, script = self._installed_text(cid)
        return definition.digest(text, script)

    # -- state of one connector
    def is_on(self, cid: str) -> bool:
        return os.path.isfile(os.path.join(self.base(cid), ON))

    def _sealed(self, cid: str, name: str) -> bool:
        return os.path.isfile(os.path.join(self.base(cid), "sealed", f"{name}.bin"))

    def signed_in(self, cid: str, defn: dict) -> bool:
        for a in defn.get("auth", []):
            kind = a["kind"]
            if kind == "none":
                return True
            if kind == "token" and self._sealed(cid, "token"):
                return True
            if kind == "oauth2" and (self._sealed(cid, "access_token") or self._sealed(cid, "refresh_token")):
                return True
            if kind == "form" and all(self._sealed(cid, f["name"]) for f in a["fields"]):
                return True
        return False

    def needs_signin(self, cid: str) -> bool:
        st = orch.read_status(os.path.join(self.base(cid), "out", "status.json")) or {}
        return str(st.get("result", "")).startswith("needs_signin") or orch.signin_blocked(self.base(cid))

    def _hosts(self, cid: str) -> list[str]:
        try:
            with open(os.path.join(self.base(cid), "out", "status.json"), "rb") as f:
                hosts = json.loads(f.read(65536)).get("hosts")
        except (OSError, ValueError, AttributeError):
            return []
        return sorted(h for h in hosts if isinstance(h, str) and HOST_RE.match(h))[:5] if isinstance(hosts, dict) else []

    def last_run(self, cid: str) -> dict | None:
        """{at, ok, message} of the last run the orchestrator vouched for, else None."""
        st = orch.read_status(os.path.join(self.base(cid), "out", "status.json"))
        at = _iso_epoch(st.get("at")) if st else None
        if st is None or at is None:
            return None
        result = str(st.get("result", ""))
        ok = result == "ok"
        if ok:
            n, hosts = st.get("requests", 0), self._hosts(cid)
            message = f"{n} request{'' if n == 1 else 's'}" + (f" to {', '.join(hosts)}" if hosts else "")
        else:
            message = result.split(": ", 1)[-1][:200]
        return {"at": at, "ok": ok, "message": message}

    def memory(self, cid: str) -> dict:
        st = orch.read_status(os.path.join(self.base(cid), "out", "status.json")) or {}
        source = source_of(cid)
        return {"on": self.sources.memory_on(source), "episodes": max(0, int(self.episodes(source) or 0)),
                "ready": st.get("ready", 0)}

    def extras(self, cid: str) -> dict:
        """The fields of spec §10 for one connector: source, auth, on, memory, lastRun, needsSignin, summary (and the
        digest of what is installed: connector.on carries it, for the catalog's as well as his own). The connectors that run elsewhere (kind mcp, keys) have only
        source, auth (none) and no sign-in to repeat."""
        defn, custom = self.find(cid)
        e = {"source": "custom" if custom else "catalog", "auth": auth_view(defn), "needsSignin": False,
             "lastRun": None, "memory": None}
        if defn.get("kind", "fetch") != "fetch":
            return e
        text, script = self._installed_text(cid)
        marker = self.is_on(cid)
        e.update(on=marker, memory=self.memory(cid), lastRun=self.last_run(cid), needsSignin=self.needs_signin(cid),
                 summary=summary(defn, script), digest=definition.digest(text, script))
        return e

    def _entry(self, defn: dict, custom: bool, have: dict[str, str]) -> dict:
        """A connector that fetches, whole, as `more.connectors[]` has it."""
        cid = defn["id"]
        x = self.extras(cid)
        signed = self.signed_in(cid, defn)
        state, detail = "off", "Not connected"
        if signed and x["needsSignin"]:
            state, detail = "failed", f"{defn['title']} signed you out: sign in again."
        elif signed and not x["on"]:
            state, detail = "off", "Turned off"
        elif signed and x["lastRun"] and not x["lastRun"]["ok"]:
            state, detail = "failed", x["lastRun"]["message"] or "The last fetch failed"
        elif signed:
            state, detail = "connected", "Running" if custom else "Connected"
        keys = []
        if not signed:
            for a in defn["auth"]:
                if a["kind"] == "oauth2":
                    for role, name in (("id", a["clientKeys"]["id"]), ("secret", a["clientKeys"]["secret"])):
                        if not have.get(name):
                            keys.append({"key": name, "label": f"{defn['title']} client {role}"})
        link = defn.get("link")
        steps = defn.get("steps") or next((a["steps"] for a in defn["auth"] if a.get("steps")), [])
        entry = {"id": cid, "title": defn["title"], "blurb": defn["blurb"], "reads": defn.get("reads", ""), "kind": "form",
                 "state": state, "detail": detail, "accounts": [], "multiple": bool(defn.get("multiple", False)), "fields": [],
                 "steps": list(steps), "link": dict(link) if link else None, "needsKeys": keys}
        entry.update(x)
        return entry

    def view(self, have: dict[str, str] | None = None) -> dict:
        """What `more` of the apps' connections answer gains: {connectors, proposals}. `connectors` holds the catalog's
        connectors that fetch and the owner's own, whole; the catalog's others are the service's own (Slack, keys) and
        take `extras(id)`. `have` is what secrets.env holds (names only matter)."""
        have = have or {}
        entries = [self._entry(d, False, have) for d in self.catalog() if d.get("kind", "fetch") == "fetch"]
        entries += [self._entry(d, True, have) for d in self.custom()]
        return {"connectors": entries, "proposals": self.proposals()}

    # -- registry.json
    def entries(self) -> list[dict]:
        out = []
        for d in [d for d in self.catalog() if d.get("kind", "fetch") == "fetch"] + self.custom():
            cid = d["id"]
            out.append({"id": cid, "title": d["title"], "on": self.is_on(cid), "memory_on": self.sources.memory_on(source_of(cid)),
                        "namespace": namespace_of(d), "source": source_of(cid),
                        "kind": "custom" if cid.startswith(definition.CUSTOM_PREFIX) else "catalog"})
        return out

    def write_registry_json(self) -> None:
        """Atomically, for the feeder, the sources page and the memory import (spec §8)."""
        os.makedirs(self.root, mode=0o700, exist_ok=True)
        entries = self.entries()
        engine_out.write_json(Path(self.root) / REGISTRY, entries)
        # The same list alone in a directory of its own: graph-tools reads it and must not see sealed/ beside it.
        pub = Path(self.root) / PUBLIC_DIR
        os.makedirs(pub, mode=0o755, exist_ok=True)
        os.chmod(pub, 0o755)
        engine_out.write_json(pub / REGISTRY, entries)
        engine_out.write_json(pub / BRIEF, self.brief_lines(entries))

    def brief_lines(self, entries: list[dict]) -> dict:
        """{id: {at, line}} of the memory-on catalog connectors' out/brief.json, for the morning brief (proactive/brief.py).
        A custom connector's line never goes here: the brief is the owner's own words about his own day, and a
        connector the assistant drafted does not get to write into it."""
        lines = {}
        for e in entries:
            if e["kind"] != "catalog" or not e["memory_on"]:
                continue
            got = engine_out.read_json(Path(self.root) / e["id"] / "out" / "brief.json", {})
            if isinstance(got, dict) and isinstance(got.get("at"), str) and isinstance(got.get("line"), str):
                lines[e["id"]] = {"at": got["at"], "line": got["line"]}
        return lines

    def refresh(self) -> None:
        try:
            self.write_registry_json()
        except OSError as e:
            # Not silent: a registry.json that stays stale means the feeder and the apps work from old state.
            print(f"connectors: registry.json was not written ({e.__class__.__name__}: {e.strerror or e})", file=sys.stderr)

    # -- proposals
    def _pdir(self) -> str:
        return os.path.join(self.root, PROPOSALS)

    def _write_private(self, path: str, data: str) -> None:
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        tmp = f"{path}.{secrets.token_hex(4)}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)

    def _raw_proposals(self) -> list[dict]:
        """Every open proposal, newest first; one past seven days, or that cannot be read, is removed."""
        out, now = [], self.clock()
        try:
            names = sorted(os.listdir(self._pdir()))
        except OSError:
            return out
        for name in names:
            path = os.path.join(self._pdir(), name)
            if not name.endswith(".json") or not PROPOSAL_RE.match(name[:-5]):
                continue
            try:
                p = json.loads(Path(path).read_text(encoding="utf-8"))
                ok = isinstance(p, dict) and p.get("id") == name[:-5] and now - p["at"] < PROPOSAL_DAYS * 86400
            except (OSError, ValueError, KeyError, TypeError):
                ok = False
            if ok:
                out.append(p)
            else:
                with contextlib.suppress(OSError):
                    os.unlink(path)
        return sorted(out, key=lambda p: -p["at"])

    def _check_text(self, defn_text, transform) -> dict:
        if not isinstance(defn_text, str) or not defn_text.strip():
            raise Refused(400, "bad_request", "The proposal has no definition.")
        if len(defn_text.encode("utf-8")) > DEFINITION_MAX:
            raise Refused(413, "too_large", f"The definition is over {DEFINITION_MAX // 1024} KB.")
        if transform is not None and not isinstance(transform, str):
            raise Refused(400, "bad_request", "The script is text.")
        if transform is not None and len(transform.encode("utf-8")) > TRANSFORM_MAX:
            raise Refused(413, "too_large", f"The script is over {TRANSFORM_MAX // 1024} KB.")
        try:
            defn = definition.load(defn_text, custom=True)
        except definition.Invalid as e:
            raise Refused(422, "invalid", "The definition is not accepted: " + " ".join(e.reasons[:3]), reasons=e.reasons) from None
        reasons = wildcard_reasons(defn)
        if defn.get("transform") and not transform:
            reasons.append("transform is true, but no script came with the definition.")
        if transform and not defn.get("transform"):
            reasons.append("A script came with the definition, which does not say transform: true.")
        if transform:
            try:
                compile(transform, "transform.py", "exec")
            except (SyntaxError, ValueError) as e:
                reasons.append(f"The script is not valid Python ({e.__class__.__name__}).")
        if transform and not reasons:
            # The no-vocabularies rule holds for what the assistant writes too: a script with a list of words, a
            # keyword table or a pattern of alternatives is refused with the guard's own finding.
            reasons += [str(f) for f in check_vocabularies.scan_python("transform.py", transform)]
        if reasons:
            raise Refused(422, "invalid", "The definition is not accepted: " + " ".join(reasons), reasons=reasons)
        return defn

    def propose(self, defn_text: str, transform: str | None, by: str) -> dict:
        """Validate and keep a proposal; {id, digest}. Nothing is stored when it is refused."""
        transform = transform or None
        defn = self._check_text(defn_text, transform)
        cid = defn["id"]
        with self.lock:
            installed = {d["id"] for d in self.custom()}
            if cid not in installed and len(installed) >= MAX_CUSTOM:
                raise Refused(409, "busy", f"Up to {MAX_CUSTOM} connectors of your own: delete one first.")
            open_ = self._raw_proposals()
            mine = next((p for p in open_ if p["connector"] == cid), None)
            if mine is None and len(open_) >= MAX_PROPOSALS:
                raise Refused(409, "busy", f"{MAX_PROPOSALS} proposals are waiting already: answer one first.")
            pid = mine["id"] if mine else "p" + secrets.token_hex(8)
            digest = definition.digest(defn_text, transform)
            self._write_private(os.path.join(self._pdir(), f"{pid}.json"), json.dumps(
                {"id": pid, "connector": cid, "definition": defn_text, "transform": transform, "by": str(by)[:80],
                 "at": int(self.clock()), "digest": digest}, ensure_ascii=False))
            return {"id": pid, "digest": digest}

    def proposals(self) -> list[dict]:
        """`more.proposals[]`: {id, title, state new|update, at}."""
        with self.lock:
            installed = {d["id"] for d in self.custom()}
            out = []
            for p in self._raw_proposals():
                try:
                    title = definition.load(p["definition"], custom=True)["title"]
                except (ValueError, definition.Invalid, KeyError):
                    continue
                out.append({"id": p["id"], "title": title, "state": "update" if p["connector"] in installed else "new", "at": p["at"]})
            return out

    def _get(self, pid: str) -> dict:
        if not isinstance(pid, str) or not PROPOSAL_RE.match(pid):
            raise _unknown("This proposal was approved, rejected or has expired.")
        for p in self._raw_proposals():
            if p["id"] == pid:
                return p
        raise _unknown("This proposal was approved, rejected or has expired.")

    def proposal(self, pid: str) -> dict:
        """The detail the approval sheet reads: {id, digest, title, summary, definition, transform}."""
        with self.lock:
            p = self._get(pid)
            try:
                defn = definition.load(p["definition"], custom=True)
            except (ValueError, definition.Invalid):
                raise _unknown("This proposal was approved, rejected or has expired.") from None
            return {"id": p["id"], "digest": p["digest"], "title": defn["title"], "summary": summary(defn, p.get("transform")),
                    "definition": json.loads(p["definition"]), "transform": p.get("transform")}

    def reject(self, pid: str) -> None:
        with self.lock:
            self._get(pid)
            with contextlib.suppress(OSError):
                os.unlink(os.path.join(self._pdir(), f"{pid}.json"))

    def connector_of(self, pid: str) -> str:
        with self.lock:
            return self._get(pid)["connector"]

    def approve(self, pid: str, digest: str, secret: str | None = None) -> None:
        """Activate a proposal: Stale unless `digest` is the digest of what is proposed now. Writes the files, seals
        the secret, marks it on (memory stays off), forgets the proposal and starts a first run without waiting.
        What the owner pasted is checked against the definition's pattern before the lock is taken."""
        with self.lock:
            p = self._get(pid)
        if not isinstance(digest, str) or digest != p["digest"]:
            raise Stale()
        defn = self._check_text(p["definition"], p.get("transform"))
        if definition.digest(p["definition"], p.get("transform")) != p["digest"]:
            raise Stale()                           # the file was edited under us: not what anyone read
        cid = defn["id"]
        token = next((a for a in defn["auth"] if a["kind"] == "token"), None)
        value = None
        if token is not None:
            if secret is not None and not isinstance(secret, str):
                raise Refused(400, "bad_value", f"{token['field']['label']}: paste the token.")
            value = (secret or "").strip()
            if value:
                self._check_token(token, value)
        with self.lock:
            if self._get(pid) != p:
                raise Stale()                       # changed while the token was being checked
            known = os.path.isdir(self.base(cid))
            if token is not None and not value and not self._sealed(cid, "token"):
                raise Refused(400, "needs_secret", f"{defn['title']} needs its token: paste it on the approval sheet.")
            base = orch.prepare(cid, self.env.paths)
            engine_out.write_text(Path(base) / "definition.json", p["definition"])
            if p.get("transform"):
                engine_out.write_text(Path(base) / "transform.py", p["transform"])
            else:
                with contextlib.suppress(OSError):
                    os.unlink(os.path.join(base, "transform.py"))
            if value:
                self.env.get_vault().seal(cid, "token", value.encode("utf-8"))
            elif token is None and self._sealed(cid, "token"):
                self.env.get_vault().forget(cid, "token")        # an update that no longer takes a token drops the old one
            self._enable(cid)
            if not known:
                self.sources.set_memory(source_of(cid), False, "connector.approve")
            with contextlib.suppress(OSError):
                os.unlink(os.path.join(self._pdir(), f"{pid}.json"))
            self.refresh()
        self.launch(cid)

    @staticmethod
    def _check_token(auth: dict, value: str) -> None:
        field = auth["field"]
        if len(value) > SECRET_MAX or not re.fullmatch(r"[\x21-\x7e]+", value):
            raise Refused(400, "bad_value", f"{field['label']}: one line of printable characters, no spaces.")
        pattern = field.get("pattern")
        if pattern and not re.search(pattern, value):
            raise Refused(400, "bad_value", f"{field['label']}: {field.get('hint') or 'that is not in the form it has'}")

    def _enable(self, cid: str) -> None:
        fd = os.open(os.path.join(self.base(cid), ON), os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        os.close(fd)

    def _launch(self, cid: str) -> None:
        """The first run, in the background: the owner's answer does not wait for a sandbox."""
        def go() -> None:
            try:
                orch.run(cid, reason="approve", env=self.env, wait=True)
            except Exception as e:                                  # noqa: BLE001 - the class only
                print(f"connectors: {cid}: first run failed with {e.__class__.__name__}", file=sys.stderr)
            self.refresh()
        threading.Thread(target=go, daemon=True).start()

    # -- on, off, memory, delete
    def _fetching(self, cid: str) -> tuple[dict, bool]:
        defn, custom = self.find(cid)
        if defn.get("kind", "fetch") != "fetch":
            raise Refused(400, "bad_request", f"{defn['title']} runs elsewhere: it has no switch here.")
        return defn, custom

    def set_on(self, cid: str, on: bool, digest: str | None = None) -> None:
        """Off takes power away and needs nothing. On needs the digest of the installed definition: the signed
        `connector.on` carries it, so a definition changed since he read it is not switched on by that signature."""
        self._fetching(cid)
        if not isinstance(on, bool):
            raise Refused(400, "bad_request", "on is true or false.")
        with self.lock:
            if on:
                if digest != self.digest_of(cid):
                    raise Stale("This connector changed since you read it: open it again.")
                if not os.path.isdir(self.base(cid)):
                    orch.prepare(cid, self.env.paths)
                self._enable(cid)
            else:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(os.path.join(self.base(cid), ON))
            self.refresh()
        if on:
            self.launch(cid)

    def set_memory(self, cid: str, on: bool, by: str = "app") -> None:
        self._fetching(cid)
        if not isinstance(on, bool):
            raise Refused(400, "bad_request", "memory is true or false.")
        self.sources.set_memory(source_of(cid), on, by)
        self.refresh()

    def delete(self, cid: str, data: str) -> None:
        """Remove one of his own connectors: its files (including what the sandbox made, as its user), its sealed
        secrets and, when `data` is "forget", what it put into memory (the Memory page's removal, queued)."""
        if data not in ("keep", "forget"):
            raise Refused(400, "bad_request", 'data is "keep" or "forget".')
        defn, custom = self.find(cid)
        if not custom:
            raise Refused(400, "bad_request", "A catalog connector is disconnected, not deleted.")
        # The run lock first (a run can hold it for minutes), the registry lock only for the short work after it.
        try:
            with orch.flocked(os.path.join(self.root, ".run.lock"), wait=True, timeout=RUN_WAIT_S):
                with self.lock:
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(os.path.join(self.base(cid), ON))    # nothing starts it again; kept if a run holds on
                    self._remove_files(cid)
                    if data == "forget":
                        self.sources.request_remove(source_of(cid), "connector.delete", [namespace_of(defn)],
                                                    [f"connectors-feeder-state-{cid}.json"])
                    self.refresh()
        except orch.Busy:
            raise Refused(409, "busy", "It is running right now: try again in a minute.") from None

    def _remove_files(self, cid: str) -> None:
        base = self.base(cid)
        with contextlib.suppress(Exception):
            self.env.get_vault().forget(cid)
        try:
            self.cleaner(cid)
        except Exception as e:                                      # noqa: BLE001 - the class only
            print(f"connectors: {cid}: cleanup container failed with {e.__class__.__name__}", file=sys.stderr)
        shutil.rmtree(base, ignore_errors=True)
        if os.path.lexists(base):
            raise Refused(500, "connector_error", "Some of its files could not be removed: try again.")

    def _clean_in_sandbox(self, cid: str) -> None:
        """What the sandbox wrote under state/ and out/ belongs to nobody we are: a tiny container, built like a run's
        (same limits and network, only this connector's state and out, read-write) empties them as that user."""
        base = self.base(cid)
        if not any(os.path.isdir(os.path.join(base, d)) and os.listdir(os.path.join(base, d)) for d in ("state", "out")):
            return
        paths = self.env.paths
        body = orch.spec(cid, {"domains": []}, 0, paths)
        body["Cmd"] = ["sh", "-c", "rm -rf /state/* /state/.[!.]* /out/* /out/.[!.]*"]
        body["HostConfig"]["Binds"] = [f"{base}/state:/state:rw", f"{base}/out:/out:rw"]
        body["Env"] = ["HOME=/tmp"]
        body["Labels"] = {**body["Labels"], orch.CLEANUP_LABEL: cid}     # a run's leftovers never include it
        docker = self.env.get_docker()
        name = f"cx-clean-{cid}-{int(self.clock() * 1000)}"
        container = docker.create(name, body)
        try:
            docker.run_to_end(container, b"", time.monotonic() + 60)
        finally:
            with contextlib.suppress(OSError, RuntimeError):
                docker.remove(container)

    # -- signing in
    def set_token(self, cid: str, value) -> None:
        """A pasted token for a catalog connector that takes one (Oura's personal token): checked against its field's
        pattern, sealed, the connector switched on, a first run started."""
        defn, custom = self.find(cid)
        auth = next((a for a in defn.get("auth", []) if a["kind"] == "token"), None)
        if auth is None or custom:
            raise Refused(400, "bad_request", f"{defn['title']} does not take a token.")
        if not isinstance(value, str) or not value.strip():
            raise Refused(400, "bad_value", f"{auth['field']['label']}: paste it.")
        value = value.strip()
        self._check_token(auth, value)
        with self.lock:
            orch.prepare(cid, self.env.paths)
            self.env.get_vault().seal(cid, "token", value.encode("utf-8"))
            self._enable(cid)
            with contextlib.suppress(OSError):
                os.unlink(os.path.join(self.base(cid), orch.BLOCK))
            self.refresh()
        self.launch(cid)

    def oauth_start(self, cid: str, device: str, redirect: str) -> str:
        self.find(cid)
        try:
            return orch.oauth_start(cid, device, redirect, env=self.env)
        except orch.OAuthError as e:
            raise Refused(400, "oauth", e.sentence) from None
        except ValueError:
            raise _unknown() from None

    def oauth_finish(self, state: str, code: str, device: str | None = None) -> str:
        try:
            cid = orch.oauth_finish(state, code, device_id=device, env=self.env)
        except orch.OAuthError as e:
            raise Refused(400, "oauth", e.sentence) from None
        with self.lock:
            self._enable(cid)
            self.refresh()
        self.launch(cid)
        return cid

    def disconnect(self, cid: str) -> None:
        """Sign out of a catalog connector that fetches: its sealed secrets go and it stops (its fetched data stays)."""
        defn, custom = self._fetching(cid)
        if custom:
            raise Refused(400, "bad_request", "Your own connectors are deleted, not disconnected.")
        with self.lock:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(os.path.join(self.base(cid), ON))
            with contextlib.suppress(Exception):
                self.env.get_vault().forget(cid)
            self.refresh()
