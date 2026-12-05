# SPDX-License-Identifier: AGPL-3.0-only
"""What the registry generates from the descriptions (docs: the one extension standard, §5). Pure: everything it
reads is the Catalogue its caller passes in (scripts/connectors_registry.py).

jobs(cat): one jobs.Job per run with a time schedule (§4.5, §5.1). A migrated service keeps today's job exactly:
its name (`job`, default <id>-<run>), schedule, timeout, jitter, catch-up, failure route and systemd unit
(`legacy.systemd`). Its `module` is `ext:<id>`, so jobs.active runs it while the registry has the extension on.
The command is the run's own `run`, outside the sandbox, as today's job runs it (§11.6).

sources(cat), source_views(cat), health_catalog(cat): the memory sources the descriptions name (memory.source, §4.6)
in the shapes of the tables they replace: scripts/sources.py LEGACY_SPEC (read by sources.spec()), the apps' view of
suslik/src/sources.js LEGACY_SPEC (handed over in status.json) and graph-tools' LEGACY_CATALOG plus its graph bucket
(registry.json `health`). The last two are also committed as files the gateway and graph-tools images ship
(GENERATED, like connectors/catalog.json and enums.json for the apps; `extension_gen.py write`
regenerates them, a test compares them byte for byte), so a gateway or
graph-tools of this revision shows the described sources whatever revision the host runs.

backup_plan(cat, layout, settings, extra): what scripts/backup.py backs up (§9.1, §9.2), from every description's
`backup` block plus the host's extras; Plan.merged_with_legacy adds backup.py's LEGACY_PARTS (the services without a
description yet, and the legacy layout's own places) until each migration deletes its key.

scopes(cat), fragments(cat, on), openclaw(cat, on): which secrets reach which container (scripts/stack-init.py merges
them into its SCOPES), the compose fragments scripts/stack includes (state/extensions.compose.yml), and the assistant's
channels, MCP servers and skill switches (scripts/render-openclaw.py merges them), §4.5, §4.8, §5.
"""
from __future__ import annotations

import ast
import dataclasses
import json
import os
import shlex
import sys
from collections.abc import Mapping

import jobs as manifest

EXT = manifest.EXT_PREFIX
FEEDING_ROLE = "memory"


def memory_source(d: dict) -> str | None:
    """The memory source a description's feeding runs book and the Memory page pauses: memory.source (§4.6)."""
    source = (d.get("memory") or {}).get("source")
    return source if isinstance(source, str) and source else None


def _job(d: dict, run: dict) -> manifest.ExtensionJob | None:
    """The job of one run, or None when it has no time schedule (no schedule, or only `on: upload`)."""
    schedule = run.get("schedule") or {}
    if "cron" not in schedule and "every" not in schedule:
        return None
    name = run.get("job") or f"{d['id']}-{run['id']}"
    raw = {"module": EXT + d["id"], "run": [shlex.join(run["run"])], "runner": "scheduler"}
    if "cron" in schedule:
        raw["cron"] = list(schedule["cron"])
    if "every" in schedule:
        raw["every"] = schedule["every"]
    for key in ("timeout", "jitter", "catch_up", "on_failure"):
        if key in run:
            raw[key] = run[key]
    systemd = (run.get("legacy") or {}).get("systemd")
    if systemd:
        raw["systemd"] = systemd
    try:
        job = manifest.ExtensionJob(**vars(manifest._job(name, raw)))
    except manifest.ManifestError as e:
        raise manifest.ManifestError(f"{d['id']}: runs.{run['id']}: {e}") from None
    feeds = run.get("role") == FEEDING_ROLE or run.get("feeds") is True
    job.paused_by = memory_source(d) if feeds else None
    return job


def jobs(cat, taken=frozenset(), strict: bool = False, refused: list[str] | None = None) -> dict[str, manifest.Job]:
    """{name: Job} of every scheduled run in the catalogue, in its order. A description whose jobs cannot be made
    is left out whole; a job whose name is `taken` (the manifest's) or already another description's is left out
    alone (the first one keeps it). Each leaves one line in `refused`; `strict` raises ManifestError instead."""
    refused = [] if refused is None else refused
    out: dict[str, manifest.Job] = {}
    for d in cat.extensions:
        try:
            mine = [job for job in (_job(d, run) for run in d.get("runs", [])) if job is not None]
        except manifest.ManifestError as e:
            refused.append(f"{d['id']}: its jobs are left out ({e})")
            continue
        for job in mine:
            if job.name in taken or job.name in out:
                whose = "a job in the manifest" if job.name in taken else f"a job of {out[job.name].module[len(EXT):]}"
                refused.append(f"{d['id']}: the job {job.name} is left out (the name is {whose})")
                continue
            out[job.name] = job
    if strict and refused:
        raise manifest.ManifestError("; ".join(refused))
    return out


# ----------------------------------------------------------------------------- memory sources (§4.6)

def _engine(d: dict) -> bool:
    import connectors_run
    return d["place"] == "custom" or connectors_run.runs_in_engine(d)


def takes_the_rest(entry: dict) -> bool:
    """A source entry (sources()) that holds no namespace of its own: the namespaces outside every other source,
    always listed last."""
    mem = entry.get("memory") or {}
    return mem.get("job") is None and not mem.get("prefixes") and not mem.get("namespaces")


def _sourced(cat) -> list[tuple[dict, dict]]:
    """(description, memory) of every description that is a memory source of its own: one naming memory.source. An
    engine connector without one is a source (cx-<id>) only while the registry lists it (scripts/sources.py). The
    platform's own first, then the extensions', in catalogue order; one with no namespaces of its own last."""
    found = [(d, d["memory"]) for d in cat.extensions if memory_source(d) and d["place"] != "custom"]

    def rest(m: dict) -> bool:
        return not (m.get("prefixes") or m.get("namespaces") or m.get("feeder") or m.get("group"))
    return sorted(found, key=lambda dm: (not _engine(dm[0]) and rest(dm[1]), dm[0]["place"] != "platform"))


def _connector_memory(d: dict) -> dict:
    """An engine connector's memory: the connectors' feed over its one namespace, a watermark file of its own."""
    import connectors_registry
    import memory_import
    return {"job": memory_import.CONNECTOR_JOB, "lock": memory_import.CONNECTOR_LOCK,
            "namespaces": (connectors_registry.namespace_of(d),),
            "state": (f"connectors-feeder-state-{d['id']}.json",)}


def _sync(d: dict) -> dict | None:
    """An engine connector's copying, shown as the source's sync while it has a unit of its own (legacy.systemd): that
    unit's name, and the engine's schedule in words (shown when the manifest has no such job)."""
    unit = (d.get("legacy") or {}).get("systemd")
    if not unit:
        return None
    import connectors_registry
    import connectors_run
    words = connectors_registry.every_words(connectors_run.shortest_every_minutes(d))
    return {"job": unit, "schedule": words[:1].lower() + words[1:], "unit": unit}


def _feeder_job(d: dict, run_id: str | None) -> str | None:
    run = next((r for r in d.get("runs", []) if r["id"] == run_id), None) if run_id else None
    return (run.get("job") or f"{d['id']}-{run['id']}") if run else None


def sources(cat) -> dict[str, dict]:
    """{source: entry} in scripts/sources.py LEGACY_SPEC's shape (§4.6): memory {job, lock?, prefixes|namespaces,
    state, assistant?, since?, priority?, exact?} (a feeder run's lock is .<its job>.lock in the checkout, which its
    wrapper holds while it feeds, as notes-incremental.sh does) and, for an engine connector with a unit of its own,
    backup {job, schedule, unit}. job None: fed by hand. The description's own `backup` is the off-server backup (§9), not this."""
    out: dict[str, dict] = {}
    for d, m in _sourced(cat):
        if _engine(d):
            mem = _connector_memory(d)
        else:
            mem = {"job": _feeder_job(d, m.get("feeder"))}
            if mem["job"]:
                mem["lock"] = f".{mem['job']}.lock"     # its feeder's lock in the checkout, held while it feeds
            for key in ("prefixes", "namespaces", "state"):
                if m.get(key):
                    mem[key] = tuple(m[key])
            mem.update({key: True for key, v in m.items() if v is True})     # its flags (assistant, since, ...)
        entry: dict = {"memory": mem}
        sync = _sync(d) if _engine(d) else None
        if sync:
            entry["backup"] = sync
        out[m["source"]] = entry
    return out


def source_views(cat) -> dict[str, dict]:
    """{source: view} in suslik/src/sources.js LEGACY_SPEC's shape, which the host hands the gateway in status.json:
    memory {feed, since?, priority?}, backup {word}, connection and connectionTitle (an engine connector's own sheet),
    notes. `connector`: an engine connector's source (memory off until the owner turns it on); `unfed`: the notes
    shown while the registry does not list it."""
    spec = sources(cat)
    out: dict[str, dict] = {}
    for d, m in _sourced(cat):
        sp = spec[m["source"]]
        mem = {"feed": bool(sp["memory"]["job"])}
        for key in ("since", "priority"):
            if sp["memory"].get(key):
                mem[key] = True
        view: dict = {"memory": mem}
        if sp.get("backup"):
            view["backup"] = {"word": "sync"}
        if _engine(d):
            view.update(connection=f"more:{d['id']}", connectionTitle=d["title"])
        if m.get("notes"):
            view["notes"] = list(m["notes"])
        if _engine(d):
            view["connector"] = True
            if m.get("unfed"):
                view["unfed"] = list(m["unfed"])
        out[m["source"]] = view
    return out


def _days(d: dict) -> int | float | None:
    from connectors.engine import definition
    minutes = definition._every_minutes((d.get("health") or {}).get("expectEvery") or "")
    if not minutes:
        return None
    days = minutes / (24 * 60)
    return int(days) if days == int(days) else round(days, 2)


def health_catalog(cat) -> list[dict]:
    """The graph's health catalog entries (graph-tools/graphs_api.py LEGACY_CATALOG's shape) of every source with
    memory.how, plus `days` (health.expectEvery: data older than this is late; None: never late) and the
    `prefixes`/`namespaces` its graph bucket matches. A source with namespaces of its own is its own bucket (`graph`);
    an engine connector's are counted with every connector's. The platform's own come first, then the extensions'."""
    out = []
    for d, m in sorted(_sourced(cat), key=lambda dm: dm[0]["place"] != "platform"):
        if not m.get("how"):
            continue
        own = not _engine(d) and bool(m.get("prefixes") or m.get("namespaces"))
        listed = m.get("listed")
        module = "extra" if listed == "named" else None if listed == "data" else (d.get("legacy") or {}).get("module")
        out.append({"id": m["source"], "label": m.get("label") or d["title"], "module": module,
                    "graph": [m["source"]] if own else [], "vault": None, "how": m["how"], "days": _days(d),
                    "prefixes": list(m.get("prefixes", [])) if own else [],
                    "namespaces": list(m.get("namespaces", [])) if own else []})
    return out


# ----------------------------------------------------------------------------- the backup plan (§9.1, §9.2)

# Left out of every part, wherever they are: rebuildable bulk, and lock files that come and go under the backup.
ANYWHERE = ("node_modules", "__pycache__", ".pytest_cache", "*.lock", ".~lock.*")
EXTRA = "extra"                 # the part the host's extras are (config/rules/backup-extra.json)


@dataclasses.dataclass
class Part:
    """What one description (or the host's extras, or a legacy part) adds to the backup. `inner`: its sources and
    SQLite roots that are listed only when no other one holds them (a data:, checkout:<dir> or default directory
    inside a whole tree is backed up through it); the checkout and a place a path setting names stay listed, as
    today's lists keep the vault beside DATA_DIR."""
    sources: list[str] = dataclasses.field(default_factory=list)
    excludes: list[str] = dataclasses.field(default_factory=list)
    samples: list[tuple[str, str]] = dataclasses.field(default_factory=list)
    sqlite_roots: list[str] = dataclasses.field(default_factory=list)
    inner: set = dataclasses.field(default_factory=set)


@dataclasses.dataclass
class Plan:
    """What the backup reads, as one whole-tree snapshot (B0): sources, excludes (restic patterns), the restore test's
    samples (path, check), the roots scanned for SQLite databases, and the graph writers the snapshot waits for (jobs
    for the scheduler, systemd units for the host). `parts`: the same, per description id, in catalogue order."""
    sources: list[str]
    excludes: list[str]
    samples: list[tuple[str, str]]
    sqlite_roots: list[str]
    writer_jobs: list[str]
    writer_units: list[str]
    parts: dict = dataclasses.field(default_factory=dict, repr=False)
    settings: dict = dataclasses.field(default_factory=dict, repr=False)

    def merged_with_legacy(self, layout: str, legacy: dict) -> "Plan":
        """This plan with the legacy parts (scripts/backup.py LEGACY_PARTS: {id: {layout: entry}}) of `layout`: an
        entry for a described part stands in for it on that layout (its places there until the cut-over), one for a
        service without a description adds its paths. An entry's paths are templates over the settings."""
        parts = dict(self.parts)
        for pid, layouts in legacy.items():
            if layout in layouts:
                parts[pid] = _legacy_part(layouts[layout], self.settings)
        return _plan(parts, self.writer_jobs, self.writer_units, self.settings)


def _legacy_part(entry: dict, settings: Mapping) -> Part:
    fill = _Filled(settings)

    def paths(key):
        return [p.format_map(fill) for p in entry.get(key, [])]
    return Part(sources=paths("sources"), excludes=paths("exclude"), sqlite_roots=paths("sqlite"),
                samples=[(p.format_map(fill), kind) for p, kind in entry.get("check", [])])


class _Filled(dict):
    """The settings for str.format_map; a setting that is not set is empty, as instance_settings.get gives it."""
    def __init__(self, settings: Mapping):
        super().__init__({k: v for k, v in settings.items() if isinstance(v, str)})

    def __missing__(self, key):
        return ""


def _under(path: str, others) -> bool:
    return any(o != path and (path == o or path.startswith(o.rstrip("/") + "/")) for o in others)


def _plan(parts: dict, writer_jobs: list[str], writer_units: list[str], settings: Mapping) -> Plan:
    def flat(key):
        return list(dict.fromkeys(x for part in parts.values() for x in getattr(part, key)))
    inner = set().union(*(part.inner for part in parts.values())) if parts else set()
    sources, roots = flat("sources"), flat("sqlite_roots")
    sources = [s for s in sources if not (s in inner and _under(s, sources))]
    roots = [r for r in roots if not (r in inner and _under(r, roots))]
    excludes = list(dict.fromkeys([*ANYWHERE, *flat("excludes")]))
    return Plan(sources=sources, excludes=excludes, samples=flat("samples"), sqlite_roots=roots,
                writer_jobs=list(writer_jobs), writer_units=list(writer_units), parts=parts, settings=dict(settings))


def _state_root(settings: Mapping, layout: str) -> str:
    """MYBOT_STATE_DIR/connectors, where a store at `state` is: <root>/<id>/state."""
    state = settings.get("MYBOT_STATE_DIR") or (
        os.path.join(settings.get("DATA_DIR") or "", "home", ".local", "state", "suslik") if layout == "hardened"
        else os.path.join(settings.get("HOME") or os.path.expanduser("~"), ".local", "state", "suslik"))
    return os.path.join(state, "connectors")


def _described_part(d: dict, paths, root: str) -> Part:
    """One description's part (§9.2): its backup.stores are sources, except a snapshot's, which are left out as live
    files (the snapshot run copies them into the staging area, which is backed up); every store its backup does not
    name is left out; `exclude` globs are left out of their store; `check` is the restore test's samples (counts is
    the snapshot's own check); consistency sqlite makes its stores the roots scanned for SQLite."""
    backup = d["backup"]
    named = list(backup.get("stores", []))
    where, inner = {}, set()
    for s in d.get("stores", []):
        at = s["at"]
        place = os.path.join(root, d["id"], "state") if at == "state" else paths.place(at)
        if place:
            where[s["name"]] = place
            # a setting that names its own checkout: default is that default, not a place of its own (today's
            # lists name only the checkout); any other place a setting names stays listed, as today's vault does
            given = at == "checkout" or (isinstance(at, dict) and bool(paths.environ.get(at["setting"])) and not (
                at["default"].startswith("checkout:") and
                os.path.normpath(place) == os.path.normpath(paths.place(at["default"]) or "/")))
            if not given:
                inner.add(place)
    part = Part(inner=inner)
    snapshot = backup.get("consistency") == "snapshot"
    for name in named:
        if name in where:
            (part.excludes if snapshot else part.sources).append(where[name])
    part.excludes += [where[s["name"]] for s in d.get("stores", []) if s["name"] not in named and s["name"] in where]
    # a whole store left out (exclude with why, no glob) is one backup.stores does not name: left out above
    part.excludes += [os.path.join(where[e["store"]], e["glob"]) for e in backup.get("exclude", [])
                      if e["store"] in where and "glob" in e]
    if not snapshot:
        part.samples = [(os.path.join(where[c["store"]], c["path"]), c["is"]) for c in backup.get("check", [])
                        if c["store"] in where and c["is"] != "counts"]
    if backup.get("consistency") == "sqlite":
        part.sqlite_roots = list(part.sources)
    return part


def _writers(cat) -> tuple[list[str], list[str]]:
    """The graph writers a quiescing backup waits for (§9.2): every run with a memory role or feeds (its job, and its
    legacy.systemd unit), then the jobs and units a quiesce block names (writers that have no description yet)."""
    if not any((d.get("backup") or {}).get("quiesce") for d in cat.extensions):
        return [], []
    jobs_, units = [], []
    for d in cat.extensions:
        for run in d.get("runs", []):
            if run.get("role") == FEEDING_ROLE or run.get("feeds") is True:
                jobs_.append(run.get("job") or f"{d['id']}-{run['id']}")
                unit = (run.get("legacy") or {}).get("systemd")
                if unit:
                    units.append(unit if unit.endswith(".service") else f"{unit}.service")
    for d in cat.extensions:
        quiesce = (d.get("backup") or {}).get("quiesce")
        if isinstance(quiesce, dict):
            jobs_ += quiesce.get("jobs", [])
            units += quiesce.get("units", [])
    return list(dict.fromkeys(jobs_)), list(dict.fromkeys(units))


def backup_plan(cat, *, layout: str, settings: Mapping, extra: Mapping | None = None) -> Plan:
    """The backup plan of `layout` (legacy or hardened) from every description's `backup` block (catalog and platform;
    the owner's own are inside the connectors' part), plus the host's extras (`extra`: {sources, exclude, check
    [path, is], sqlite}, absolute paths) as one more part. Locations resolve through connectors_run.Paths over
    `settings` (the instance's, the environment winning; PROJECT_ROOT is the checkout)."""
    import connectors_run
    paths = connectors_run.Paths(root=_state_root(settings, layout), engine="", schema="", catalog="",
                                 repo=settings.get("PROJECT_ROOT") or "", environ=dict(settings))
    parts: dict[str, Part] = {}
    for d in cat.extensions:
        if d.get("backup") and d["place"] != "custom":
            parts[d["id"]] = _described_part(d, paths, paths.root)
    if extra:
        parts[EXTRA] = Part(sources=list(extra.get("sources", [])), excludes=list(extra.get("exclude", [])),
                            samples=[(p, kind) for p, kind in extra.get("check", [])],
                            sqlite_roots=list(extra.get("sqlite", [])))
    writer_jobs, writer_units = _writers(cat)
    return _plan(parts, writer_jobs, writer_units, settings)


# ----------------------------------------------------------------------------- secrets, fragments, the assistant (§5)

EXT_SCOPE = "ext-"              # the scope of an extension's own containers: state/secrets/ext-<id>/<KEY>
FRAGMENTS = "extensions.compose.yml"
FRAGMENT = "compose.yml"        # an extension's fragment: connectors/catalog/<id>/compose.yml, profile ext-<id>


def scopes(cat) -> dict[str, list[str]]:
    """{scope: keys} the descriptions declare (D11): a skill's keys go to the scope it names (`skill.scope`: the
    service that runs it, gateway or meetings); an extension with runs or a service gets ext-<id> with its `keys`, for
    its own containers only. Scopes in first-seen order, keys in the descriptions' order, each once."""
    out: dict[str, list[str]] = {}

    def add(scope: str, keys) -> None:
        mine = out.setdefault(scope, [])
        mine += [k for k in keys if k not in mine]
    for d in cat.extensions:
        skill = d.get("skill") or {}
        if skill.get("scope") and skill.get("keys"):
            add(skill["scope"], skill["keys"])
        if (d.get("runs") or d.get("service")) and d.get("keys"):
            add(EXT_SCOPE + d["id"], d["keys"])
    return out


def fragments(cat, on) -> list[str]:
    """The compose fragments of the catalog extensions with a `service` that are on (§4.5, D9), as paths in the
    checkout: connectors/catalog/<id>/compose.yml. scripts/stack includes no other path."""
    return [f"connectors/catalog/{d['id']}/{FRAGMENT}" for d in cat.extensions
            if d.get("service") and d["place"] == "catalog" and d["id"] in on]


def fragments_text(paths: list[str]) -> str:
    """state/extensions.compose.yml: a YAML list, one `- path` line each (scripts/stack reads those lines)."""
    head = "# Written by the connectors' registry (scripts/extension_gen.py fragments); changes here are lost.\n"
    return head + ("".join(f"- {p}\n" for p in paths) if paths else "[]\n")


def read_fragments(text: str) -> list[str]:
    return [line[2:].strip() for line in text.splitlines() if line.startswith("- ")]


def fragment_problems(d: dict, doc) -> list[str]:
    """What is wrong with an extension's compose fragment (`doc`: the parsed compose.yml), as scripts/stack would merge
    it into the stack: it defines one service, the description's `service.name`, under the profile ext-<id> and labelled
    suslik.extension=<id>, and at top level nothing else but the secrets of its own keys, each the file
    secrets/ext-<id>/<KEY> (state/secrets, made by stack-init.py). A fragment that names another service would merge
    into it (compose merges same-named services across files), so that is refused too. [] when it is right."""
    eid, name = d["id"], (d.get("service") or {}).get("name")
    if not isinstance(doc, dict):
        return [f"{eid}: its fragment is not a compose file"]
    out = []
    extra = set(doc) - {"services", "secrets"}
    if extra:
        out.append(f"{eid}: its fragment defines {', '.join(sorted(map(str, extra)))} (only its service and secrets)")
    services = doc.get("services") or {}
    if not isinstance(services, dict) or set(services) != {name}:
        out.append(f"{eid}: its fragment defines exactly the service {name}, not {sorted(map(str, services or []))}")
    svc = services.get(name) if isinstance(services, dict) else None
    if isinstance(svc, dict):
        if svc.get("profiles") != [f"ext-{eid}"]:
            out.append(f"{eid}: its service has the profile ext-{eid} alone")
        labels = svc.get("labels") or {}
        if isinstance(labels, list):
            labels = dict(str(x).split("=", 1) for x in labels if "=" in str(x))
        if not isinstance(labels, dict) or str(labels.get("suslik.extension")) != eid:
            out.append(f"{eid}: its service is labelled suslik.extension: {eid}")
        for ref in svc.get("secrets") or []:
            if not isinstance(ref, str) or ref not in (doc.get("secrets") or {}):
                out.append(f"{eid}: its service names a secret its fragment does not define: {str(ref)[:60]}")
    keys = set(d.get("keys") or [])
    for key, spec in (doc.get("secrets") or {}).items():
        file = spec.get("file") if isinstance(spec, dict) else None
        ok = key in keys and isinstance(spec, dict) and set(spec) == {"file"} and isinstance(file, str) \
            and file.endswith(f"/secrets/{EXT_SCOPE}{eid}/{key}")
        if not ok:
            out.append(f"{eid}: the secret {str(key)[:60]} is not one of its own key files (secrets/{EXT_SCOPE}{eid}/<KEY>)")
    return out


def store_overlaps(entries: list[dict]) -> list[str]:
    """Stores of two extensions that are the same directory, or one inside the other (registry.json's entries, with
    the paths they resolve to here). A platform part's store may hold another's (the vault holds its folders, the
    checkout its directories); nothing else may, so no extension's store reaches into another's."""
    flat = [(e["id"], e.get("place"), s["name"], os.path.normpath(s["path"])) for e in entries
            for s in e.get("stores") or [] if isinstance(s.get("path"), str)]
    out = []
    for i, (a, pa, na, xa) in enumerate(flat):
        for b, pb, nb, xb in flat[i + 1:]:
            if a == b:
                continue
            inner = None
            if xa == xb:
                inner = "is the same directory as"
            elif xb.startswith(xa.rstrip("/") + "/") and pa != "platform":
                inner = "holds"
            elif xa.startswith(xb.rstrip("/") + "/") and pb != "platform":
                inner = "is inside"
            if inner:
                out.append(f"the store {a}/{na} {inner} {b}/{nb}")
    return out


def openclaw(cat, on, routes: Mapping | None = None) -> dict:
    """The assistant's part of the descriptions (§4.8), for render-openclaw.py: `channels` {name: {enabled}} of every
    `channel` (an extension that is off switches its channel off; on leaves it to the settings), `mcp` {server: entry}
    of the extensions with `tools` that are on, from `routes` ({id: {server: entry}}: what their sign-ins give, the
    connectors proxy's routes; none are given in step 1), and `skills` {name: {enabled: true}} of the named skills of
    the extensions that are on. An extension that is off adds no MCP server and no skill switch."""
    routes = routes or {}
    out: dict = {"channels": {}, "mcp": {}, "skills": {}}
    for d in cat.extensions:
        is_on = d["id"] in on
        if d.get("channel"):
            out["channels"][d["channel"]["openclaw"]] = {"enabled": is_on}
        if not is_on:
            continue
        if d.get("tools"):
            for name, entry in (routes.get(d["id"]) or {}).items():
                out["mcp"][name] = dict(entry)
        if (d.get("skill") or {}).get("name"):
            out["skills"][d["skill"]["name"]] = {"enabled": True}
    return out


# ----------------------------------------------------------------------------- the generated files

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SOURCE_VIEWS = os.path.join(ROOT, "suslik", "connectors", "source-views.json")
DESCRIBED_HEALTH = os.path.join(ROOT, "graph-tools", "described-health.json")
CATALOG_JSON = os.path.join(ROOT, "connectors", "catalog.json")
ENUMS_JSON = os.path.join(ROOT, "connectors", "enums.json")
SCHEMA = os.path.join(ROOT, "connectors", "schema.json")


CONNECTOR_PY = os.path.join(ROOT, "scripts", "connector.py")


def key_labels(path: str = CONNECTOR_PY) -> dict[str, str]:
    """{key: label} of Settings ▸ Secrets (scripts/connector.py KEYS, a literal), read from its source and not imported:
    the connector service loads the installer and the stack when imported."""
    with open(path, encoding="utf-8") as f:
        tree = ast.parse(f.read(), path)
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == "KEYS":
            return {k: label for k, label, _ in ast.literal_eval(node.value)}
    raise ValueError(f"{path} has no KEYS")


def catalog_json(cat) -> dict:
    """connectors/catalog.json (§5, §7): the apps' bundled first paint, {v, extensions, accounts, destinations}. Each
    extension is scripts/extension_api.py's view (§6) of it as off, with no value, so the apps decode one shape; the
    keys it needs carry the labels Settings ▸ Secrets gives them."""
    import extension_api            # extension_api reads this module, so it is read here, when asked
    return extension_api.ExtensionApi(None, extension_api.Context(key_labels=key_labels())).catalog(cat)


def enums(schema: dict) -> dict:
    """connectors/enums.json: the kinds the apps decode into their own enum types, read from the schema:
    authKind, facet, state and role ($defs), and storeSeal (the stores' seal). The schedule presets of §9.6 are not
    built in step 1 and are not here."""
    defs = schema["$defs"]
    out = {name: list(defs[name]["enum"]) for name in ("authKind", "facet", "state", "role")}
    out["storeSeal"] = list(schema["properties"]["stores"]["items"]["properties"]["seal"]["enum"])
    return out


def generated(cat, root: str = ROOT) -> dict[str, str]:
    """{path: text} of the files generated from the descriptions that the images and the apps ship (under `root`)."""
    def text(data, **kw) -> str:
        return json.dumps(data, indent=2, ensure_ascii=False, **kw) + "\n"
    def at(path: str) -> str:
        return os.path.join(root, os.path.relpath(path, ROOT))
    with open(at(SCHEMA), encoding="utf-8") as f:
        schema = json.load(f)
    return {at(SOURCE_VIEWS): text(source_views(cat)), at(DESCRIBED_HEALTH): text(health_catalog(cat)),
            at(CATALOG_JSON): text(catalog_json(cat), sort_keys=True), at(ENUMS_JSON): text(enums(schema), sort_keys=True)}


def main(argv: list[str], roots=None, root: str = ROOT) -> int:
    """extension_gen.py write | check: (re)write the generated files from the checkout's descriptions, or say which
    differ (exit 1). `roots` and `root`: other descriptions and another checkout (the tests' copies)."""
    if argv not in (["write"], ["check"]):
        print("usage: extension_gen.py write|check", file=sys.stderr)
        return 2
    import connectors_registry
    stale = []
    for path, text in generated(connectors_registry.catalogue(roots or connectors_registry.Roots()), root).items():
        try:
            with open(path, encoding="utf-8") as f:
                same = f.read() == text
        except OSError:
            same = False
        if not same:
            stale.append(os.path.relpath(path, root))
            if argv == ["write"]:
                with open(path, "w", encoding="utf-8") as f:
                    f.write(text)
    if argv == ["check"] and stale:
        print("out of date (run scripts/extension_gen.py write): " + ", ".join(stale), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
