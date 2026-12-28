# SPDX-License-Identifier: AGPL-3.0-only
"""The connector registry: the catalog, the owner's own connectors and the proposals waiting for his approval
(docs/modules/connectors.md), for the connector service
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

For the one extension standard (docs: the one extension standard, §3, §5) the registry loads four directories into
one catalogue: the catalog, the platform's own parts (connectors/platform/*, kind platform, always on), the backup
destinations (connectors/destinations/*) and his own. An extension is on when MYBOT_STATE_DIR/connectors/<id>/on
exists; one that still has a `legacy.module` takes its first on-state from MODULES, once (`.seeded` beside `on`), and
every later switch is written to MODULES as well (§5.3), so going back to older code finds MODULES as it was left.

`registry.json` (MYBOT_STATE_DIR/connectors/registry.json) is {"v": 2, "extensions": [...], "connectors": [...],
"health": [...]}:
per extension its place, on-state, facets, memory source, jobs, keys, exports, backup block, stores (each with the path
it resolves to here, which the docker proxy binds and nothing else, §8.1) and service {name, inbound}, and under
`connectors` the list every reader had before, unchanged: each connector that can feed memory, for the feeder, the
sources page and the memory import, [{id, title, on, memory_on, namespace, source, kind}]. Readers take a bare list as
that v1 list (a server whose connector service is older). `health`: the graph health catalog entries of the
described sources (extension_gen.health_catalog), for graph-tools' Data health. It is rewritten whenever state changes and on every
scheduler tick, and with it, when the registry is given one, the stack's state/extensions.compose.yml (the compose
fragments of the service extensions that are on, which scripts/stack includes).

Memory on/off for a connector is the sources settings' (scripts/sources.py, source `cx-<id>`, or the one its
description names), default off: this module reads and writes it through the same settings.json the Memory page uses.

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
from typing import Callable, NamedTuple

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.append(str(ROOT))                 # appended: the repository never shadows the stdlib
sys.path.insert(0, str(Path(__file__).resolve().parent))

try:
    import action_outcome  # noqa: E402  (the one shape of an action's queued/running/done/failed)
except ImportError:        # a tree mixed with older files (an update half done) lists as before; actions wait for it
    action_outcome = None
import addon_recipes  # noqa: E402  (reviewed code that runs an add-on instead of code of its own)
import addons  # noqa: E402  (the trusted side of the owner's add-ons)
import check_vocabularies  # noqa: E402  (the same guard the tree is held to: a proposed script is scanned by it)
import connectors_run as orch  # noqa: E402
import extension_gen  # noqa: E402
from connectors.engine import definition, out as engine_out  # noqa: E402

PROPOSAL_DAYS = 7
MAX_PROPOSALS = 5
MAX_CUSTOM = 20
DEFINITION_MAX = 64 * 1024
TRANSFORM_MAX = 16 * 1024
SECRET_MAX = 4096
PROOF_MAX_S = 45 * 60                            # a proof waits for a run, installs libraries and runs: past this it is not running
RUN_WAIT_S = 30                                  # how long a delete waits for a run that is under way
ORDER_LAST = 1_000_000                          # a catalog connector without an `order`
PROPOSAL_RE = re.compile(r"^p[a-f0-9]{16}$")
HOST_RE = re.compile(r"^[a-z0-9.-]{1,253}$")
ON = "on"
REGISTRY = "registry.json"
BRIEF = "brief.json"                    # beside it in _registry: {id: {at, line}} of the catalog connectors' brief lines
PUBLIC_DIR = "_registry"                 # connectors/_registry/registry.json: a copy for readers that may not see sealed/
PROPOSALS = ".proposals"
SEEDED = ".seeded"                      # beside `on`: the on-state was taken from MODULES once, and is the registry's now
REGISTRY_VERSION = 2
CONNECTORS_DIR = ROOT / "connectors"
CATALOG_DIR = str(CONNECTORS_DIR / "catalog")
PLATFORM_DIR = str(CONNECTORS_DIR / "platform")
DESTINATIONS_DIR = str(CONNECTORS_DIR / "destinations")
# What the apps say under one of the owner's own modules (owner_entries): why it has no switch there.
OWNER_READS = ("You installed this module yourself; Suslik doesn't ship it. You can restart it here, or ask the "
               "assistant to check it, update it or turn it off.")
RELOGIN_WAIT_S = 12 * 3600       # how long a module's failed sign-in waits for him (the LinkedIn example's BACKOFF_S)


class Refused(Exception):
    """Answered as {error, code, ...extra} with `status` (the connector service's own Refused has the same shape)."""

    def __init__(self, status: int, code: str, message: str, **extra):
        super().__init__(message)
        self.status, self.code, self.extra = status, code, extra


def no_proof(why: str, at: int) -> dict:
    """The proof of a proposal whose tests did not run to an end (connectors_run.proof gives the others)."""
    return dict(state="failed", tests=dict(passed=0, failed=0, names=[], failure=why), dryRun=dict(ok=False, why=""), at=at)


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
        """A connector's source (cx-<id>, or the one its description names) is off until the owner turns it on (spec §8:
        fetching is not importing); the fixed sources of the Memory page keep their default (sources.py clean())."""
        entry = self._settings().get(source)
        if not self._sources().is_connector(source):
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
    stores = ["Each item it fetches is kept in memory" for _ in defn.get("episodes", [])]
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


source_of = orch.source_of      # the description's `memory.source`, else cx-<id> (a source that was there before the framework keeps its name)


def _iso_epoch(text) -> int | None:
    try:
        d = dt.datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return int((d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)).timestamp())


_warned: set[str] = set()


@dataclasses.dataclass(frozen=True)
class Roots:
    """Where the four kinds of description are read. A directory that is None (or missing) holds none. `custom_root`
    is the registry's own root, MYBOT_STATE_DIR/connectors: his own connectors are its `my-` directories."""
    catalog: str | None = CATALOG_DIR
    platform: str | None = PLATFORM_DIR
    destinations: str | None = DESTINATIONS_DIR
    custom_root: str | None = None

    @classmethod
    def beside(cls, catalog_dir: str | os.PathLike, custom_root: str | os.PathLike | None) -> "Roots":
        """The platform and destination directories next to `catalog_dir`, as the checkout lays them out."""
        parent = os.path.dirname(os.path.abspath(catalog_dir))
        return cls(catalog=str(catalog_dir), platform=os.path.join(parent, "platform"),
                   destinations=os.path.join(parent, "destinations"),
                   custom_root=None if custom_root is None else str(custom_root))


def _sorted(found: list[dict]) -> list[dict]:
    return sorted(found, key=lambda d: (d.get("order", ORDER_LAST), d["id"]))


class Refusal(NamedTuple):
    """A description left out of the catalogue: where it was read (`place`, its directory `name`, the file `path`;
    None when there is no file to name) and why."""
    place: str
    name: str
    path: str | None
    reason: str


def _load_dir(directory: str | None, place: str, refused: list[str] | None = None,
              refusals: list[Refusal] | None = None, paths: dict | None = None) -> list[dict]:
    """The descriptions in `directory`/<id>/connector.json, checked for `place`, each with its `place`; one that is
    refused, or whose id is not its directory's name, is left out (said once, named in `refused` and in
    `refusals`). `paths` gets each kept entry's file, by the entry's identity."""
    refused = [] if refused is None else refused
    refusals = [] if refusals is None else refusals
    paths = {} if paths is None else paths
    found = []
    try:
        names = sorted(os.listdir(directory)) if directory else []
    except OSError:
        return []
    for name in names:
        label = f"{place}/{name}"
        base = Path(directory, name)
        try:
            text = (base / "connector.json").read_text(encoding="utf-8")
            defn = definition.load(text, custom=False, place=place, base_dir=base)
        except (OSError, ValueError, definition.Invalid) as e:
            refused.append(f"{label} is refused ({str(e)[:160]})")
            refusals.append(Refusal(place, name, str(base / "connector.json"), str(e)[:160]))
            if label not in _warned:
                _warned.add(label)
                print(f"connectors: {label} is refused and left out ({str(e)[:160]})", file=sys.stderr)
            continue
        if defn["id"] == name:
            found.append({**defn, "place": place})
            paths[id(found[-1])] = str(base / "connector.json")
        else:
            refused.append(f"{label} is refused (its id is {defn['id']})")
            refusals.append(Refusal(place, name, str(base / "connector.json"), f"its id is {defn['id']}"))
    return found


def _custom_text(root: str | os.PathLike, cid: str) -> tuple[str, str | None]:
    base = Path(root, cid)
    text = (base / "definition.json").read_text(encoding="utf-8")
    try:
        script = (base / "transform.py").read_text(encoding="utf-8")
    except OSError:
        script = None
    return text, script


def custom_specs(root: str | os.PathLike | None) -> list[dict]:
    """His own connectors: the `my-` directories of `root` whose definition.json is valid and names that id."""
    out = []
    try:
        names = sorted(os.listdir(root)) if root else []
    except OSError:
        return out
    for name in names:
        if not name.startswith(definition.CUSTOM_PREFIX) or not orch.ID_RE.fullmatch(name):
            continue
        try:
            text, _ = _custom_text(root, name)
            defn = definition.load(text, custom=True)
        except (OSError, ValueError, definition.Invalid):
            continue
        if defn["id"] == name:
            out.append(defn)
    return out


def bare(d: dict) -> dict:
    """A catalogue entry as the definition it was read from (without the `place` the catalogue adds)."""
    return {k: v for k, v in d.items() if k != "place"}


@dataclasses.dataclass
class Catalogue:
    """Every description, read once. `extensions`: the catalog's, the platform's and his own, sorted (order, id);
    `destinations`: where backups go, in the same order. Each entry is its definition plus `place`. `refused`: one
    line per description of the checkout's directories that was left out, and why; `refusals`: the same, each a
    Refusal (place, name, path, reason)."""
    extensions: list[dict]
    destinations: list[dict]
    refused: list[str] = dataclasses.field(default_factory=list)
    refusals: list[Refusal] = dataclasses.field(default_factory=list)

    @property
    def accounts(self) -> list[dict]:
        """The shared sign-ins (kind account), which the extensions using them name in `account`."""
        return [e for e in self.extensions if e.get("kind") == "account"]

    def get(self, cid: str) -> dict | None:
        return next((e for e in self.extensions + self.destinations if e["id"] == cid), None)

    def stores(self, cid: str) -> list[dict]:
        d = self.get(cid)
        return [dict(s) for s in d.get("stores", [])] if d else []

    def owner_of_path(self, path: str) -> str | None:
        """The extension whose `owns` holds `path` (a path in the checkout): an entry ending in / owns everything
        under it. The longest entry that holds it wins; None when no description owns it."""
        p = path.strip()
        while p.startswith("./"):
            p = p[2:]
        best, owner = -1, None
        for e in self.extensions:
            for own in e.get("owns", []):
                held = p == own or (own.endswith("/") and (p.startswith(own) or p == own[:-1]))
                if held and len(own) > best:
                    best, owner = len(own), e["id"]
        return owner


def _cloud_dir(catalog: str | os.PathLike | None) -> str | None:
    """connectors/cloud, beside the catalog's folder; None when it is not there."""
    path = os.path.join(os.path.dirname(str(catalog)), "cloud") if catalog else ""
    return path if os.path.isdir(path) and path != str(catalog) else None


def catalogue(roots: Roots) -> Catalogue:
    """The four directories, each read in its own place (definition.load's `place`). An id is one thing: one that
    is already taken (the platform's first, then the destinations', the catalog's and his own) is left out."""
    seen: set[str] = set()
    kept: dict[str, list[dict]] = {}
    refused: list[str] = []
    refusals: list[Refusal] = []
    paths: dict = {}
    custom = [{**d, "place": "custom"} for d in custom_specs(roots.custom_root)]
    for d in custom:
        paths[id(d)] = os.path.join(str(roots.custom_root), d["id"], "definition.json")
    for place, found in (("platform", _load_dir(roots.platform, "platform", refused, refusals, paths)),
                         ("destination", _load_dir(roots.destinations, "destination", refused, refusals, paths)),
                         ("catalog", _load_dir(roots.catalog, "catalog", refused, refusals, paths)),
                         # storage services signed in to through rclone: a folder of their own, because code from before
                         # them stops at a description without auth and keys while an update is half done
                         ("catalog", _load_dir(_cloud_dir(roots.catalog), "catalog", refused, refusals, paths)),
                         ("custom", custom)):
        for d in found:
            if d["id"] in seen:
                refused.append(f"{place}/{d['id']} is left out (another description has that id)")
                refusals.append(Refusal(place, d["id"], paths.get(id(d)), "another description has that id"))
                if f"{place}/{d['id']}" not in _warned:
                    _warned.add(f"{place}/{d['id']}")
                    print(f"connectors: {place}/{d['id']} is left out: another description has that id", file=sys.stderr)
                continue
            seen.add(d["id"])
            kept.setdefault(place, []).append(d)
    extensions = kept.get("catalog", []) + kept.get("platform", []) + kept.get("custom", [])
    return Catalogue(extensions=_sorted(extensions), destinations=_sorted(kept.get("destination", [])), refused=refused,
                     refusals=refusals)


def catalog_specs(catalog_dir: str | os.PathLike) -> list[dict]:
    """The catalog's definitions, checked, in the order the apps list them. A file that is refused is left out."""
    got = catalogue(Roots(catalog=str(catalog_dir), platform=None, destinations=None, custom_root=None))
    return [bare(e) for e in got.extensions if e["place"] == "catalog"]


# A connector the engine runs (its fetch or its adapter, in the sandbox): the ones `connectors[]` of registry.json,
# `more`'s entries, set_on and connectors_run.tick are about. An extension with only other facets runs elsewhere.
runs_in_engine = orch.runs_in_engine


def catalog_view(catalog_dir: str | os.PathLike) -> list[dict]:
    """The catalog as connectors_more.CATALOG has always been: {id, title, kind form|keys, multiple, blurb, reads,
    steps, facets, auth, keys?, link?}. Everything but kind keys is a form (it takes what the owner types)."""
    out = []
    for d in catalog_specs(catalog_dir):
        if d.get("rclone"):
            continue                    # scripts/cloud_signin.py signs it in: among the add-ons only
        steps = d.get("steps") or next((a["steps"] for a in d.get("auth", []) if a.get("steps")), [])
        c = {"id": d["id"], "title": d["title"], "kind": "keys" if d.get("kind") == "keys" else "form",
             "multiple": bool(d.get("multiple", False)), "blurb": d["blurb"], "reads": d.get("reads", ""), "steps": list(steps),
             "facets": definition.facets(d), "auth": [dict(a) for a in d.get("auth", [])]}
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
def fragments_file(environ, repo: str | os.PathLike | None) -> str | None:
    """Where scripts/stack reads the fragments to include: STATE_DIR/extensions.compose.yml, STATE_DIR found as
    scripts/stack finds it (the environment, else the instance's settings: MYBOT_INSTANCE_ENV, MYBOT_CONFIG_DIR or
    <checkout>/config/instance.env), default <checkout>/state. None when that directory does not exist (not a compose
    installation, or a process that does not see it): nothing is written then."""
    state = environ.get("STATE_DIR") or ""
    if not state:
        settings = environ.get("MYBOT_INSTANCE_ENV") or os.path.join(
            environ.get("MYBOT_CONFIG_DIR") or (os.path.join(str(repo), "config") if repo else ""), "instance.env")
        with contextlib.suppress(OSError):
            for line in Path(settings).read_text(encoding="utf-8").splitlines():
                key, eq, rest = line.partition("=")
                if eq and key.strip() == "STATE_DIR":
                    state = rest.strip().strip('"')
    state = state or (os.path.join(str(repo), "state") if repo else "")
    return os.path.join(state, extension_gen.FRAGMENTS) if state and os.path.isdir(state) else None


class Registry:
    """`root` is MYBOT_STATE_DIR/connectors; `catalog_dir` the checkout's connectors/catalog (the platform's parts and
    the destinations are read beside it unless `roots` says otherwise). Every effect outside them is injected so tests
    need no Docker: `env` (the orchestrator's Docker, vault and paths), `sources` (the memory switches), `launch(cid)`
    (the first run after an approval), `cleaner(cid)` (empties a connector's sandbox-owned directories), `modules()`
    (the installed MODULES, read to seed a legacy extension's on-state once; None: nothing is seeded, as in the
    scheduler, which does not know them; a reader that answers None does not know them either, as when instance.env
    has no MODULES, and the seeding waits) and `switch(module, on, done)` (the MODULES half of a switch, the connector
    service's; it may finish later, and calls done(ok) when it has; None: only the registry is written).
    `fragments_file`: where write_registry_json also writes the fragment list (fragments_file()); None: nowhere.
    `owner()`: the owner's own modules (scripts/owner_modules.py installed()) and `containers()` the state of their
    containers ({(module, container): (state, status)} as docker ps says them, None when it cannot be read), for
    owner_entries; without `owner` the apps' list has none."""

    def __init__(self, root: str, catalog_dir: str, *, env: "orch.Env | None" = None, sources: Sources | None = None,
                 launch=None, cleaner=None, episodes=None, clock=time.time, roots: Roots | None = None,
                 modules: "Callable[[], set[str] | None] | None" = None,
                 switch: "Callable[[str, bool, Callable[[bool], None]], None] | None" = None,
                 fragments_file: str | None = None, owner: "Callable[[], list[dict]] | None" = None,
                 containers: "Callable[[], dict | None] | None" = None, prover=None):
        self.root = Path(root)
        self.prover = prover or self._prove     # an add-on proposal's proof (tests, a trial), in the background
        self.owner = owner
        self.containers = containers or (lambda: None)
        self.fragments_file = fragments_file
        self.catalog_dir = str(catalog_dir)
        self.roots = roots or Roots.beside(catalog_dir, root)
        self.modules = modules
        self.switch = switch
        self._env = env
        self.sources = sources or Sources()
        self.launch = launch or self._launch
        self.cleaner = cleaner or self._clean_in_sandbox
        self.episodes = episodes or (lambda source: 0)     # what is in memory: the feeder's count, when there is one
        self.clock = clock
        self.started: dict[str, dict] = {}     # cid -> the outcome of the run this service started (approve, on, update)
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
        return custom_specs(self.root)

    def catalogue(self) -> Catalogue:
        return catalogue(self.roots)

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
            return _custom_text(self.root, orch.check_id(cid))
        return Path(self.catalog_dir, cid, "connector.json").read_text(encoding="utf-8"), None

    def digest_of(self, cid: str) -> str:
        text, script = self._installed_text(cid)
        return definition.digest(text, script, self._installed_files(cid, text))

    def _installed_files(self, cid: str, text: str) -> dict | None:
        """An add-on's files as its digest covers them (None for anything else)."""
        if not cid.startswith(definition.CUSTOM_PREFIX) or '"addon"' not in text:
            return None
        return addons.read_files(self.base(cid)) or None

    # -- state of one connector
    def is_on(self, cid: str) -> bool:
        return os.path.isfile(os.path.join(self.base(cid), ON))

    # -- on and off of any extension (the one extension standard, §5.3)
    def ext_on(self, cid: str, cat: Catalogue | None = None, *, seed: bool = True) -> bool:
        """Whether an extension is on: a platform part always is; any other, when root/<id>/on exists. The first
        read of one with a `legacy.module` (no root/<id>/.seeded yet) takes the on-state from MODULES and writes it
        down, so from then on the registry holds it and MODULES is not read again. Its memory is carried over as it
        is (D25, G11): a module the installation has keeps its memory whatever the description says, and a missing
        `memory.default` means carry; only for a module new to this installation does `default: off` switch the
        source's memory off (the validators refuse off beside legacy.module; this holds whatever is loaded). Without a
        modules reader, or when it does not know MODULES (None: an empty MODULES is not trusted to mean "off"),
        nothing is seeded and such an extension reads as its on file says for now (the connector service seeds it
        later). `seed=False` answers what the first read would, and writes nothing (the owner invariant's snapshot,
        scripts/extension_invariant.py)."""
        d = (cat or self.catalogue()).get(cid) if isinstance(cid, str) and orch.ID_RE.fullmatch(cid) else None
        if d is None or d["place"] == "destination":
            return False
        if d["place"] == "platform":
            return True
        module = (d.get("legacy") or {}).get("module")
        base = self.base(cid)
        if not module or self.modules is None:
            return self.is_on(cid)
        with self.lock:
            if os.path.isfile(os.path.join(base, SEEDED)):
                return self.is_on(cid)
            installed = self.modules()
            if installed is None:
                return self.is_on(cid)
            on = module in installed
            if seed:
                memory = d.get("memory") or {}
                # Cannot run for a loaded description: both validators refuse `default: off` beside legacy.module.
                # Kept as a defence, should a description ever reach here unchecked.
                if not on and memory.get("source") and memory.get("default") == "off":
                    self.sources.set_memory(memory["source"], False, by="registry")
                self._mark(cid, on)
            return on

    def _mark(self, cid: str, on: bool) -> None:
        """Write the on-state, then `.seeded`: a crash between the two seeds again, to the same answer."""
        base = self.base(cid)
        os.makedirs(base, mode=0o700, exist_ok=True)
        if on:
            self._enable(cid)
        else:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(os.path.join(base, ON))
        os.close(os.open(os.path.join(base, SEEDED), os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600))

    def set_ext_on(self, cid: str, on: bool) -> None:
        """Switch an extension on or off. While it has a `legacy.module` the change goes to MODULES too, first: the
        registry writes its own state only once that switch says it succeeded (done(True), which may come later, from
        the switch's own thread), so a switch refused or undone there changes nothing here. The platform's parts are
        always on; a connector the engine runs is switched by set_on, which checks the digest of what is installed."""
        d = self.catalogue().get(cid) if isinstance(cid, str) and orch.ID_RE.fullmatch(cid) else None
        if d is None or d["place"] == "destination":
            raise _unknown("No such extension")
        if not isinstance(on, bool):
            raise Refused(400, "bad_request", "on is true or false.")
        if d["place"] == "platform":
            raise Refused(400, "bad_request", f"{d['title']} is part of Suslik: it is always on.")
        if runs_in_engine(d) or d["place"] == "custom":
            raise Refused(400, "bad_request", f"{d['title']} is switched with the digest of what is installed.")
        module = (d.get("legacy") or {}).get("module")
        def done(ok: bool) -> None:
            if ok:
                with self.lock:
                    self._mark(cid, on)
                    self.refresh()
        if module and self.switch is not None:
            self.switch(module, on, done)
        else:
            done(True)

    def _sealed(self, cid: str, name: str) -> bool:
        return os.path.isfile(os.path.join(self.base(cid), "sealed", f"{name}.bin"))

    def signed_in(self, cid: str, defn: dict) -> bool:
        if addons.is_addon(defn) and not defn.get("auth"):
            return True                  # an add-on that takes no key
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
        out = {"at": at, "ok": ok, "message": message}
        if not hasattr(action_outcome, "run_end"):
            return out
        # what the run did: the new items it wrote (status.json `episodes`); a fetch that failed after some of them
        # were written is partial, not failed (connectors/engine/run.py writes what it got before it says why not)
        n = st.get("episodes")
        got = {"count": n, "unit": "item"} if isinstance(n, int) and not isinstance(n, bool) and n >= 0 else None
        why = message.rstrip(".") + "." if message else "It stopped with an error."
        if ok:
            end = action_outcome.run_end(at, ok=True, result=got)
        elif result.startswith("failed") and got and got["count"] > 0:
            end = action_outcome.run_end(at, ok=True, result=got, partial=why[0].upper() + why[1:])
            end["ok"] = False                   # as before for the apps already out: the run did not end well
        else:
            end = action_outcome.run_end(at, ok=False, reason=why[0].upper() + why[1:])
        return {**out, **{k: end[k] for k in ("state", "reason", "result")}}

    def memory(self, cid: str) -> dict:
        st = orch.read_status(os.path.join(self.base(cid), "out", "status.json")) or {}
        source = source_of(self.find(cid)[0])
        # `ready` is what waits to go in (docs/API.md). The engine's status.json `ready` is every note it knows
        # (seen.json), those already in memory included: the apps add it to `episodes`, so a connector all in memory
        # read "945 of 1,891 days imported". What waits is what it knows less what is in memory.
        episodes = max(0, int(self.episodes(source) or 0))
        known = st.get("ready", 0)
        known = known if isinstance(known, int) and not isinstance(known, bool) else 0
        return {"on": self.sources.memory_on(source), "episodes": episodes, "ready": max(0, known - episodes)}

    def extras(self, cid: str) -> dict:
        """The fields of spec §10 for one connector: source, auth, on, memory, lastRun, needsSignin, summary (and the
        digest of what is installed: connector.on carries it, for the catalog's as well as his own). The descriptions the engine does not run (tools, skill, other facets) have only
        source, auth (none) and no sign-in to repeat."""
        defn, custom = self.find(cid)
        e = {"source": "custom" if custom else "catalog", "auth": auth_view(defn) if runs_in_engine(defn) else [],
             "needsSignin": False,
             "lastRun": None, "memory": None}
        if addons.recipe_of(defn):
            text, _ = self._installed_text(cid)
            on = self.is_on(cid)
            view = addons.view(defn, self.base(cid), on=on)
            view.update(addon_recipes.view(addons.recipe_of(defn), cid) or {})
            e.update(on=on, digest=definition.digest(text, None), addon=view, summary=summary(defn, None))
            return e
        if not runs_in_engine(defn):
            return e
        text, script = self._installed_text(cid)
        marker = self.is_on(cid)
        e.update(on=marker, memory=self.memory(cid), lastRun=self.last_run(cid), needsSignin=self.needs_signin(cid),
                 summary=summary(defn, script), digest=definition.digest(text, script, self._installed_files(cid, text)),
                 started=self.started_run(cid))
        if addons.is_addon(defn):
            e.update(memory=None, addon=addons.view(defn, self.base(cid), on=marker))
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
            for a in defn.get("auth", []):
                if a["kind"] == "oauth2":
                    for role, name in (("id", a["clientKeys"]["id"]), ("secret", a["clientKeys"]["secret"])):
                        if not have.get(name):
                            keys.append({"key": name, "label": f"{defn['title']} client {role}"})
        link = defn.get("link")
        steps = defn.get("steps") or next((a["steps"] for a in defn.get("auth", []) if a.get("steps")), [])
        entry = {"id": cid, "title": defn["title"], "blurb": defn["blurb"], "reads": defn.get("reads", ""), "kind": "form",
                 "state": state, "detail": detail, "accounts": [], "multiple": bool(defn.get("multiple", False)), "fields": [],
                 "steps": list(steps), "link": dict(link) if link else None, "needsKeys": keys}
        entry.update(x)
        if addons.is_addon(defn):
            # an add-on's row says what it did last, or why it failed, in its own words (scripts/addons.py)
            entry["state"], entry["detail"] = addons.state_of(defn, self.base(cid), bool(x.get("on")))
            got = x.get("addon") if isinstance(x.get("addon"), dict) else {}
            if addons.recipe_of(defn) and isinstance(got.get("rowState"), str):     # the gateway keeps the known states
                # a recipe's runs are its own (the backup's): its row says what the recipe knows
                entry["state"], entry["detail"] = got.pop("rowState"), str(got.pop("rowDetail", ""))[:300]
            got.pop("rowState", None)
            got.pop("rowDetail", None)
            if not signed:
                entry["state"], entry["detail"] = "waiting", "It needs its key: open it to paste the key."
        return entry

    def view(self, have: dict[str, str] | None = None) -> dict:
        """What `more` of the apps' connections answer gains: {connectors, proposals}. `connectors` holds the catalog's
        connectors that fetch and the owner's own, whole; the catalog's others are the service's own (Slack, keys) and
        take `extras(id)`. `have` is what secrets.env holds (names only matter)."""
        have = have or {}
        entries = [self._entry(d, False, have) for d in self.catalog() if runs_in_engine(d)]
        entries += [self._entry(d, True, have) for d in self.custom()]
        entries += self.owner_entries({e["id"] for e in entries})
        return {"connectors": entries, "proposals": self.proposals()}

    # -- the owner's own modules (docs/modules/owner-modules.md), in the apps' list
    def owner_entries(self, taken: set[str] = frozenset()) -> list[dict]:
        """One row of `more.connectors[]` per module he installed himself, after the catalog's and his own connectors,
        in the shape every app already draws (a connector with no way in, no memory and no switch): the apps then list
        it under Services, and under Your connectors while it runs or needs him. It is read-only there: such a module
        is switched in OWNER_MODULES on the server, which `reads` says; set_on and the extension routes do not know
        its id. Its title and blurb are its module.json's; `on` is OWNER_MODULES naming it; its state is
        owner_state's. A module whose id the catalogue (or a row before it) has is left out, so no row stands for
        two things. `source: owner` is the connector service's word only: the gateway passes on catalog or custom."""
        if self.owner is None:
            return []
        cat = self.catalogue()
        taken = set(taken) | {d["id"] for d in cat.extensions + cat.accounts + cat.destinations}
        try:
            mods = [m for m in self.owner() if m["id"] not in taken]
        except Exception as e:  # noqa: BLE001 - the class only; the rest of the list still answers
            print(f"connectors: the owner's modules cannot be read ({e.__class__.__name__})", file=sys.stderr)
            return []
        seen = self.containers() if any(m["accepted"] for m in mods) else {}
        out = []
        for m in mods:
            state, detail, last = self.owner_state(m, seen)
            out.append({"id": m["id"], "title": m["title"][:80], "blurb": m["blurb"][:200], "reads": OWNER_READS,
                        "kind": "form", "state": state, "detail": detail[:300], "accounts": [], "multiple": False,
                        "fields": [], "steps": [], "link": None, "needsKeys": [], "source": "owner", "auth": [],
                        "on": m["wanted"], "memory": None, "lastRun": last, "needsSignin": False,
                        # Settings ▸ Connections' Restart (POST /api/v1/connect/<id>/restart): a module that is on
                        "restartable": bool(m["accepted"] and m["containers"]),
                        "care": self.care(m)})
        return out

    @staticmethod
    def said(h: dict) -> dict:
        """One history entry in the owner's words: what the liveness job did by itself is said plainly, not by the
        job's name; `by` is empty then."""
        event, why, by = str(h.get("event", "")), str(h.get("why", "")), str(h.get("by", ""))
        if by == "liveness":
            event = {"restarted": "Restarted automatically: it stopped answering",
                     "restart failed": "An automatic restart failed",
                     "broken": "Stopped answering; restarting it by itself did not help",
                     "answers again": "Answers again"}.get(event, event)
            by = ""
        elif by == "assistant":                      # selfadmin's approved `restart` (execute._note_restart)
            by = "the assistant, approved by you"
        return {"at": h.get("at"), "container": h.get("service"), "event": event[:80], "why": why[:300], "by": by[:80]}

    def care(self, m: dict) -> dict:
        """The module page's health, resources, history and the fixes waiting for him (the module doctor:
        scripts/module_doctor.py's usage.json, liveness.json's history, self-admin's pending.json). Facts only: no
        log line, no setting, no value of his module."""
        base = Path(self.root).parent
        names = set(m["containers"])
        usage = engine_out.read_json(base / "module-doctor" / "usage.json", {})
        rows = [u for svc, u in sorted(usage.items()) if svc in names and isinstance(u, dict)] if isinstance(usage, dict) else []
        keys = ("pids", "pidsLimit", "pidsAtStart", "memMb", "memLimitMb", "memMbAtStart", "cpuPct", "at")
        out_usage = [{"container": str(u.get("container", ""))[:60], "startedAt": str(u.get("startedAt", ""))[:40],
                      **{k: u[k] for k in keys if isinstance(u.get(k), (int, float)) and not isinstance(u.get(k), bool)}}
                     for u in rows]
        state = engine_out.read_json(base / "liveness.json", {})
        hist = state.get("history") if isinstance(state, dict) else None
        history = [self.said(h) for h in (hist if isinstance(hist, list) else []) if isinstance(h, dict) and h.get("service") in names]
        pend = engine_out.read_json(base / "module-doctor" / "pending.json", {})
        waiting = ((pend.get("modules") or {}).get(m["id"]) if isinstance(pend, dict) else None) or []
        pending = [{"id": str(p.get("id", ""))[:32], "sentence": str(p.get("sentence", ""))[:300],
                    "tier": str(p.get("tier", ""))[:10], "expires": p.get("expires") or 0}
                   for p in waiting if isinstance(p, dict)]
        return {"usage": out_usage, "history": history[::-1][:20], "pending": pending}

    def _liveness(self) -> dict:
        """scripts/liveness.py's record of each watched service ({service: {broken, why, last_restart}})."""
        state = engine_out.read_json(Path(self.root).parent / "liveness.json", {})
        services = state.get("services") if isinstance(state, dict) else None
        return services if isinstance(services, dict) else {}

    def _job_state(self, mid: str, jid: str) -> dict | None:
        """The scheduler's state of the job owner-<id>-<job> (owner_modules.jobs), None before its first run."""
        return engine_out.read_json(Path(self.root).parent / "scheduler" / f"owner-{mid}-{jid}.json", {}) or None

    def owner_state(self, m: dict, seen: dict | None) -> tuple[str, str, dict | None]:
        """(state, detail, lastRun) of one of his modules. Off: OWNER_MODULES does not name it. Failed: it is named
        but refused or missing, a container of it is not running or unhealthy, the last run of one of its jobs did
        not succeed, or its sign-in failed and waits for him (state/relogin.json's `last_fail` within the 12 hours
        the LinkedIn example waits before trying again by itself). Waiting: a job that stops its container runs.
        Unavailable: the containers cannot be read. Else connected. lastRun: the latest of its jobs' last runs."""
        mine = "installed by you"
        if not m["wanted"]:
            return "off", f"Off · {mine}", None
        if not m["accepted"]:
            return "failed", f"Not started: {m['why'] or 'its description could not be read'}", None
        runs = {j["id"]: self._job_state(m["id"], j["id"]) for j in m["jobs"]}
        ended = [(int(st["last_end"]), jid, st) for jid, st in runs.items()
                 if st and isinstance(st.get("last_end"), (int, float))]
        last = None
        if ended:
            at, jid, st = max(ended, key=lambda x: x[0])
            ok = st.get("result") == "success"
            # plain words for the app; which of its scheduled tasks it was stays a field, not part of the sentence
            why = None if ok else ("It took too long and was stopped" if st.get("result") == "timeout" else "It did not finish")
            last = {"at": at, "ok": ok, "job": jid, "reason": why,
                    "message": "The last run went well" if ok else f"The last run failed: {why[0].lower()}{why[1:]}"}
            if hasattr(action_outcome, "run_end"):     # what it did, did in part or skipped, from its own lines
                told = st.get("said") if ok and isinstance(st.get("said"), dict) else {}
                part, skip = (" ".join(str(told.get(k) or "").split())[:300] or None for k in ("partial", "skipped"))
                end = action_outcome.run_end(at, ok=ok, reason=why, result=told.get("result"),
                                             partial=part, skipped=skip)
                last.update(state=end["state"], reason=end["reason"], result=end["result"])
                if end["state"] == "partial":
                    last["message"] = f"The last run did only part of its work: {part[0].lower()}{part[1:]}"
                elif end["state"] == "skipped":
                    last["message"] = f"The last run was skipped: {skip[0].lower()}{skip[1:]}"
        stopping = [j["id"] for j in m["jobs"] if j["stop"] and (runs.get(j["id"]) or {}).get("running") is True]
        if seen is None:
            return "unavailable", "Its state can't be read right now.", last
        for name in m["containers"]:
            state, status = seen.get((m["id"], name), ("missing", ""))
            if state != "running" and stopping:
                return "waiting", "It is busy with a scheduled task and is back in a few minutes", last
            if state != "running":
                return "failed", ("Not running: part of it was never started" if state == "missing"
                                  else "Not running: part of it keeps restarting" if state == "restarting"
                                  else "Not running: part of it has stopped"), last
            if "(unhealthy)" in status:
                return "failed", "Part of it runs but does not answer properly", last
        live = self._liveness()
        for name in m["containers"]:
            rec = live.get(name)
            if isinstance(rec, dict) and rec.get("broken") is True:
                return "failed", ("It stopped answering, and restarting it by itself did not help. Tap Restart, or "
                                  "ask the assistant to restart it."), last
        failed = [(jid, st.get("result")) for jid, st in runs.items() if st and st.get("last_end") and st.get("result") != "success"]
        if failed:
            return "failed", ("Its last scheduled task took too long and was stopped" if failed[0][1] == "timeout"
                              else "Its last scheduled task failed"), last
        relogin = engine_out.read_json(Path(m["state"]) / "relogin.json", {}) if m.get("state") else {}
        fail = relogin.get("last_fail") if isinstance(relogin, dict) else None
        if isinstance(fail, (int, float)) and not isinstance(fail, bool) and 0 <= self.clock() - fail < RELOGIN_WAIT_S:
            return "failed", f"{m['title'][:60]} signed you out and signing in again failed: sign in again yourself, as its instructions say", last
        return "connected", f"Running · {mine}", last

    # -- registry.json
    def entries(self, cat: Catalogue | None = None) -> list[dict]:
        """The v1 list: every connector the engine runs (the catalog's, then his own), as readers have always had it."""
        cat = cat or self.catalogue()
        out = []
        for d in [e for e in cat.extensions if e["place"] == "catalog" and runs_in_engine(e)] + \
                [e for e in cat.extensions if e["place"] == "custom"]:
            cid = d["id"]
            out.append({"id": cid, "title": d["title"], "on": self.is_on(cid), "memory_on": self.sources.memory_on(source_of(d)),
                        "namespace": namespace_of(d), "source": source_of(d),
                        "kind": "custom" if cid.startswith(definition.CUSTOM_PREFIX) else "catalog"})
        return out

    def _memory_of(self, d: dict) -> dict | None:
        """The memory source of an extension: an engine connector's is cx-<id> (Garmin's `garmin`) over its one
        namespace; a catalog extension or platform part names its own source and what of the graph is its."""
        m = d.get("memory")
        if runs_in_engine(d) or d["place"] == "custom":
            source, m = source_of(d), {"namespaces": [namespace_of(d)], **(m or {})}
        elif m and m.get("source"):
            source = m["source"]
        else:
            return None
        return {"source": source, "on": self.sources.memory_on(source), "namespaces": list(m.get("namespaces", [])),
                "prefixes": list(m.get("prefixes", [])), "assistant": m.get("assistant") is True,
                "feeder": m.get("feeder"), "state": list(m.get("state", [])), "since": m.get("since") is True,
                "priority": m.get("priority") is True}

    def _state_of(self, d: dict, on: bool) -> str:
        """The row's state ($defs.state) as far as the registry knows it: a platform part runs; an engine connector
        says when it needs a sign-in or its last run failed."""
        if d["place"] == "platform":
            return "running"
        if not on:
            return "off"
        if runs_in_engine(d) or d["place"] == "custom":
            if self.needs_signin(d["id"]):
                return "needs_signin"
            last = self.last_run(d["id"])
            if last and not last["ok"]:
                return "failed"
        return "connected"

    def _store_paths(self, cat: Catalogue) -> "orch.Paths":
        """The locations of stores resolve as the runs resolve them: the injected environment's Paths (else the
        process environment's), under this root, with every path setting the catalogue's locations name."""
        paths = self._env.paths if self._env is not None else orch.Paths.from_env()
        names: set = {"DATA_DIR", "VAULT_HOST_DIR"}             # what data: and vault: locations are under
        for d in cat.extensions + cat.destinations:
            orch.location_settings(d, names)
        held = {k: os.environ[k] for k in names if os.environ.get(k)}
        return dataclasses.replace(paths, root=str(self.root), environ={**held, **paths.environ})

    def _stores_of(self, d: dict, paths: "orch.Paths") -> list[dict]:
        """A description's stores, each with the directory it resolves to here (None: cannot be told here)."""
        out = []
        for s in d.get("stores", []):
            at = s["at"]
            where = os.path.join(paths.root, d["id"], "state") if at == "state" else paths.place(at)
            out.append({"name": s["name"], "at": at, "path": where, **({"seal": s["seal"]} if s.get("seal") else {})})
        return out

    def extension_entries(self, cat: Catalogue | None = None) -> list[dict]:
        """`extensions` of registry.json v2: one per extension of the catalogue, in its order."""
        cat = cat or self.catalogue()
        paths = self._store_paths(cat)
        out = []
        for d in cat.extensions:
            on = self.ext_on(d["id"], cat)
            keys = list(d.get("keys", []))
            for a in d.get("auth", []):
                keys += [v for v in (a.get("clientKeys") or {}).values() if v not in keys]
            out.append({"id": d["id"], "title": d["title"], "kind": definition.kind_of(d), "place": d["place"], "on": on,
                        "facets": definition.facets(bare(d)), "memory": self._memory_of(d),
                        "jobs": [r["job"] for r in d.get("runs", []) if r.get("job")], "keys": keys,
                        "exports": [dict(e) for e in d.get("exports", [])],
                        "backup": dict(d["backup"]) if d.get("backup") else None, "state": self._state_of(d, on),
                        "stores": self._stores_of(d, paths),
                        "service": {"name": d["service"]["name"], "inbound": d["service"].get("inbound")}
                        if d.get("service") else None})
        return out

    def registry_doc(self, cat: Catalogue | None = None) -> dict:
        cat = cat or self.catalogue()
        return {"v": REGISTRY_VERSION, "extensions": self.extension_entries(cat), "connectors": self.entries(cat),
                "health": extension_gen.health_catalog(cat)}

    def write_registry_json(self) -> None:
        """Atomically, for the feeder, the sources page and the memory import (spec §8)."""
        os.makedirs(self.root, mode=0o700, exist_ok=True)
        cat = self.catalogue()
        doc = self.registry_doc(cat)
        engine_out.write_json(Path(self.root) / REGISTRY, doc)
        # The same document alone in a directory of its own: graph-tools reads it and must not see sealed/ beside it.
        pub = Path(self.root) / PUBLIC_DIR
        os.makedirs(pub, mode=0o755, exist_ok=True)
        os.chmod(pub, 0o755)
        engine_out.write_json(pub / REGISTRY, doc)
        engine_out.write_json(pub / BRIEF, self.brief_lines(doc["connectors"]))
        self.write_addon_notes()
        if self.fragments_file:
            on = {e["id"] for e in doc["extensions"] if e["on"]}
            try:
                self._write_fragments(extension_gen.fragments(cat, on))
            except OSError as e:
                # Its own message: registry.json above was written, and the fragment list is what stayed stale.
                print(f"connectors: {Path(self.fragments_file).name} was not written "
                      f"({e.__class__.__name__}: {e.strerror or e})", file=sys.stderr)

    def write_addon_notes(self) -> None:
        """<the assistant's home>/addon-notes.md: what each add-on that is on keeps (addons.what_they_keep), in the
        prompt of every turn (openclaw/hooks/addon-notes). Written only when it changes; gone when there is none."""
        home = self.env.paths.setting("OPENCLAW_CONFIG_DIR")
        if not home or not os.path.isdir(home):
            return
        path = Path(home) / addons.NOTES_FILE
        text = addons.what_they_keep([d for d in self.custom() if addons.is_addon(d) and self.is_on(d["id"])])
        try:
            have = path.read_text(encoding="utf-8") if path.exists() else ""
            if text and text != have:
                engine_out.write_text(path, text)
            elif have and not text:
                path.unlink()
        except (OSError, ValueError) as e:
            print(f"connectors: {addons.NOTES_FILE} was not written ({e.__class__.__name__})", file=sys.stderr)

    def _write_fragments(self, paths: list[str]) -> None:
        """state/extensions.compose.yml, rewritten only when it changes (atomically: scripts/stack may read it now)."""
        text = extension_gen.fragments_text(paths)
        target = self.fragments_file
        with contextlib.suppress(OSError):
            if Path(target).read_text(encoding="utf-8") == text:
                return
        tmp = f"{target}.{secrets.token_hex(4)}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, target)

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

    def _check_files(self, defn: dict, files) -> dict:
        """An add-on's files, checked as its definition is (the no-vocabularies guard included), and its vault folder
        one no other add-on of his writes (compared as a case-insensitive file system would)."""
        try:
            files = addons.check_files(defn, files)
        except addons.Refused as e:
            raise Refused(422, "invalid", f"The add-on is not accepted: {e.sentence}", reasons=[e.sentence]) from None
        reasons = []
        for name in addons.FILES:
            if name in files:
                reasons += [str(f) for f in check_vocabularies.scan_python(name, files[name])]
        if addons.recipe_of(defn):
            reasons += addon_recipes.check(addons.recipe_of(defn), defn["addon"].get("with") or {})
        mine = addons.vault_folder(defn) if addons.is_addon(defn) else None
        if mine:
            for d in self.custom():
                other = addons.vault_folder(d) if addons.is_addon(d) and d["id"] != defn["id"] else None
                if other and addons.fold(other) == addons.fold(mine):
                    reasons.append(f"The vault folder {addons.ADDONS_FOLDER}/{mine} is {d['title']}'s: choose another.")
        if reasons:
            raise Refused(422, "invalid", "The add-on is not accepted: " + " ".join(reasons[:3]), reasons=reasons)
        return files

    def propose(self, defn_text: str, transform: str | None, by: str, files: dict | None = None) -> dict:
        """Validate and keep a proposal; {id, digest}. Nothing is stored when it is refused. An add-on with code of its
        own is then proven in the background (its tests and a trial on its samples): it can be approved only once that
        passed, for exactly these files."""
        transform = transform or None
        defn = self._check_text(defn_text, transform)
        files = self._check_files(defn, files)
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
            digest = definition.digest(defn_text, transform, files or None)
            proving = addons.is_addon(defn) and not addons.recipe_of(defn)
            rec = {"id": pid, "connector": cid, "definition": defn_text, "transform": transform, "by": str(by)[:80],
                   "at": int(self.clock()), "digest": digest}
            if files:
                rec["files"] = files
            if proving:
                rec["proof"] = {"state": "checking", "digest": digest, "at": int(self.clock())}
            self._write_private(os.path.join(self._pdir(), f"{pid}.json"), json.dumps(rec, ensure_ascii=False))
        if proving:
            self.prover(pid)
        return {"id": pid, "digest": digest, **({"proof": "checking"} if proving else {})}

    def _prove(self, pid: str) -> None:
        threading.Thread(target=self.prove, args=(pid,), daemon=True).start()

    def prove(self, pid: str) -> dict:
        """Run the proof of an add-on proposal and keep it beside the proposal, for the digest it was made for (a
        proposal changed meanwhile keeps waiting for its own proof)."""
        with self.lock:
            p = self._get(pid)
        defn = definition.load(p["definition"], custom=True)
        try:
            got = orch.proof(pid, defn, p.get("files") or {}, env=self.env)
        except (Exception, SystemExit) as e:                        # noqa: BLE001 - said below, whatever it was
            why = addons.reason(e)
            print(f"connectors: proof of {pid} stopped on {why}", file=sys.stderr)
            got = no_proof(f"The tests could not be run here just now: {why}"[:400], int(self.clock()))
        got["digest"] = p["digest"]
        with self.lock:
            try:
                now = self._get(pid)
            except Refused:
                return got
            if now["digest"] == p["digest"]:
                now["proof"] = got
                self._write_private(os.path.join(self._pdir(), f"{pid}.json"), json.dumps(now, ensure_ascii=False))
        self.refresh()
        return got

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
                out.append({"id": p["id"], "title": title, "state": "update" if p["connector"] in installed else "new", "at": p["at"],
                            **({"kind": "addon"} if '"addon"' in p["definition"] else {})})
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
            got = {"id": p["id"], "digest": p["digest"], "title": defn["title"], "summary": summary(defn, p.get("transform")),
                   "definition": json.loads(p["definition"]), "transform": p.get("transform")}
            if addons.is_addon(defn):
                got["addon"] = self._addon_sheet(defn, p)
            return got

    def _addon_sheet(self, defn: dict, p: dict) -> dict:
        """The approval sheet's add-on part: what it reads, writes, when, what it can reach and gets, what an update
        adds, the assistant's own tests and the trial on its samples, the code in full and the samples it used."""
        files = p.get("files") or {}
        old = None
        if defn["id"] in {d["id"] for d in self.custom()}:
            with contextlib.suppress(Exception):
                old = self.find(defn["id"])[0]
        proof = p.get("proof") or None
        if proof and proof.get("digest") != p["digest"]:
            proof = {"state": "checking"}
        elif proof and proof.get("state") == "checking" and self.clock() - int(proof.get("at") or 0) > PROOF_MAX_S:
            proof = no_proof("The tests were cut off (the service restarted while they ran): propose it again.", proof["at"])
        old_code = None
        if old is not None:
            old_code = addons.read_files(self.base(defn["id"])).get("addon.py")
        card, warning = addons.card(defn), ""
        if any((e.get("files") or {}).get("look") for e in defn["addon"].get("inputs", [])):
            with contextlib.suppress(Exception):
                if why := self.env.get_model().unable():
                    warning = f"It cannot look at any photo or video for now: {why}."
                    card["reads"].append(warning)
        return {**card, **({"warning": warning} if warning else {}), "changes": addons.changes(old, defn, self.base(defn["id"])), "proof": proof,
                "code": files.get("addon.py"), "tests": files.get("addon_test.py"), "previousCode": old_code,
                "samples": {k[len("samples/"):]: v for k, v in files.items() if k.startswith("samples/")}}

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
        files = self._check_files(defn, p.get("files"))
        if definition.digest(p["definition"], p.get("transform"), files or None) != p["digest"]:
            raise Stale()                           # the file was edited under us: not what anyone read
        if addons.is_addon(defn) and not addons.recipe_of(defn):
            proof = p.get("proof") or {}
            if proof.get("digest") != p["digest"] or proof.get("state") != "passed":
                raise Refused(409, "not_proven", "Its tests and trial have not passed yet: wait for them, or ask the "
                              "assistant to fix what failed.")
        cid = defn["id"]
        token = next((a for a in defn.get("auth", []) if a["kind"] == "token"), None)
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
            if addons.is_addon(defn) and known:
                addons.keep_previous(base)           # the version it replaces can be put back (rollback)
            engine_out.write_text(Path(base) / "definition.json", p["definition"])
            if addons.is_addon(defn):
                addons.write_files(base, files)
                if p.get("proof"):
                    engine_out.write_json(Path(base) / "proof.json", p["proof"])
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
                self.sources.set_memory(source_of(defn), False, "connector.approve")
            recipe = addons.recipe_of(defn)
            if recipe:
                try:
                    addon_recipes.install(recipe, cid, defn["addon"].get("with") or {}, p.get("by", "assistant"))
                except addon_recipes.Refused as e:
                    shutil.rmtree(base, ignore_errors=True)
                    raise Refused(501, "not_enabled", e.sentence) from None
            with contextlib.suppress(OSError):
                os.unlink(os.path.join(self._pdir(), f"{pid}.json"))
            self.refresh()
        if not addons.recipe_of(defn):
            self.launch(cid)                         # a recipe's runs are its own (the backup's)

    def rollback(self, cid: str, digest: str) -> None:
        """Put back the version of an add-on before its last approved update (signed `addon.rollback`, which carries the
        digest of that version: what he saw on the sheet). A key sealed for the newer version is dropped when the older
        one reaches other hosts. The notes it wrote stay."""
        defn, custom = self.find(cid)
        if not custom or not addons.is_addon(defn):
            raise Refused(400, "bad_request", "Only an add-on of yours can be rolled back.")
        base = self.base(cid)
        with self.lock:
            prev = addons.previous_digest(base)
            if prev is None:
                raise Refused(409, "no_previous", "There is no earlier version of it to go back to.")
            if not isinstance(digest, str) or digest != prev:
                raise Stale("The earlier version changed since you read it: open it again.")
            try:
                old = addons.roll_back(base)
            except (OSError, ValueError, definition.Invalid):
                raise Refused(500, "connector_error", "The earlier version could not be put back.") from None
            if not addons.same_reach(old, defn):
                with contextlib.suppress(Exception):
                    self.env.get_vault().forget(cid, "token")
            self.refresh()

    def addon_runs(self) -> list[dict]:
        """The last run of each of his add-ons with code of its own, with the digest of the version that ran, for the
        gateway: it asks the assistant to check a new version's first run, and a failed one."""
        got = []
        for d in self.custom():
            base = self.base(d["id"])
            if addons.is_addon(d) and not addons.recipe_of(d) and (last := addons.runs(base)[:1]):
                got.append({"id": d["id"], "title": d["title"], "on": self.is_on(d["id"]), "digest": addons.digest_in(base),
                            "folder": addons.view(d, base, on=False)["folder"],
                            "run": last[0]})
        return got

    def addon_messages(self) -> list[dict]:
        """The add-ons' queued messages, handed over once (the gateway shows them as Inbox items)."""
        return addons.take_messages(str(self.root))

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

    # why a run this service started did not work, by the orchestrator's word for it, in the owner's words
    RUN_FAILED = {
        "needs_signin": "It needs you to sign in again. Open it and sign in.",
        "timeout": "It took too long and was stopped. It tries again at its next run.",
        "failed": "It could not fetch anything. It tries again at its next run.",
        "error": "It could not be started. Try again in a minute.",
    }

    def started_run(self, cid: str) -> dict | None:
        """The outcome of the last run this service started for `cid` (its first run after approve, on, an update):
        queued, running, done with how many items it fetched, or failed with why. None: none since it started."""
        with self.lock:
            o = self.started.get(cid)
            return dict(o) if o else None

    def _launch(self, cid: str) -> None:
        """The first run, in the background: the owner's answer does not wait for a sandbox. Its outcome is kept
        (started_run), so the apps can say how it went."""
        since = self.clock()
        with self.lock:
            self.started[cid] = action_outcome.queued(since)

        def go() -> None:
            with self.lock:
                self.started[cid] = action_outcome.running(since)
            try:
                r = orch.run(cid, reason="approve", env=self.env, wait=True)
                state = getattr(r, "state", "error")
                count = int(r.episodes or 0) if getattr(r, "counted", False) else None    # unknown is not 0
                out = (action_outcome.done(count, "item", since=since, at=self.clock())
                       if state == "ok" else
                       action_outcome.failed(self.RUN_FAILED.get(state, self.RUN_FAILED["failed"]), since=since, at=self.clock()))
            except Exception as e:                                  # noqa: BLE001
                print(f"connectors: {cid}: first run failed with {addons.reason(e)}", file=sys.stderr)
                out = action_outcome.failed(self.RUN_FAILED["error"], since=since, at=self.clock())
            with self.lock:
                self.started[cid] = out
            self.refresh()
        threading.Thread(target=go, daemon=True).start()

    # -- on, off, memory, delete
    def _fetching(self, cid: str) -> tuple[dict, bool]:
        defn, custom = self.find(cid)
        if not runs_in_engine(defn):
            raise Refused(400, "bad_request", f"{defn['title']} runs elsewhere: it has no switch here.")
        return defn, custom

    def set_on(self, cid: str, on: bool, digest: str | None = None) -> None:
        """Off takes power away and needs nothing. On needs the digest of the installed definition: the signed
        `connector.on` carries it, so a definition changed since he read it is not switched on by that signature.
        A recipe add-on is paused through its recipe; it is turned on in its own setup (a backup copy's signed on)."""
        recipe = addons.recipe_of(self.find(cid)[0])
        if recipe:
            if on is not False:
                raise Refused(400, "bad_request", "Turn it on from its own page, where it is set up.")
            try:
                addon_recipes.pause(recipe, cid)
            except addon_recipes.Refused as e:
                raise Refused(400, "signed_required", e.sentence) from None
            with self.lock:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(os.path.join(self.base(cid), ON))
                self.refresh()
            return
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
        self.sources.set_memory(source_of(self.find(cid)[0]), on, by)
        self.refresh()

    def delete(self, cid: str, data: str) -> None:
        """Remove one of his own connectors: its files (including what the sandbox made, as its user), its sealed
        secrets and, when `data` is "forget", what it put into memory (the Memory page's removal, queued)."""
        if data not in ("keep", "forget"):
            raise Refused(400, "bad_request", 'data is "keep" or "forget".')
        defn, custom = self.find(cid)
        if not custom:
            raise Refused(400, "bad_request", "A catalog connector is disconnected, not deleted.")
        if addons.recipe_of(defn):
            addon_recipes.remove(addons.recipe_of(defn), cid)
        if addons.is_addon(defn):
            with contextlib.suppress(FileNotFoundError):
                os.unlink(os.path.join(self.base(cid), ON))     # off at once: a run under way writes nothing more
        # The run lock first (a run can hold it for minutes), the registry lock only for the short work after it.
        try:
            with orch.flocked(os.path.join(self.root, ".run.lock"), wait=True, timeout=RUN_WAIT_S):
                with self.lock:
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(os.path.join(self.base(cid), ON))    # nothing starts it again; kept if a run holds on
                    self._remove_files(cid)
                    if data == "forget":
                        self.sources.request_remove(source_of(defn), "connector.delete", [namespace_of(defn)],
                                                    [f"connectors-feeder-state-{cid}.json"])
                    self.refresh()
        except orch.Busy:
            if addons.is_addon(defn):
                raise Refused(409, "busy", "It is off now and nothing more it does is written; it is finishing a run, "
                              "so remove it again in a minute.") from None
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
