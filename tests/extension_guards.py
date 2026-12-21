# SPDX-License-Identifier: AGPL-3.0-only
"""The one extension standard's structural guards (docs: the one extension standard, §10, D22): pure functions over a
checkout `root`, each returning its findings (one line each; [] when the standard holds). None holds a list of
services, words or names: every id it checks is read from the descriptions under `root` and every kind from the
schema there, at the time it runs. What a guard may name is code: the module paths it reads, and the names of the
tables, functions and request fields it looks at.

  g1_source_tables   G1   no literal source table in the source modules (LEGACY_* tables aside: shrink_only)
  g2_branches        G2   no per-service comparison, case, membership test, key or element in the platform
  g2k_dispatchers    G2k  every case of a dispatcher on a description's kind or role is a schema enum value
  g3_jobs            G3   jobs.toml holds platform jobs only, none runs an extension's code, generated = golden
  g4_containers      G4   every fragment has the extension shape (the docker proxy's Policy); SCOPES holds no
                          key a description declares
  g5_complete        G5   descriptions load; owns exist, one owner each; stores backed or excluded; one owner per
                          namespace, prefix and setting
  g6_backup_paths    G6   backup.py holds no path under the checkout, DATA_DIR or the vault (LEGACY_PARTS aside);
                          the generated plan equals its golden
  g9_english_only    G9   no translation file beside a description; every letter of a description is Latin;
                          neither /v1/ext nor the registry takes a language
  g10_no_leak        G10  no file outside sealed/ and a destination's repository holds a secret's bytes
  shrink_only        G1, G3, G4, G6's tables against the merge base: LEGACY_*, LEGACY_PARTS, installer.MODULES,
                     jobs.toml's job names and stack/compose.yml's profiles may lose keys, never gain one
                     (SHRINK_ONLY_ALLOWED's exact names aside)
"""
from __future__ import annotations

import ast
import collections
import contextlib
import dataclasses
import functools
import importlib.util
import json
import os
import re
import shlex
import subprocess
import sys
import tomllib
import unicodedata
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for _p in (str(ROOT), str(ROOT / "scripts"), str(ROOT / "tests")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import connectors_registry as cr  # noqa: E402
import extension_gen as eg  # noqa: E402
from check_vocabularies import _js_parser, _js_string, _text  # noqa: E402
from connectors.engine import definition  # noqa: E402

SKIPPED_PREFIX = "skipped: "
SKIPPED = SKIPPED_PREFIX + "no merge base"
LEGACY = "LEGACY_"

# G1: the modules that list sources (spec §10 G1).
SOURCE_MODULES = ("scripts/sources.py", "suslik/src/sources.js", "scripts/memory_import.py", "graph-tools/graphs_api.py",
                  "scripts/healthcheck.py", "scripts/backup.py")
# G2: the integration platform, the modules that list, switch, schedule, sign in, store, feed, back up or show services
# (spec §10 G2): the gateway's connect, connectors, sources, memory import and graphs, its extension routes and their
# description reader, and the host's.
PLATFORM_MODULES = ("suslik/src/connect.js", "suslik/src/connectors.js", "suslik/src/sources.js",
                    "suslik/src/memory-import.js", "suslik/src/graphs.js", "suslik/src/extensions.js",
                    "suslik/src/connector-def.js",
                    "scripts/connector.py", "scripts/connectors_registry.py", "scripts/connectors_run.py",
                    "scripts/connectors_more.py", "scripts/extension_api.py", "scripts/extension_gen.py",
                    "scripts/sources.py", "scripts/memory_import.py", "scripts/backup.py", "scripts/installer.py",
                    "scripts/stack-init.py", "scripts/render-openclaw.py", "scripts/jobs.py", "scripts/healthcheck.py",
                    "graph-tools/graphs_api.py")
# G2: the installer's module tables. MODULES is shrink-only (G3); STATES has exactly its keys (tests/test_installer.py),
# so both lose a service's key when its switch moves to the registry (§5.3), and never gain one.
MODULE_TABLES = {"scripts/installer.py": ("MODULES", "STATES")}
# G2k: the dispatchers are found in the host's platform modules and in the engine that runs the connectors (the
# gateway's and graph-tools' kinds are a graph's or a chat's, not a description's).
ENGINE_DIR = "connectors/engine"
DISPATCH_FIELDS = ("kind", "role")          # a description's fields that dispatchers branch on (schema enums)
SIGNIN_TABLE = "HANDLERS"                   # scripts/extension_api.py: one handler per sign-in kind
DESCRIPTION_DIRS = ("connectors/catalog", "connectors/platform", "connectors/destinations")
DESCRIPTION = "connector.json"
BACKUP = "scripts/backup.py"
BACKUP_TABLE = "LEGACY_PARTS"
INSTALLER = "scripts/installer.py"
MODULES_TABLE = "MODULES"
JOBS_MODULE = "scripts/jobs.py"
ALWAYS_ON_TABLE = "ALWAYS_ON"
MANIFEST = "config/jobs.toml"
COMPOSE = "stack/compose.yml"
STACK_INIT = "scripts/stack-init.py"
# shrink_only's one sanctioned growth, the platform exception the owner approved for circles and federation
# (2026-12-15): exact names only, each with its reason. Nothing else may be added to installer.MODULES, jobs.toml's job
# names or stack/compose.yml's profiles (tests/test_extension_shrink_mutants.py widens this and must be caught).
SHRINK_ONLY_ALLOWED: dict[str, dict[str, str]] = {
    MODULES_TABLE: {
        "circles": "docs/CIRCLES.md §13 (Modules): phases 2 and 3, the front desk; platform services on networks of "
                   "their own that the extension shape cannot host, reviewed with the code like selfadmin; off by default",
        "federation": "docs/CIRCLES.md §13 (Modules): phase 4's module, Suslik-to-Suslik over MLS; off by default",
    },
    "profiles": {
        "circles": "docs/CIRCLES.md §13: the circles module's services, desk-gate, desk-core, desk-llm, desk-llm-proxy "
                   "and desk-egress",
        "experimental-circles": "docs/CIRCLES.md §13: the experimental instance's opt-in for the circles module",
        "federation": "docs/CIRCLES.md §13: the federation module's services, federation and fed-signer",
        "experimental-federation": "docs/CIRCLES.md §13: the experimental instance's opt-in for the federation module",
    },
    "jobs": {
        "desk-dirty": "docs/CIRCLES.md §13: the circles module's 1-minute check of each log's head against desk-export's mark",
        "calendar-horizon": "docs/CIRCLES.md §13: the circles module's raw calendar fetch for the day signer",
    },
}
SCOPES_TABLE = "SCOPES"
SCHEMA = "connectors/schema.json"
JOB_GOLDENS = "tests/fixtures/extensions/golden/jobs"
PLAN_GOLDENS = "tests/fixtures/extensions/golden/backup"
FIXTURE_SETTINGS = "tests/fixtures/instance.env"
PROXY = "stack/dockerproxy/proxy.py"
EXT_ROUTES = "suslik/src/extensions.js"
EXT_HANDLER = ("scripts/connector.py", "_ext")
# What the gateway's extension routes may read of a request (Express): the path's parameters, the body and the
# paired device that signed it. A language would come as a header or a query.
REQUEST_PARTS = ("params", "body", "device")
# What the host's /v1/ext handler must not read: the request's headers, its path and its query (the route's parts
# come in as `rest`, the body through _body()).
REQUEST_METADATA = ("headers", "path", "query")
# The places a backup path literal starts from: the checkout, the data directory and the vault (instance settings).
PATH_BASES = ("PROJECT_ROOT", "DATA_DIR", "VAULT_HOST_DIR")
SEALED = "sealed"
# Invented settings the fragment check renders fragments over (tests/test_extension_scopes.py uses the same shape).
FRAGMENT_ENV = {"DATA_DIR": "/srv/example/data", "VAULT_HOST_DIR": "/srv/example/vault",
                "STATE_DIR": "/srv/example/suslik/state", "PUID": "1000", "PGID": "1000",
                "MYBOT_ROOT": "/srv/example/suslik"}
FRAGMENT_ROOT = "/srv/example/data/home/.local/state/suslik/connectors"
FRAGMENT_HOME = "/home/example"
FRAGMENT_MEETINGS = "/home/example/meetings/data"


# ── the descriptions ─────────────────────────────────────────────────────────────────────────────────────────────
def roots_of(root) -> cr.Roots:
    root = Path(root)
    return cr.Roots(catalog=str(root / DESCRIPTION_DIRS[0]), platform=str(root / DESCRIPTION_DIRS[1]),
                    destinations=str(root / DESCRIPTION_DIRS[2]), custom_root=None)


def catalogue(root) -> cr.Catalogue:
    return cr.catalogue(roots_of(root))


def _every(cat) -> list[dict]:
    return cat.extensions + cat.destinations


def _job_names(d: dict) -> list[str]:
    """The jobs a description names: each run's (its job, else <id>-<run>) and the systemd units that run them."""
    out = []
    for run in d.get("runs", []):
        out.append(run.get("job") or f"{d['id']}-{run['id']}")
        out.append((run.get("legacy") or {}).get("systemd"))
    out.append((d.get("legacy") or {}).get("systemd"))
    return [j for j in out if j]


def _named(d: dict, stores: bool) -> dict[str, str]:
    """{literal: what it is} of one description: its id, its memory source, its jobs and (`stores`) its stores."""
    out = {d["id"]: f"the id of {d['id']}"}
    source = eg.memory_source(d)
    if source:
        out.setdefault(source, f"the memory source of {d['id']}")
    for job in _job_names(d):
        out.setdefault(job, f"a job of {d['id']}")
    if stores:
        for s in d.get("stores", []):
            out.setdefault(s["name"], f"a store of {d['id']}")
    return out


def described_ids(root) -> set[str]:
    """Every id, memory source id, job name and store name of every description under `root`."""
    out: set[str] = set()
    for d in _every(catalogue(root)):
        out |= set(_named(d, stores=True))
    return out


def service_names(root, stores: bool = False) -> dict[str, tuple[str, str]]:
    """{literal: (owner id, what it is)} of the services: every description but the platform's own parts, whose
    names are the platform's modules (installer.MODULES, jobs.toml's modules) and so are written in its code."""
    out: dict[str, tuple[str, str]] = {}
    for d in _every(catalogue(root)):
        if d["place"] == "platform":
            continue
        for lit, what in _named(d, stores).items():
            out.setdefault(lit, (d["id"], what))
    return out


def _schema(root) -> dict:
    return json.loads((Path(root) / SCHEMA).read_text(encoding="utf-8"))


def schema_enums(root) -> set[str]:
    """Every value of every enum (and const) in the schema."""
    out: set[str] = set()

    def walk(node):
        if isinstance(node, dict):
            for v in node.get("enum", []) or []:
                if isinstance(v, str):
                    out.add(v)
            if isinstance(node.get("const"), str):
                out.add(node["const"])
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)
    walk(_schema(root))
    return out


def _description_files(root) -> list[Path]:
    root = Path(root)
    return [p for d in DESCRIPTION_DIRS for p in sorted((root / d).glob(f"*/{DESCRIPTION}"))]


def _rel(root, path) -> str:
    return os.path.relpath(path, root)


# ── parsing ──────────────────────────────────────────────────────────────────────────────────────────────────────
def _py(root, rel: str) -> ast.Module | None:
    p = Path(root) / rel
    if not p.is_file():
        return None
    tree = ast.parse(p.read_text(encoding="utf-8"), filename=rel)
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            child._parent = parent  # type: ignore[attr-defined]
    return tree


def _js(root, rel: str):
    p = Path(root) / rel
    if not p.is_file():
        return None, b""
    src = p.read_bytes()
    parser = _js_parser()
    if parser is None:
        raise RuntimeError("tree-sitter is not installed (requirements-dev.txt)")
    return parser.parse(src).root_node, src


def _js_nodes(node):
    yield node
    for c in node.children:
        yield from _js_nodes(c)


def _str(node) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _assigned_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
        return node.targets[0].id
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
        return node.target.id
    return None


def _py_tables(tree: ast.Module) -> dict[str, ast.AST]:
    """The module's top-level assignments of a literal collection, by name."""
    out = {}
    for node in tree.body:
        name = _assigned_name(node)
        if name and isinstance(node.value, (ast.Dict, ast.List, ast.Tuple, ast.Set)):
            out[name] = node.value
    return out


def _in_py_table(node, prefix: str = LEGACY, names=()) -> bool:
    """`node` sits inside a top-level table whose name starts with `prefix` (or is one of `names`)."""
    n = node
    while n is not None:
        name = _assigned_name(n)
        if name is not None and (name.startswith(prefix) or name in names) and \
                isinstance(getattr(n, "_parent", None), ast.Module):
            return True
        n = getattr(n, "_parent", None)
    return False


def _js_declared(node, src) -> str | None:
    """The name of the variable a JS node's value is declared to, if any (the nearest declarator)."""
    n = node.parent
    while n is not None:
        if n.type == "variable_declarator":
            nm = n.child_by_field_name("name")
            return _text(nm, src) if nm is not None else None
        n = n.parent
    return None


def _js_key(node, src) -> str | None:
    if node is None:
        return None
    s = _js_string(node, src)
    if s is not None:
        return s
    return _text(node, src) if node.type == "property_identifier" else None


# ── G1 ───────────────────────────────────────────────────────────────────────────────────────────────────────────
def _py_literals(tree) -> list[tuple[ast.AST, str, str]]:
    """(node, literal, where) of every collection element and dict key that is a string."""
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            out += [(k, _str(k), "a dict key") for k in node.keys if _str(k) is not None]
        elif isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            out += [(e, _str(e), "a collection element") for e in node.elts if _str(e) is not None]
    return out


def _js_literals(node, src) -> list[tuple[object, str, str]]:
    out = []
    for n in _js_nodes(node):
        if n.type == "array":
            out += [(c, _js_string(c, src), "an array element") for c in n.named_children
                    if _js_string(c, src) is not None]
        elif n.type == "pair":
            k = _js_key(n.child_by_field_name("key"), src)
            if k is not None:
                out.append((n, k, "an object key"))
    return out


def g1_source_tables(root) -> list[str]:
    """G1: in the source modules, no literal collection element, dict key or object key that is a service's id,
    memory source or job name. A LEGACY_* table is today's not yet described ones: shrink_only keeps it shrinking."""
    names = service_names(root)
    out = []
    for rel in SOURCE_MODULES:
        if rel.endswith(".js"):
            tree, src = _js(root, rel)
            for node, lit, where in (_js_literals(tree, src) if tree is not None else []):
                if lit in names and not (_js_declared(node, src) or "").startswith(LEGACY):
                    out.append(f"{rel}:{node.start_point[0] + 1}: {where} {lit!r} is {names[lit][1]} (G1)")
            continue
        tree = _py(root, rel)
        for node, lit, where in (_py_literals(tree) if tree is not None else []):
            if lit in names and not _in_py_table(node):
                out.append(f"{rel}:{node.lineno}: {where} {lit!r} is {names[lit][1]} (G1)")
    return out


# ── G2 ───────────────────────────────────────────────────────────────────────────────────────────────────────────
def _py_branch_literals(tree) -> list[tuple[ast.AST, str, str]]:
    out = list(_py_literals(tree))
    for node in ast.walk(tree):
        if isinstance(node, ast.Compare):
            for side in [node.left, *node.comparators]:
                if _str(side) is not None:
                    out.append((side, _str(side), "a comparison with"))
        elif isinstance(node, ast.MatchValue) and _str(node.value) is not None:
            out.append((node.value, _str(node.value), "a case"))
    return out


def _js_branch_literals(node, src) -> list[tuple[object, str, str]]:
    out = list(_js_literals(node, src))
    for n in _js_nodes(node):
        if n.type == "binary_expression":
            op = n.child_by_field_name("operator")
            if op is not None and _text(op, src) in ("===", "!==", "==", "!=", "in"):
                for side in (n.child_by_field_name("left"), n.child_by_field_name("right")):
                    if side is not None and _js_string(side, src) is not None:
                        out.append((side, _js_string(side, src), "a comparison with"))
        elif n.type == "switch_case":
            v = n.child_by_field_name("value")
            if v is not None and _js_string(v, src) is not None:
                out.append((v, _js_string(v, src), "a case"))
    return out


def _exempt(cat, rel: str, owner: str) -> bool:
    """A file of the extension's own: inside its `owns`, or its directory connectors/catalog/<id>/."""
    return cat.owner_of_path(rel) == owner or rel.startswith(f"{DESCRIPTION_DIRS[0]}/{owner}/")


def g2_branches(root) -> list[str]:
    """G2: in the integration platform, no comparison, match/switch case, membership test, dict or object key or
    collection element whose literal is a service's id, memory source, job or store. A file inside that extension's
    own `owns` or connectors/catalog/<id>/ is its own code; a LEGACY_* table is shrink_only's."""
    cat = catalogue(root)
    names = service_names(root, stores=True)
    out, seen = [], set()
    for rel in PLATFORM_MODULES:
        if rel.endswith(".js"):
            tree, src = _js(root, rel)
            found = [(n.start_point[0] + 1, lit, where, (_js_declared(n, src) or "").startswith(LEGACY))
                     for n, lit, where in (_js_branch_literals(tree, src) if tree is not None else [])]
        else:
            tree = _py(root, rel)
            found = [(n.lineno, lit, where, _in_py_table(n, names=MODULE_TABLES.get(rel, ())))
                     for n, lit, where in (_py_branch_literals(tree) if tree is not None else [])]
        for line, lit, where, legacy in found:
            if lit not in names or legacy or _exempt(cat, rel, names[lit][0]) or (rel, line, lit) in seen:
                continue
            seen.add((rel, line, lit))
            out.append(f"{rel}:{line}: {where} {lit!r}, {names[lit][1]} (G2)")
    return out


def _unlined(finding: str) -> str:
    return re.sub(r":\d+:", ":", finding, count=1)


def tree_at(root, base: str, rels, dest) -> None:
    """The files and directories `rels` of `root` as they are at `base`, written under `dest` (the schema of today
    when the base has none)."""
    names = _git(root, "ls-tree", "-r", "--name-only", base, "--", *rels)
    for name in (names or "").split("\n"):
        if not name:
            continue
        blob = subprocess.run(["git", "-C", str(root), "show", f"{base}:{name}"], capture_output=True, check=True)
        path = Path(dest) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(blob.stdout)
    if not (Path(dest) / SCHEMA).exists():
        (Path(dest) / SCHEMA).parent.mkdir(parents=True, exist_ok=True)
        (Path(dest) / SCHEMA).write_bytes((Path(root) / SCHEMA).read_bytes())


def g2_shrink(root, scratch) -> tuple[list[str], list[str]]:
    """G2 against the merge base: (new, tolerated). `new`: g2_branches' findings at HEAD that the same scanner does
    not find in the base revision's files (written under `scratch`), compared without line numbers and counted (a
    tolerated literal written once more is new); [SKIPPED]
    without history. `tolerated`: the findings the base has too, which may only go."""
    base = merge_base(root)
    if base is None:
        return [SKIPPED], []
    tree_at(root, base, [*PLATFORM_MODULES, *DESCRIPTION_DIRS, SCHEMA], scratch)
    left = collections.Counter(_unlined(f) for f in g2_branches(scratch))
    new, tolerated = [], []
    for f in g2_branches(root):                     # each finding as often as the base has it; the surplus is new
        if left[_unlined(f)] > 0:
            left[_unlined(f)] -= 1
            tolerated.append(f)
        else:
            new.append(f)
    return new, tolerated


# ── G2k ──────────────────────────────────────────────────────────────────────────────────────────────────────────
def _py_field_access(node) -> bool:
    """x["kind"] / x.get("kind") (or role): a description's field a dispatcher branches on."""
    if isinstance(node, ast.Subscript) and _str(node.slice) in DISPATCH_FIELDS:
        return True
    return (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get"
            and node.args and _str(node.args[0]) in DISPATCH_FIELDS)


def _py_constants(node) -> list[ast.AST]:
    if _str(node) is not None:
        return [node]
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return [e for e in node.elts if _str(e) is not None]
    return []


def _py_dispatch_cases(tree) -> list[tuple[int, str, str]]:
    """(line, case, where) of every case of a dispatcher in a module: the literals compared with a kind/role field;
    the keys of every table indexed by one (a dict literal, its subscript assignments) and of HANDLERS; and the
    `kind`/`role` of every class (a handler's case)."""
    out, tables = [], {SIGNIN_TABLE}
    for node in ast.walk(tree):
        if isinstance(node, ast.Compare) and any(_py_field_access(s) for s in [node.left, *node.comparators]):
            for side in [node.left, *node.comparators]:
                out += [(c.lineno, _str(c), "compared with a kind or role") for c in _py_constants(side)]
        elif isinstance(node, ast.match_case) and _py_field_access(getattr(node._parent, "subject", None)):
            out += [(p.value.lineno, _str(p.value), "a case of a kind or role")
                    for p in ast.walk(node.pattern) if isinstance(p, ast.MatchValue) and _str(p.value) is not None]
        elif isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name) and _py_field_access(node.slice):
            tables.add(node.value.id)
        elif isinstance(node, ast.ClassDef):
            for stmt in node.body:
                name = _assigned_name(stmt)
                if name in DISPATCH_FIELDS and _str(stmt.value):
                    out.append((stmt.lineno, _str(stmt.value), f"the {name} of {node.name}"))
    for node in ast.walk(tree):
        name = _assigned_name(node)
        if name in tables and isinstance(node.value, ast.Dict):
            out += [(k.lineno, _str(k), f"a key of {name}") for k in node.value.keys if _str(k) is not None]
        elif isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Subscript) and isinstance(t.value, ast.Name) and t.value.id in tables \
                        and _str(t.slice) is not None:
                    out.append((t.lineno, _str(t.slice), f"a key of {t.value.id}"))
    return out


def _js_field_access(node, src) -> bool:
    if node is None:
        return False
    if node.type == "member_expression":
        prop = node.child_by_field_name("property")
        return prop is not None and _text(prop, src) in DISPATCH_FIELDS
    if node.type == "subscript_expression":
        idx = node.child_by_field_name("index")
        return idx is not None and _js_string(idx, src) in DISPATCH_FIELDS
    return False


def _js_dispatch_cases(node, src) -> list[tuple[int, str, str]]:
    out = []
    for n in _js_nodes(node):
        if n.type == "binary_expression":
            op = n.child_by_field_name("operator")
            left, right = n.child_by_field_name("left"), n.child_by_field_name("right")
            if op is not None and _text(op, src) in ("===", "!==", "==", "!=") and \
                    (_js_field_access(left, src) or _js_field_access(right, src)):
                for side in (left, right):
                    if _js_string(side, src) is not None:
                        out.append((side.start_point[0] + 1, _js_string(side, src), "compared with a kind or role"))
        elif n.type == "switch_statement":
            value = n.child_by_field_name("value")
            subject = value.named_children[0] if value is not None and value.named_children else None
            if _js_field_access(subject, src):
                for c in _js_nodes(n.child_by_field_name("body")):
                    v = c.child_by_field_name("value") if c.type == "switch_case" else None
                    if v is not None and _js_string(v, src) is not None:
                        out.append((v.start_point[0] + 1, _js_string(v, src), "a case of a kind or role"))
    return out


def dispatch_cases(root) -> list[tuple[int, str, str, str]]:
    """(line, case, where, module) of every case G2k checks."""
    engine = sorted(_rel(root, p) for p in (Path(root) / ENGINE_DIR).glob("*.py"))
    out = []
    for rel in [*(m for m in PLATFORM_MODULES if m.startswith("scripts/")), *engine]:
        tree = _py(root, rel)
        out += [(line, lit, where, rel) for line, lit, where in (_py_dispatch_cases(tree) if tree is not None else [])]
    for rel in (m for m in PLATFORM_MODULES if m.endswith(".js")):
        tree, src = _js(root, rel)
        out += [(line, lit, where, rel) for line, lit, where in (_js_dispatch_cases(tree, src) if tree is not None else [])]
    return out


def g2k_dispatchers(root) -> list[str]:
    """G2k: every case of the sign-in, facet, state and role dispatchers (found as what is compared with, switched
    on or indexed by a description's kind or role, HANDLERS's keys and the handlers' own kind) is a schema enum."""
    allowed = schema_enums(root)
    out = []
    for line, lit, where, rel in dispatch_cases(root):
        if lit and lit not in allowed:
            out.append(f"{rel}:{line}: {lit!r}, {where}, is no enum value of the schema (G2k)")
    return list(dict.fromkeys(out))


# ── G3 ───────────────────────────────────────────────────────────────────────────────────────────────────────────
def _py_table(root, rel: str, name: str, text: str | None = None):
    """A top-level literal table of a module (or of `text`), evaluated; None when there is none."""
    if text is None:
        p = Path(root) / rel
        if not p.is_file():
            return None
        text = p.read_text(encoding="utf-8")
    node = _py_tables(ast.parse(text)).get(name)
    if node is None:
        return None
    try:
        return ast.literal_eval(node)
    except ValueError:
        return None


def _manifest(root) -> dict:
    with open(Path(root) / MANIFEST, "rb") as f:
        return tomllib.load(f).get("jobs", {})


def platform_modules(root) -> set[str]:
    """installer.MODULES and the modules always on, less every description's legacy.module and every service id."""
    cat = catalogue(root)
    services = {d["id"] for d in _every(cat) if d["place"] != "platform"}
    legacy = {(d.get("legacy") or {}).get("module") for d in _every(cat)}
    return (set(_py_table(root, INSTALLER, MODULES_TABLE) or {}) |
            set(_py_set(root, JOBS_MODULE, ALWAYS_ON_TABLE))) - services - legacy


def _py_set(root, rel, name) -> set[str]:
    tree = _py(root, rel)
    for node in tree.body if tree else []:
        if _assigned_name(node) == name:
            return {e.value for e in ast.walk(node.value) if _str(e) is not None}
    return set()


def _plain(job) -> dict:
    return json.loads(json.dumps(dataclasses.asdict(job), default=sorted))


def g3_jobs(root) -> list[str]:
    """G3: every jobs.toml job belongs to a platform module, and no command runs a path inside an extension's
    `owns`; every job the descriptions generate is made (strict) and, where it has a golden, equals it. A generated
    job without a golden is accepted: a new extension's job replaces nothing, so there is no earlier entry to equal."""
    cat = catalogue(root)
    modules = platform_modules(root)
    out = []
    manifest = _manifest(root)
    for name, job in manifest.items():
        if job.get("module") not in modules:
            out.append(f"{MANIFEST}: [jobs.{name}] has the module {job.get('module')!r}, not a platform module (G3)")
        cwd = job.get("cwd", ".")
        for cmd in job.get("run", []):
            try:
                words = shlex.split(cmd)
            except ValueError:
                words = cmd.split()
            for w in words:
                path = os.path.normpath(os.path.join(cwd, w))
                owner = cat.owner_of_path(path)
                if owner:
                    out.append(f"{MANIFEST}: [jobs.{name}] runs {w}, which {owner} owns (G3)")
    refused: list[str] = []
    made = eg.jobs(cat, taken=frozenset(manifest), refused=refused)
    out += [f"generated jobs: {line} (G3)" for line in refused]
    gold = Path(root) / JOB_GOLDENS
    for name, job in made.items():
        p = gold / f"{name}.json"
        if not p.is_file():
            continue
        want = json.loads(p.read_text(encoding="utf-8"))
        got = _plain(job)
        if {k: v for k, v in got.items() if k != "module"} != {k: v for k, v in want.items() if k != "module"}:
            out.append(f"generated jobs: {name} is not its golden {_rel(root, p)} (G3)")
    return out


# ── G4 ───────────────────────────────────────────────────────────────────────────────────────────────────────────
@contextlib.contextmanager
def _environ(values: dict):
    saved = {k: os.environ.get(k) for k in values}
    os.environ.update(values)
    try:
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _load_file(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@functools.cache
def _stack_init():
    return _load_file(ROOT / STACK_INIT, "stack_init_guards")


def fragment_findings(root) -> list[str]:
    """Every catalog extension with a service: its fragment (connectors/catalog/<id>/compose.yml, a file) defines its
    own service only (extension_gen.fragment_problems), and the container compose makes of it passes the docker
    proxy's extension policy (Policy.create_ok, which hands a labelled container to extension_ok)."""
    import extension_fragments
    cat = catalogue(root)
    services = [d for d in cat.extensions if d.get("service")]
    if not services:
        return []
    proxy = _load_file(Path(root) / PROXY, "dockerproxy_guards")
    roots = roots_of(root)
    with _environ(FRAGMENT_ENV):
        entries = cr.Registry(FRAGMENT_ROOT, roots.catalog, roots=roots, modules=None, switch=None).extension_entries()
    out = []
    for d in services:
        path = Path(root) / DESCRIPTION_DIRS[0] / d["id"] / eg.FRAGMENT
        if d["place"] != "catalog" or not path.is_file() or path.is_symlink():
            out.append(f"{d['id']}: its service has no fragment of its own at {_rel(root, path)} (G4)")
            continue
        doc = extension_fragments.load(path.read_text(encoding="utf-8"), FRAGMENT_ENV)
        problems = eg.fragment_problems(d, doc)
        if not problems:
            policy = proxy.Policy("example", [FRAGMENT_ENV["MYBOT_ROOT"], FRAGMENT_ENV["VAULT_HOST_DIR"],
                                              FRAGMENT_ENV["DATA_DIR"]],
                                  realpath=lambda p: p, connectors_root=FRAGMENT_ROOT, extensions=lambda: entries,
                                  puid="1000:1000", ext_secrets=FRAGMENT_ENV["STATE_DIR"] + "/secrets")
            try:
                why = policy.create_ok(extension_fragments.create_body(doc, d["service"]["name"], "example"))
            except (KeyError, ValueError, TypeError) as e:
                why = f"its fragment cannot be read as the extension shape ({e})"
            problems = [f"{d['id']}: {why}"] if why else []
        out += [f"{line} (G4)" for line in problems]
    return out


def g4_containers(root) -> list[str]:
    """G4: every fragment has the §8.1 shape (fragment_findings); SCOPES lists no key a description declares
    (stack-init.py's declared_in_scopes over SCOPES as `root` has it). Its profiles are shrink_only's."""
    table = _py_table(root, STACK_INIT, SCOPES_TABLE) or {}
    declared = _stack_init().declared_in_scopes(catalogue(root), table=table)
    return fragment_findings(root) + [f"{STACK_INIT}: SCOPES lists {line}, which a description declares (G4)"
                                      for line in declared]


# ── G5 ───────────────────────────────────────────────────────────────────────────────────────────────────────────
UNBACKED = "is neither backed up nor excluded"


def _overlaps(a: str, b: str) -> bool:
    a, b = a.rstrip("/"), b.rstrip("/")
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


def g5_complete(root) -> list[str]:
    """G5: every description loads; every `owns` path exists and has one owner; every store is named in backup.stores
    or an exclude (or backup.none says why nothing is kept); every memory prefix and namespace, and every settings key,
    has one owner."""
    cat = catalogue(root)
    every = _every(cat)
    out = [f"{line} (G5)" for line in cat.refused]
    owns = [(d["id"], o) for d in every for o in d.get("owns", [])]
    for i, (cid, own) in enumerate(owns):
        if not (Path(root) / own.rstrip("/")).exists():
            out.append(f"{cid}: owns {own}, which does not exist (G5)")
        others = sorted({c for j, (c, o) in enumerate(owns) if j != i and _overlaps(own, o)})
        if others:
            out.append(f"{cid}: owns {own}, which {', '.join(others)} also owns (G5)")
    for d in every:
        backup = d.get("backup") or {}
        if "none" in backup:
            continue
        # a glob exclude leaves out part of a store; only one with why leaves the whole store out
        covered = set(backup.get("stores", [])) | {e["store"] for e in backup.get("exclude", []) if "why" in e}
        out += [f"{d['id']}: the store {s['name']} {UNBACKED} (G5)" for s in d.get("stores", [])
                if s["name"] not in covered]
    spaces: list[tuple[str, str, bool]] = []          # (owner, value, prefix)
    for d in every:
        mem = d.get("memory") or {}
        spaces += [(d["id"], p, True) for p in mem.get("prefixes", [])]
        spaces += [(d["id"], n, False) for n in mem.get("namespaces", [])]
        if mem.get("group"):
            spaces.append((d["id"], mem["group"], False))
    for i, (cid, v, prefix) in enumerate(spaces):
        for cid2, v2, prefix2 in spaces[i + 1:]:
            if cid2 == cid:
                continue
            same = v == v2 or (prefix2 and v.startswith(v2)) or (prefix and v2.startswith(v))
            if same:
                out.append(f"{cid} and {cid2} both own the graph's {v if len(v) <= len(v2) else v2} (G5)")
    settings: dict[str, list[str]] = {}
    for d in every:
        for s in d.get("settings", []):
            settings.setdefault(s["key"], []).append(d["id"])
    out += [f"the setting {k} is declared by {', '.join(ids)} (G5)" for k, ids in settings.items() if len(ids) > 1]
    return out


# ── G6 ───────────────────────────────────────────────────────────────────────────────────────────────────────────
class _Paths:
    """Resolves backup.py's path expressions to templates over PATH_BASES ({DATA_DIR}/x), as far as they go."""

    def __init__(self, tree):
        self.env: dict[str, str] = {}
        for node in ast.walk(tree):
            name = _assigned_name(node)
            if name and node.value is not None and name not in self.env:
                v = self.resolve(node.value)
                if v is not None:
                    self.env[name] = v

    def resolve(self, node) -> str | None:
        if isinstance(node, ast.Constant):
            return node.value if isinstance(node.value, str) else None
        if isinstance(node, ast.Name):
            return self.env.get(node.id)
        if isinstance(node, ast.Call):
            f = node.func
            if isinstance(f, ast.Attribute) and f.attr == "get" and node.args and _str(node.args[0]) in PATH_BASES:
                return "{" + _str(node.args[0]) + "}"
            if isinstance(f, ast.Attribute) and f.attr == "join" and isinstance(f.value, ast.Attribute) \
                    and f.value.attr == "path":
                parts = [self.resolve(a) for a in node.args]
                return "/".join(parts) if parts and all(p is not None for p in parts) else None
            if isinstance(f, ast.Attribute) and f.attr == "dirname" and node.args and \
                    "__file__" in ast.unparse(node.args[0]) and "dirname" in ast.unparse(node.args[0]):
                return "{PROJECT_ROOT}"
            return None
        if isinstance(node, ast.JoinedStr):
            parts = []
            for v in node.values:
                parts.append(v.value if isinstance(v, ast.Constant) else (self.resolve(v.value) or "\0"))
            return "".join(parts)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            a, b = self.resolve(node.left), self.resolve(node.right)
            return a + b if a is not None and b is not None else None
        if isinstance(node, ast.BoolOp):
            for v in node.values:
                r = self.resolve(v)
                if r is not None and _base(r):
                    return r
        return None


def _base(template: str) -> tuple[str, str] | None:
    """(base, rest) of a template that starts at one of PATH_BASES and goes below it; else None."""
    for b in PATH_BASES:
        head = "{" + b + "}"
        if template.startswith(head + "/") and "\0" not in template.split("/", 1)[0]:
            return b, template[len(head) + 1:]
    return None


def _has_literal_part(node) -> bool:
    if isinstance(node, ast.Constant):
        return isinstance(node.value, str) and bool(node.value.strip("/"))
    if isinstance(node, ast.JoinedStr):
        return any(isinstance(v, ast.Constant) and v.value.strip("/") for v in node.values)
    if isinstance(node, ast.Call):
        return any(_has_literal_part(a) for a in node.args)
    if isinstance(node, ast.BinOp):
        return _has_literal_part(node.left) or _has_literal_part(node.right)
    return False


def _store_places(cat) -> list[tuple[str, str]]:
    """(base, rest) of every described store's location under PATH_BASES (data:x, vault:x, checkout, a setting's
    default), so backup.py may name the places the descriptions give it (its staging area, the graph's data)."""
    out = []

    def add(at):
        if at == "checkout":
            out.append(("PROJECT_ROOT", ""))
        elif isinstance(at, str) and at.startswith("data:"):
            out.append(("DATA_DIR", at[5:]))
        elif isinstance(at, str) and at.startswith("vault:"):
            out.append(("VAULT_HOST_DIR", at[6:]))
        elif isinstance(at, str) and at.startswith("checkout:"):
            out.append(("PROJECT_ROOT", at[9:]))
        elif isinstance(at, dict):
            add(at.get("default"))
    for d in _every(cat):
        mine = len(out)
        for s in d.get("stores", []):
            add(s["at"])
        # the directory one description's stores share (the backup's own: its staging, keys, scratch and cache)
        for b in {b for b, _ in out[mine:]}:
            dirs = [p.split("/") for base, p in out[mine:] if base == b]
            common = os.path.commonprefix(dirs) if len(dirs) > 1 else []
            if common and common[0]:
                out.append((b, "/".join(common)))
    return out


def path_literals(root) -> list[str]:
    """backup.py's path literals under the checkout, DATA_DIR or the vault that are not a described store's place
    (nor inside one; a store that is a whole base, the checkout, licenses nothing below it), outside LEGACY_PARTS."""
    tree = _py(root, BACKUP)
    if tree is None:
        return [f"{BACKUP} is missing (G6)"]
    paths = _Paths(tree)
    places = _store_places(catalogue(root))
    out, seen = [], set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Constant, ast.JoinedStr, ast.Call, ast.BinOp)) or _in_py_table(node, BACKUP_TABLE):
            continue
        parent = getattr(node, "_parent", None)
        if isinstance(parent, (ast.JoinedStr, ast.BinOp, ast.Call, ast.FormattedValue)) and paths.resolve(parent):
            continue                                       # the outermost expression is the path
        if not _has_literal_part(node):
            continue
        t = paths.resolve(node)
        got = _base(t) if t else None
        if got is None:
            continue
        base, rest = got
        rest = rest.split("\0")[0].rstrip("/")
        if any(b == base and p and (rest == p or rest.startswith(p + "/")) for b, p in places):
            continue
        if (node.lineno, t) not in seen:
            seen.add((node.lineno, t))
            out.append(f"{BACKUP}:{node.lineno}: the path {t.replace(chr(0), '…')} is written by hand (G6)")
    return out


def _plan_settings(root, layout: str) -> dict:
    import backup as b
    import instance_settings
    values = dict(instance_settings.parse((Path(root) / FIXTURE_SETTINGS).read_text(encoding="utf-8")))
    return b.plan_settings({**values, "STACK_LAYOUT": layout, "HOME": FRAGMENT_HOME,
                            "MEETING_SYNC_DATA": FRAGMENT_MEETINGS})


def plan_differences(root, layout: str) -> list[str]:
    """The generated backup plan of the fixture installation (tests/fixtures/instance.env) against its golden
    (tests/fixtures/extensions/golden/backup/<layout>.json, today's lists before B0): the lists that differ."""
    want = json.loads((Path(root) / PLAN_GOLDENS / f"{layout}.json").read_text(encoding="utf-8"))
    legacy = _py_table(root, BACKUP, BACKUP_TABLE) or {}
    plan = eg.backup_plan(catalogue(root), layout=layout, settings=_plan_settings(root, layout),
                          extra=None).merged_with_legacy(layout, legacy)
    out = []
    for key in ("sources", "excludes", "samples", "sqlite_roots", "writer_jobs", "writer_units"):
        got = sorted(map(json.dumps, map(list, getattr(plan, key)) if key == "samples" else getattr(plan, key)))
        exp = sorted(map(json.dumps, map(list, want[key]) if key == "samples" else want[key]))
        if got != exp:
            out.append(f"the {layout} plan's {key} are not its golden (G6)")
    if layout == "hardened" and (plan.sources != want["sources"] or plan.sqlite_roots != want["sqlite_roots"]):
        out.append("the hardened plan's sources are not in its golden's order (G6)")
    return list(dict.fromkeys(out))


def g6_backup_paths(root) -> list[str]:
    """G6: backup.py writes no path by hand (path_literals) and the generated plan equals its golden, both layouts.
    LEGACY_PARTS is shrink_only's."""
    return path_literals(root) + plan_differences(root, "legacy") + plan_differences(root, "hardened")


# ── G9 ───────────────────────────────────────────────────────────────────────────────────────────────────────────
def _strings(node, where=""):
    if isinstance(node, str):
        yield where, node
    elif isinstance(node, dict):
        for k, v in node.items():
            yield f"{where}.{k}" if where else str(k), str(k)
            yield from _strings(v, f"{where}.{k}" if where else str(k))
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from _strings(v, f"{where}[{i}]")


def _foreign(text: str) -> str | None:
    """The first letter of `text` that is not in Latin script (by its Unicode name), or None."""
    for ch in text:
        if ch.isalpha() and not unicodedata.name(ch, "").startswith("LATIN"):
            return ch
    return None


# The fields of a description the apps show (§4.13): title, blurb, reads, steps[], stores[].what, settings[].label/help,
# auth[].label/steps; visible_fields adds every other schema property whose value is text, a label or steps.
VISIBLE = ("title", "blurb", "reads", "steps", "what", "label", "help")


def visible_fields(root) -> set[str]:
    """The names of the fields the apps show: VISIBLE and every schema property whose value is text, a label or
    steps."""
    shown = {"#/$defs/text", "#/$defs/label", "#/$defs/steps"}
    out: set[str] = set(VISIBLE)

    def walk(node):
        if isinstance(node, dict):
            for k, v in (node.get("properties") or {}).items():
                refs = {v.get("$ref")} | {(v.get("items") or {}).get("$ref")} if isinstance(v, dict) else set()
                if refs & shown:
                    out.add(k)
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)
    walk(_schema(root))
    return out


def _data_keys(path: Path) -> set[str]:
    try:
        text = path.read_text(encoding="utf-8")
        if path.suffix == ".json":
            doc = json.loads(text)
        elif path.suffix in (".yml", ".yaml"):
            import yaml
            doc = yaml.safe_load(text)
        elif path.suffix == ".toml":
            doc = tomllib.loads(text)
        else:
            return set()
    except (OSError, ValueError, UnicodeDecodeError):
        return set()
    except Exception:                                   # noqa: BLE001  (yaml's own errors)
        return set()
    keys: set[str] = set()

    def walk(n):
        if isinstance(n, dict):
            keys.update(map(str, n))
            for v in n.values():
                walk(v)
        elif isinstance(n, list):
            for v in n:
                walk(v)
    walk(doc)
    return keys


def _language_reads(root) -> list[str]:
    """Where a language could reach the descriptions: a request header or query read by the host's /v1/ext handler or
    the gateway's extension routes, or a parameter of the registry's reader besides its directories."""
    out = []
    rel, fn = EXT_HANDLER
    tree = _py(root, rel)
    for node in ast.walk(tree) if tree else []:
        if isinstance(node, ast.FunctionDef) and node.name == fn:
            for n in ast.walk(node):
                if isinstance(n, ast.Attribute) and n.attr in REQUEST_METADATA:
                    out.append(f"{rel}:{n.lineno}: /v1/ext reads the request's {n.attr} (G9)")
    tree, src = _js(root, EXT_ROUTES)
    for n in _js_nodes(tree) if tree is not None else []:
        if n.type == "member_expression":
            obj, prop = n.child_by_field_name("object"), n.child_by_field_name("property")
            if obj is not None and _text(obj, src) == "req" and prop is not None and _text(prop, src) not in REQUEST_PARTS:
                out.append(f"{EXT_ROUTES}:{n.start_point[0] + 1}: an extension route reads req.{_text(prop, src)} (G9)")
        elif n.type == "subscript_expression":
            obj = n.child_by_field_name("object")
            if obj is not None and _text(obj, src) == "req":
                out.append(f"{EXT_ROUTES}:{n.start_point[0] + 1}: an extension route reads req[...] (G9)")
    tree = _py(root, "scripts/connectors_registry.py")
    for node in tree.body if tree else []:
        if isinstance(node, ast.FunctionDef) and node.name == "catalogue":
            args = [a.arg for a in node.args.args + node.args.kwonlyargs]
            if args != ["roots"]:
                out.append(f"scripts/connectors_registry.py:{node.lineno}: catalogue() takes {args}, not its roots (G9)")
    return out


def g9_english_only(root) -> list[str]:
    """G9: (a) no description directory holds a translation (a data file beside connector.json with keys of the
    fields the description shows), and a language reaches neither /v1/ext nor the registry; (b) every letter of
    every description is in Latin script (by the Unicode name of its letter, never by words)."""
    fields = visible_fields(root)
    out = []
    for p in _description_files(root):
        rel = _rel(root, p)
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue                                    # G5 says it does not load
        for where, s in _strings(d):
            ch = _foreign(s)
            if ch:
                out.append(f"{rel}: {where} has {unicodedata.name(ch, hex(ord(ch)))}, not a Latin letter (G9)")
        shown = fields & set(d)
        for other in sorted(p.parent.rglob("*")):
            if other == p or not other.is_file() or "__pycache__" in other.parts:
                continue
            mirrored = _data_keys(other) & shown
            if mirrored:
                out.append(f"{_rel(root, other)} mirrors {rel}'s {', '.join(sorted(mirrored))}: a translation (G9)")
    return out + _language_reads(root)


# ── G10 ──────────────────────────────────────────────────────────────────────────────────────────────────────────
def files_holding(root, secret: bytes, skip=lambda path: False) -> list[str]:
    """Every file under `root` (links aside) whose bytes hold `secret`, relative to `root`; `skip(path)` leaves a
    directory or file out."""
    found = []
    for d, dirs, files in os.walk(root):
        dirs[:] = [x for x in dirs if not skip(os.path.join(d, x))]
        for f in files:
            p = os.path.join(d, f)
            if os.path.islink(p) or skip(p):
                continue
            with open(p, "rb") as fh:
                if secret in fh.read():
                    found.append(os.path.relpath(p, root))
    return sorted(found)


def g10_no_leak(root, secrets, repositories=()) -> list[str]:
    """G10: after a flow over a fixture installation `root`, no file outside a sealed/ directory and the destinations'
    own `repositories` holds any of `secrets`' bytes."""
    repos = [os.path.realpath(r) for r in repositories]

    def skip(path):
        real = os.path.realpath(path)
        return os.path.basename(path) == SEALED or any(real == r or real.startswith(r + os.sep) for r in repos)
    return sorted({f for s in secrets for f in files_holding(root, s, skip)})


# ── shrink-only, against the merge base ──────────────────────────────────────────────────────────────────────────
def _git(root, *args) -> str | None:
    p = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
    return p.stdout.strip() if p.returncode == 0 else None


def merge_base(root) -> str | None:
    """The commit the shrink-only tables are compared with: the merge base of SHRINK_BASE (CI: the pull request's
    base, or the push's previous head) and HEAD, else of origin/main and HEAD; None without that history."""
    given = os.environ.get("SHRINK_BASE", "").strip()
    if given and given.strip("0") and _git(root, "cat-file", "-e", f"{given}^{{commit}}") is not None:
        return _git(root, "merge-base", given, "HEAD") or given
    return _git(root, "merge-base", "origin/main", "HEAD") or None


def _at(root, base: str, rel: str) -> str | None:
    p = subprocess.run(["git", "-C", str(root), "show", f"{base}:{rel}"], capture_output=True, text=True)
    return p.stdout if p.returncode == 0 else None


def _py_keys(node) -> list[str]:
    """A table's keys: a dict's keys; a list's elements, each one's first string (an entry's id)."""
    if isinstance(node, ast.Dict):
        return [_str(k) for k in node.keys if _str(k) is not None]
    out = []
    for e in node.elts:
        first = next((_str(x) for x in ast.walk(e) if _str(x) is not None), None)
        if first is not None:
            out.append(first)
    return out


def _js_tables(text: str | bytes) -> dict[str, list[str]]:
    src = text.encode() if isinstance(text, str) else text
    out = {}
    for n in _js_nodes(_js_parser().parse(src).root_node):
        if n.type != "variable_declarator":
            continue
        name, value = n.child_by_field_name("name"), n.child_by_field_name("value")
        if name is None or value is None or value.type not in ("object", "array"):
            continue
        keys = []
        for c in value.named_children:
            if c.type == "pair":
                k = _js_key(c.child_by_field_name("key"), src)
            else:
                k = next((_js_string(x, src) for x in _js_nodes(c) if _js_string(x, src) is not None), None)
            if k is not None:
                keys.append(k)
        out[_text(name, src)] = keys
    return out


def _legacy_tables(rel: str, text: str) -> dict[str, list[str]]:
    if rel.endswith(".js"):
        return _js_tables(text)
    return {name: _py_keys(node) for name, node in _py_tables(ast.parse(text)).items()}


def legacy_parts_grown(base: dict, now: dict) -> list[str]:
    """What LEGACY_PARTS has that the base's does not: a service id, a layout of one, or a path in one."""
    out = []
    for sid, layouts in now.items():
        if sid not in base:
            out.append(sid)
            continue
        for layout, entry in layouts.items():
            if layout not in base[sid]:
                out.append(f"{sid}/{layout}")
                continue
            for key, values in entry.items():
                was = [json.dumps(v) for v in base[sid][layout].get(key, [])]
                out += [f"{sid}/{layout}/{key}: {json.dumps(v)}" for v in values if json.dumps(v) not in was]
    return out


def _profiles(text: str) -> set[str]:
    import yaml
    doc = yaml.safe_load(text) or {}
    return {str(p) for svc in (doc.get("services") or {}).values() if isinstance(svc, dict)
            for p in svc.get("profiles") or []}


def _literals_of(rel: str, text: str) -> set[str]:
    """Every string literal of a module's text (Python ast, JS tree-sitter)."""
    if rel.endswith(".js"):
        src = text.encode()
        return {s for n in _js_nodes(_js_parser().parse(src).root_node) if (s := _js_string(n, src)) is not None}
    return {n.value for n in ast.walk(ast.parse(text)) if isinstance(n, ast.Constant) and isinstance(n.value, str)}


def legacy_parts_unproven(root) -> list[str]:
    """For a LEGACY_PARTS that is new since the merge base: every path an entry contributes, resolved over the fixture
    settings of each layout, that today's lists (the goldens tests/fixtures/extensions/golden/backup/<layout>.json,
    captured from the module before LEGACY_PARTS) do not hold: `<id>/<layout>/<list>: <path>`."""
    legacy = _py_table(root, BACKUP, BACKUP_TABLE) or {}
    out = []
    for layout in ("legacy", "hardened"):
        want = json.loads((Path(root) / PLAN_GOLDENS / f"{layout}.json").read_text(encoding="utf-8"))
        settings = _plan_settings(root, layout)
        for sid, layouts in legacy.items():
            if layout not in layouts:
                continue
            part = eg._legacy_part(layouts[layout], settings)
            for key, got, have in (("sources", part.sources, want["sources"]),
                                   ("exclude", part.excludes, want["excludes"]),
                                   ("sqlite", part.sqlite_roots, want["sqlite_roots"]),
                                   ("check", [list(s) for s in part.samples], [list(s) for s in want["samples"]])):
                out += [f"{sid}/{layout}/{key}: {json.dumps(v)}" for v in got if v not in have]
    return out


def shrink_only(root) -> list[str]:
    """The tables that may only shrink, each against the same table at the merge base: every LEGACY_* table of the
    source and platform modules, installer.MODULES, jobs.toml's job names and stack/compose.yml's profiles.
    A LEGACY_* table with no counterpart at the base (its own name, or the name it was renamed from, without LEGACY_)
    is new: each of its keys is a finding unless the module at the base already has it as a literal (it moved; it did
    not come). LEGACY_PARTS is compared to the path; a new one must hold only paths of today's lists (its goldens,
    legacy_parts_unproven). Without history: [SKIPPED]."""
    base = merge_base(root)
    if base is None:
        return [SKIPPED]
    root = Path(root)
    out: list[str] = []
    for rel in dict.fromkeys([*SOURCE_MODULES, *PLATFORM_MODULES]):
        p = root / rel
        if not p.is_file():
            continue
        now = _legacy_tables(rel, p.read_text(encoding="utf-8"))
        old_text = _at(root, base, rel)
        old = _legacy_tables(rel, old_text) if old_text is not None else {}
        for name, keys in now.items():
            if not name.startswith(LEGACY):
                continue
            if name == BACKUP_TABLE and rel == BACKUP:
                was = _py_table(root, rel, name, old_text) if old_text is not None else None
                grown = legacy_parts_unproven(root) if was is None else \
                    legacy_parts_grown(was, _py_table(root, rel, name) or {})
                out += [f"{rel} {name} grew since the merge base: {g}" for g in grown]
                continue
            was = old.get(name, old.get(name[len(LEGACY):]))
            if was is None:
                literals = _literals_of(rel, old_text) if old_text is not None else set()
                out += [f"{rel} {name} is new since the merge base and grew: {k}" for k in keys if k not in literals]
                continue
            out += [f"{rel} {name} grew since the merge base: {k}" for k in keys if k not in was]
    old_text = _at(root, base, INSTALLER)
    if old_text is not None:
        was = set(_py_table(root, INSTALLER, MODULES_TABLE, old_text) or {})
        out += [f"{INSTALLER} {MODULES_TABLE} grew since the merge base: {k}"
                for k in (_py_table(root, INSTALLER, MODULES_TABLE) or {})
                if k not in was and k not in SHRINK_ONLY_ALLOWED[MODULES_TABLE]]
    old_text = _at(root, base, MANIFEST)
    if old_text is not None:
        was = set(tomllib.loads(old_text).get("jobs", {}))
        out += [f"{MANIFEST} job names grew since the merge base: {k}" for k in _manifest(root)
                if k not in was and k not in SHRINK_ONLY_ALLOWED["jobs"]]
    old_text = _at(root, base, COMPOSE)
    if old_text is not None:
        was = _profiles(old_text)
        out += [f"{COMPOSE} profiles grew since the merge base: {k}"
                for k in sorted(_profiles((root / COMPOSE).read_text(encoding="utf-8")) - was)
                if k not in SHRINK_ONLY_ALLOWED["profiles"]]
    return out


STRUCTURAL = (g1_source_tables, g2_branches, g2k_dispatchers, g3_jobs, g4_containers, g5_complete, g6_backup_paths,
              g9_english_only)
