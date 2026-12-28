# SPDX-License-Identifier: AGPL-3.0-only
"""Load and check a connector definition (connector.json) before anything runs it.

Two layers, both here and both mirrored by the gateway (suslik/src/connector-def.js) so a
definition the app accepts is one the engine runs:

  - the schema (connectors/schema.json, JSON Schema draft 2020-12): walked by a small validator of
    the keywords the schema uses, because the sandbox image has no jsonschema package;
  - the rules a schema cannot say: every URL is https on 443 and inside `domains`, no IP literals
    or private names, schedules between 30 minutes and 7 days, fetch references resolve, catalog
    and custom fields stay on their side, and no list of words hides in a definition (the
    vocabulary rule, docs/NO_VOCABULARIES.md, applies to definitions too);
  - and, for the one extension standard, where a description is read (`place`: the catalog, the
    platform's own parts, a backup destination or the owner's own), which kinds belong there, and
    that every name a description uses for one of its own runs or stores resolves. What the rules
    need to know about fields (catalog-only, platform, destination-only, hosted outside the
    engine, a reference, a pattern a person's input is matched against) is an annotation in the
    schema, so no list of field names lives in code.

Reasons are plain sentences that name the field, because they are shown to the owner when the
assistant proposes a connector."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from connectors.engine import template
from connectors.engine.wordlike import MIN_WORDS, wordlike

SCHEMA_PATH = Path(__file__).resolve().parent.parent / "schema.json"
CUSTOM_PREFIX = "my-"
PATTERN_MAX = 200                               # a field's pattern is checked against what the owner pastes: keep it small
EVERY_MIN_MINUTES = 30
EVERY_MAX_MINUTES = 7 * 24 * 60
RUN_EVERY_MIN_MINUTES = 1                       # a catalog run's schedule.every; the owner's own: EVERY_MIN_MINUTES
# An add-on that reads only mail (its gmail input, nothing else) may run as often as every 30 seconds: a run reads only
# the mail that came since the last, so a short interval is cheap. Every other add-on keeps EVERY_MIN_MINUTES.
ADDON_FAST_MIN_SECONDS = 30
FAST_INPUTS = ("gmail",)
# Top-level names that end a host name only on a private network: never reachable through the
# egress proxy, so never allowed in a definition.
PRIVATE_SUFFIXES = ("local", "internal", "localhost")
# Pieces of a template a list of words would be written as ("a, b, c and d", "a|b|c|d").
_LIST_SEPARATORS = re.compile(r"[,;|.:!?]")
_HOST = re.compile(r"^[a-z0-9.-]+$")
_EVERY = re.compile(r"^([0-9]+)([mhd])$")
_DURATION = re.compile(r"^([0-9]+)([smhd])$")
_UNIT_MINUTES = {"m": 1, "h": 60, "d": 24 * 60}


class Invalid(Exception):
    """A definition the engine refuses; `reasons` are plain sentences, one per problem."""

    def __init__(self, reasons: list[str]):
        super().__init__("; ".join(reasons))
        self.reasons = reasons


def _schema() -> dict:
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


_SCHEMA = _schema()
# The facets an extension can have (§3) and the places a description is read at, in the schema's order.
FACETS: tuple[str, ...] = tuple(_SCHEMA["$defs"]["facet"]["enum"])
PLACES: tuple[str, ...] = tuple(_SCHEMA["$defs"]["place"]["enum"])
# What an add-on may read (slack, vault, gmail, …): each comes with samples/<input>.json, so every list of an add-on's
# files is made from this one.
ADDON_INPUTS: tuple[str, ...] = tuple(_SCHEMA["$defs"]["addon"]["properties"]["inputs"]["items"]["properties"])


def facets(d: dict) -> list[str]:
    """The facets `d` has, in the schema's order: each is a top-level field of the facet's name, or the
    kind the schema's x-facets says stands for one (mcp: tools, keys: skill, destination)."""
    aliases = _SCHEMA["properties"]["kind"]["x-facets"]
    have = {k for k in d if k in FACETS}
    if d.get("kind") in aliases:
        have.add(aliases[d["kind"]])
    return [f for f in FACETS if f in have]


def kind_of(d: dict) -> str:
    """The kind `d` states, else the one the schema's x-facets gives for its first facet that has one (a description
    with a `tools` field is of kind mcp), else fetch."""
    if d.get("kind"):
        return d["kind"]
    aliases = {facet: kind for kind, facet in _SCHEMA["properties"]["kind"]["x-facets"].items()}
    if "fetch" not in d and "adapter" not in d:
        for f in facets(d):
            if f in aliases:
                return aliases[f]
    return "fetch"


def _where(path: str) -> str:
    return path or "the definition"


def _child(path: str, key: str) -> str:
    return f"{path}.{key}" if path else key


# ── the schema walker ────────────────────────────────────────────────────────────────────────────
class _Types:
    """One check per JSON Schema type, dispatched by the type's name: each returns None when the
    value has that type, else how to say what was expected."""

    @staticmethod
    def string(v):
        return None if isinstance(v, str) else "text"

    @staticmethod
    def integer(v):
        whole = (isinstance(v, int) and not isinstance(v, bool)) or (isinstance(v, float) and v.is_integer())
        return None if whole else "a whole number"

    @staticmethod
    def number(v):
        return None if isinstance(v, (int, float)) and not isinstance(v, bool) else "a number"

    @staticmethod
    def boolean(v):
        return None if isinstance(v, bool) else "true or false"

    @staticmethod
    def object(v):
        return None if isinstance(v, dict) else "an object"

    @staticmethod
    def array(v):
        return None if isinstance(v, list) else "a list"


def _pattern_ok(pattern: str, s: str) -> bool:
    """JSON Schema's (ECMAScript) reading of a pattern: unanchored search, and `$` only at the very
    end (Python's `$` would also match before a final newline)."""
    m = re.search(pattern, s)
    return bool(m) and (not pattern.endswith("$") or m.end() == len(s))


def _length(s: str) -> int:
    return len(s)  # code points, as the twin counts them


class _Walker:
    def __init__(self, schema: dict):
        self.root = schema
        self.reasons: list[str] = []
        self.templates: list[tuple[str, str]] = []  # (path, text) of every string marked x-template
        self.refs: list[tuple[str, str, dict]] = []  # (path, name, x-refers) of every name that must resolve
        self.regexes: list[tuple[str, str]] = []    # (path, pattern) of every string marked x-regex
        self.catalog: list[str] = []                # paths of nested fields and shapes marked x-catalog
        self.paths: list[tuple[str, str]] = []      # (path, value) of every string marked x-path

    def _lists(self) -> tuple[list, ...]:
        return self.templates, self.refs, self.regexes, self.catalog, self.paths

    def _found(self) -> tuple[int, ...]:
        return tuple(len(found) for found in self._lists())

    def _forget(self, saved: tuple[int, ...]) -> None:
        """Drop what a shape that did not match recorded."""
        for found, n in zip(self._lists(), saved):
            del found[n:]

    def resolve(self, node: dict) -> dict:
        while "$ref" in node:
            ref = node["$ref"]
            target = self.root
            for part in ref.lstrip("#/").split("/"):
                target = target[part]
            node = {**target, **{k: v for k, v in node.items() if k != "$ref"}}
        return node

    def check(self, node: dict, value, path: str, out: list[str]) -> None:
        node = self.resolve(node)
        where = _where(path)
        if "const" in node and value != node["const"]:
            out.append(f"{where} must be {json.dumps(node['const'])}.")
            return
        if "enum" in node and value not in node["enum"]:
            out.append(f"{where} must be one of: {', '.join(map(str, node['enum']))}.")
            return
        if "type" in node:
            expected = getattr(_Types, node["type"])(value)
            if expected:
                out.append(f"{where} must be {expected}.")
                return
        if isinstance(value, str):
            self.string(node, value, path, out)
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            if "minimum" in node and value < node["minimum"]:
                out.append(f"{where} must be at least {node['minimum']}.")
            if "maximum" in node and value > node["maximum"]:
                out.append(f"{where} must be at most {node['maximum']}.")
        elif isinstance(value, list):
            self.array(node, value, path, out)
        elif isinstance(value, dict):
            self.object(node, value, path, out)
        if "oneOf" in node:
            self.one_of(node["oneOf"], value, path, out)

    def string(self, node, value, path, out):
        where = _where(path)
        n = _length(value)
        if "minLength" in node and n < node["minLength"]:
            out.append(f"{where} must not be empty." if node["minLength"] == 1
                       else f"{where} must be at least {node['minLength']} characters long.")
        if "maxLength" in node and n > node["maxLength"]:
            out.append(f"{where} must be at most {node['maxLength']} characters long.")
        if "pattern" in node and not _pattern_ok(node["pattern"], value):
            shown = json.dumps(value[:80], ensure_ascii=False)
            out.append(f"{where} must be {node['x-form']} (it is {shown})." if "x-form" in node
                       else f"{where} is not in the form it must have (it is {shown}).")
        if node.get("x-template"):
            self.templates.append((path, value))
        if "x-refers" in node:
            self.refs.append((path, value, node["x-refers"]))
        if node.get("x-regex"):
            self.regexes.append((path, value))
        if node.get("x-path"):
            self.paths.append((path, value))

    def array(self, node, value, path, out):
        where = _where(path)
        if "minItems" in node and len(value) < node["minItems"]:
            out.append(f"{where} must hold at least {node['minItems']} item{'s' * (node['minItems'] != 1)}.")
        if "maxItems" in node and len(value) > node["maxItems"]:
            out.append(f"{where} may hold at most {node['maxItems']} items.")
        if not node.get("x-identifiers"):
            words_in_list(value, path, out)
        if "items" in node:
            for i, item in enumerate(value):
                self.check(node["items"], item, f"{path}[{i}]", out)

    def object(self, node, value, path, out):
        where = _where(path)
        if "maxProperties" in node and len(value) > node["maxProperties"]:
            out.append(f"{where} may hold at most {node['maxProperties']} entries.")
        for key in node.get("required", []):
            if key not in value:
                out.append(f"{_child(path, key)} is required.")
        props = node.get("properties", {})
        extra = node.get("additionalProperties", True)
        for key, item in value.items():
            if "propertyNames" in node:
                self.check(node["propertyNames"], key, f"{_child(path, key)} (its name)", out)
            if key in props:
                if path and self.resolve(props[key]).get("x-catalog"):
                    self.catalog.append(_child(path, key))
                self.check(props[key], item, _child(path, key), out)
            elif extra is False:
                out.append(f"{_child(path, key)} is not a field a connector definition has.")
                scan_words(item, _child(path, key), out)
            elif isinstance(extra, dict):
                self.check(extra, item, _child(path, key), out)

    def one_of(self, branches, value, path, out):
        results = []
        for b in branches:
            errs: list[str] = []
            saved = self._found()
            self.check(b, value, path, errs)
            if errs:
                self._forget(saved)
            results.append(errs)
        passing = [r for r in results if not r]
        if len(passing) == 1:
            if self.resolve(branches[results.index(passing[0])]).get("x-catalog"):
                self.catalog.append(path)
            return
        if passing:
            out.append(f"{_where(path)} matches more than one shape it may take.")
            return
        # Name the branch the value means by the constants it requires (auth's `kind`), and report its problems.
        # An optional constant (oauth2's client) does not pick a branch: a value without it still means that one.
        consts: dict[str, list] = {}
        meant = []
        for b, errs in zip(branches, results):
            node = self.resolve(b)
            props = node.get("properties", {})
            fixed = {k: self.resolve(p)["const"] for k, p in props.items()
                     if k in node.get("required", []) and "const" in self.resolve(p)}
            for k, c in fixed.items():
                consts.setdefault(k, []).append(c)
            if fixed and isinstance(value, dict) and all(value.get(k) == c for k, c in fixed.items()):
                meant.append(errs)
        if len(meant) == 1:
            out.extend(meant[0])
        elif consts:
            for k, cs in consts.items():
                out.append(f"{_child(path, k)} must be one of: {', '.join(map(str, cs))}.")
        else:
            # Without constants, the value means the one shape of its type whose fields it uses.
            fitting = [errs for b, errs in zip(branches, results) if self._fits(self.resolve(b), value)]
            if len(fitting) == 1:
                out.extend(fitting[0])
            else:
                out.append(f"{_where(path)} does not match any shape it may take.")

    @staticmethod
    def _fits(node: dict, value) -> bool:
        if "type" in node and getattr(_Types, node["type"])(value):
            return False
        return not isinstance(value, dict) or set(value) <= set(node.get("properties", {}))


# ── word lists ───────────────────────────────────────────────────────────────────────────────────
def words_in_list(items: list, path: str, out: list[str]) -> None:
    """A list holding MIN_WORDS word-like strings is a vocabulary, in a definition as in code."""
    words = [s for s in items if isinstance(s, str) and wordlike(s)]
    if len(words) >= MIN_WORDS:
        out.append(f"{_where(path)} is a list of words ({', '.join(words[:6])}); a connector says what it "
                   "fetches, it does not classify by lists of words (docs/NO_VOCABULARIES.md).")


def words_in_template(text: str, path: str, out: list[str]) -> None:
    """A template that spells out a list of words ("sunny, cloudy, rainy, windy") is one too."""
    words = [p.strip() for p in _LIST_SEPARATORS.split(text) if wordlike(p)]
    if len(words) >= MIN_WORDS:
        out.append(f"{_where(path)} spells out a list of words ({', '.join(words[:6])}); templates say "
                   "what was fetched, they do not hold lists of words (docs/NO_VOCABULARIES.md).")


def scan_words(value, path: str, out: list[str]) -> None:
    """Every list inside a value the schema does not describe (an unknown field)."""
    if isinstance(value, list):
        words_in_list(value, path, out)
        for i, item in enumerate(value):
            scan_words(item, f"{path}[{i}]", out)
    elif isinstance(value, dict):
        for k, item in value.items():
            scan_words(item, _child(path, k), out)


# ── hosts and URLs ───────────────────────────────────────────────────────────────────────────────
def host_allowed(host: str, domains: list[str]) -> bool:
    """`host` is one of `domains`: an exact name, or exactly one label under a `*.` wildcard."""
    host = host.lower().rstrip(".")
    for d in domains:
        d = d.lower()
        if d.startswith("*."):
            label, dot, rest = host.partition(".")
            if dot and label and rest == d[2:]:
                return True
        elif host == d:
            return True
    return False


def _private(host: str) -> bool:
    return host.rsplit(".", 1)[-1] in PRIVATE_SUFFIXES


def _ip_like(host: str) -> bool:
    """Every top-level domain starts with a letter; a host whose last label does not (1.2.3.4,
    0x7f.1, [::1]) is an address however it is spelled."""
    last = host.rsplit(".", 1)[-1]
    return host.startswith("[") or not last[:1].isalpha() or not last[:1].isascii()


def url_host(url: str, path: str, out: list[str]) -> str | None:
    """The host of an https URL on port 443, or None after saying why it is refused."""
    where = _where(path)
    if not url.startswith("https://"):
        out.append(f"{where} must start with https:// ({url[:80]}).")
        return None
    rest = url[len("https://"):]
    authority = re.split(r"[/?#]", rest, maxsplit=1)[0]
    if "@" in authority:
        out.append(f"{where} must not carry a user name or password.")
        return None
    host, port = authority, ""
    if not host.startswith("[") and ":" in host:
        host, _, port = host.rpartition(":")
    host = host.lower()
    if port and port != "443":
        out.append(f"{where} uses port {port}; connectors reach the internet on port 443 only.")
        return None
    if _ip_like(host) or ":" in host:
        out.append(f"{where} names an IP address ({host}); a connector names its hosts.")
        return None
    if not host or not _HOST.match(host) or "." not in host:
        out.append(f"{where} has no host name written out ({authority[:80]}).")
        return None
    if _private(host):
        out.append(f"{where} names {host}, a private network name.")
        return None
    return host


def _check_url(url: str, path: str, domains: list[str], out: list[str]) -> None:
    host = url_host(url, path, out)
    if host is not None and not host_allowed(host, domains):
        out.append(f"{path}: {host} is outside the connector's domains ({', '.join(domains) or 'none'}).")


_BRACES = re.compile(r"\{(\d+)(,(\d*))?\}")


def _quantifier(p: str, i: int) -> tuple[int, bool] | None:
    """(length, repeats) of the quantifier at p[i], or None. It repeats when it allows more than one (+, *, {2,}, {1,5})."""
    if p[i] in "*+":
        return 1, True
    if p[i] == "?":
        return 1, False
    m = _BRACES.match(p, i)
    if not m:
        return None
    unbounded = m.group(2) is not None and m.group(3) == ""
    top = int(m.group(3)) if m.group(3) else int(m.group(1))
    return m.end() - i, unbounded or top > 1


def slow_pattern(p: str) -> bool:
    """A pattern that can take exponential time on a hostile input: a group that repeats and itself repeats or chooses
    between options ((a+)+, (a|a)*, (a*)*). Found by the pattern's structure (groups, quantifiers), not by a list of
    patterns. Conservative: a repeated group that chooses is refused even when its options do not overlap."""
    stack: list[list[bool]] = []
    cur = [False, False]                       # [repeats inside, chooses inside] of the group being read
    last: list[bool] | None = None             # the group just closed: a quantifier now applies to it
    i = 0
    while i < len(p):
        c = p[i]
        if c == "\\":
            i, last = i + 2, None
        elif c == "[":
            i += 1
            while i < len(p) and p[i] != "]":
                i += 2 if p[i] == "\\" else 1
            i, last = i + 1, None
        elif c == "(":
            stack.append(cur)
            cur, last = [False, False], None
            i += 1
            if p.startswith("?", i):
                i += 2
                if p[i - 1:i] == "<" and p[i:i + 1] not in ("=", "!"):
                    i = p.find(">", i) + 1 or len(p)
        elif c == ")":
            closed, cur = cur, (stack.pop() if stack else [False, False])
            cur[0] = cur[0] or closed[0]
            i, last = i + 1, closed
        elif c == "|":
            cur[1] = True
            i, last = i + 1, None
        else:
            q = _quantifier(p, i) if c in "*+?{" else None
            if q is None:
                i, last = i + 1, None
                continue
            size, repeats = q
            if repeats:
                if last is not None and (last[0] or last[1]):
                    return True
                cur[0] = True
            i += size
            if p[i:i + 1] in ("?", "+"):
                i += 1
            last = None
    return False


# ── the rules a schema cannot say ────────────────────────────────────────────────────────────────
def _every_minutes(every: str) -> int | None:
    m = _EVERY.match(every)
    return int(m.group(1)) * _UNIT_MINUTES[m.group(2)] if m else None


def addon_every_seconds(every: str) -> int | None:
    """An add-on's schedule.every in seconds (30s, 5m, 6h, 1d), or None when it is not one."""
    m = _DURATION.match(every)
    if not m:
        return None
    return int(m.group(1)) * (1 if m.group(2) == "s" else 60 * _UNIT_MINUTES[m.group(2)])


def _marked(props: dict, annotation: str) -> list[str]:
    """The top-level fields the schema marks with `annotation` (x-catalog, x-custom, x-engine)."""
    return [k for k, p in props.items() if p.get(annotation)]


def namespace_for(cid: str) -> str:
    """The memory namespace a connector owns: cx_ and its id, dashes as underscores."""
    return "cx_" + cid.replace("-", "_")


def group_reason(cid: str) -> str:
    """Why a memory.group other than the connector's own is refused (the same words in connector-def.js). The group
    is what the memory removal, the sources page and the feeder's state are keyed by: a connector writing into
    another's would be removed, shown and fed as that one."""
    return f"memory.group must be {namespace_for(cid)}: a connector's memory namespace is cx_ and its own id."


def _join(names: list[str]) -> str:
    """a, b and c."""
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


# A run's cron line: minute hour * * weekday, as the scheduler reads it (scripts/jobs.py parse_cron). Per field:
# its name, its bounds, and the highest number it takes (a weekday's 7 is Sunday again).
_CRON_FIELDS = (("the minute", 0, 59, 59), ("the hour", 0, 23, 23), None, None, ("the weekday", 0, 6, 7))
_CRON_PART = re.compile(r"^(\*|[0-9]+(?:-[0-9]+)?)(?:/([0-9]+))?$")


def _cron_field_ok(spec: str, lo: int, hi: int, top: int) -> bool:
    for part in spec.split(","):
        m = _CRON_PART.match(part)
        if not m or (m.group(2) is not None and int(m.group(2)) < 1):
            return False
        if m.group(1) != "*":
            a, _, b = m.group(1).partition("-")
            a, b = int(a), int(b) if b else (hi if m.group(2) else int(a))
            if not (lo <= a <= top and lo <= b <= top and a <= b):
                return False
    return True


def _cron_reason(line: str, where: str) -> str | None:
    """Why a run's cron line cannot be scheduled, or None (the same words in connector-def.js)."""
    f = line.split()
    if len(f) != 5:
        return None                                  # the schema's pattern says so
    if f[2] != "*" or f[3] != "*":
        return (f"{where} is \"{line}\"; its day of the month and its month must be *: a run fires by minute, hour "
                "and weekday.")
    for spec, rule in zip(f, _CRON_FIELDS):
        if rule and not _cron_field_ok(spec, rule[1], rule[2], rule[3]):
            return (f"{where} is \"{line}\"; {rule[0]} must be *, a number, a range or a step, each within "
                    f"{rule[1]}-{rule[2]}.")
    return None


def _run_minutes(every: str) -> float | None:
    m = _DURATION.match(every)
    if not m:
        return None
    n = int(m.group(1))
    return n / 60 if m.group(2) == "s" else n * _UNIT_MINUTES[m.group(2)]


def _climbs(path: str) -> bool:
    """A relative path, or a location's part after data: or vault:, that steps out of where it is rooted."""
    return any(part in (".", "..") for part in path.split(":", 1)[-1].split("/"))


def _check_pattern(pattern: str, where: str, out: list[str]) -> None:
    """A pattern matched against what a person types or a service prints: a regular expression, small, and
    quick to check on a hostile input."""
    try:
        re.compile(pattern)
    except re.error as e:
        out.append(f"{where} is not a regular expression ({e}).")
        return
    if len(pattern) > PATTERN_MAX:
        out.append(f"{where} is longer than {PATTERN_MAX} characters.")
    elif slow_pattern(pattern):
        out.append(f"{where} could take very long to check: a part that repeats must not itself repeat or "
                   f"choose between options (it is {json.dumps(pattern[:80], ensure_ascii=False)}).")


def _extension_rules(d: dict, custom: bool, walker: "_Walker", base_dir: Path | None, out: list[str]) -> None:
    """The one extension standard's rules: names resolve, paths stay inside, schedules and grants hold."""
    for path, name, ref in walker.refs:
        have = {e.get(ref["by"]) for e in d.get(ref["in"], []) if isinstance(e, dict)}
        if name not in have:
            out.append(f"{path} names '{name}', which is not the {ref['by']} of any entry in {ref['in']}.")
    for ref in [v["x-refers"] for v in walker.root["$defs"].values() if "x-refers" in v]:
        seen: set[str] = set()
        for i, e in enumerate(d.get(ref["in"], [])):
            if e[ref["by"]] in seen:
                out.append(f"{ref['in']}[{i}].{ref['by']} '{e[ref['by']]}' is used twice; each entry in {ref['in']} "
                           f"has its own {ref['by']}.")
            seen.add(e[ref["by"]])
    for path, value in walker.paths:
        if _climbs(value):
            out.append(f"{path} climbs out of its directory (a part of it is . or ..).")
    for path, value in walker.regexes:
        _check_pattern(value, path, out)

    floor = EVERY_MIN_MINUTES if custom else RUN_EVERY_MIN_MINUTES
    jobs_of: dict[str, int] = {}
    for i, r in enumerate(d.get("runs", [])):
        schedule = r.get("schedule", {})
        every = schedule.get("every")
        minutes = None if every is None else _run_minutes(every)
        if minutes is not None and minutes < floor:
            out.append(f"runs[{i}].schedule.every is {every}; it must be at least {floor}m.")
        if "cron" in schedule and "every" in schedule:
            out.append(f"runs[{i}].schedule has both cron and every: a run keeps one clock, and on may go with "
                       "either.")
        for j, line in enumerate(schedule.get("cron", [])):
            why = _cron_reason(line, f"runs[{i}].schedule.cron[{j}]") if isinstance(line, str) else None
            if why:
                out.append(why)
        job = r.get("job") or f"{d.get('id')}-{r.get('id')}"
        if any(x.get("id") == r.get("id") for x in d["runs"][:i]):
            continue                                 # an id used twice is said above
        if job in jobs_of:
            out.append(f"runs[{i}] has the job name {job}, as runs[{jobs_of[job]}] has: each run has its own job.")
        jobs_of.setdefault(job, i)

    for i, e in enumerate(d.get("egress", [])):
        if "tls" in e and _private(e["tls"]):
            out.append(f"egress[{i}].tls names {e['tls']}, a private network name.")
        if "tcp" in e and base_dir is not None and not (base_dir / f"{e['tcp']}.json").is_file():
            out.append(f"egress[{i}].tcp names the range set '{e['tcp']}', but there is no {e['tcp']}.json next to "
                       "the description.")

    backup = d.get("backup")
    if backup is not None:
        if "stores" in backup and "none" in backup:
            out.append("backup has both stores and none: it names what is kept, or says why nothing is.")
        elif "stores" not in backup and "none" not in backup:
            out.append("backup needs stores, or none saying in one sentence why nothing is kept.")
        for i, c in enumerate(backup.get("check", [])):
            if c.get("is") == "counts" and backup.get("consistency") != "snapshot":
                out.append(f"backup.check[{i}] is counts, which only a snapshot's copy is checked by: consistency "
                           "must be snapshot.")
        for i, e in enumerate(backup.get("exclude", [])):
            if ("glob" in e) == ("why" in e):
                out.append(f"backup.exclude[{i}] has a glob inside its store, or why the whole store is left out "
                           "(one of the two).")
            elif "why" in e and e.get("store") in backup.get("stores", []):
                out.append(f"backup.exclude[{i}] leaves out the whole store {e.get('store')}, which backup.stores "
                           "names.")

    if "adapterModules" in d and "adapter" not in d:
        out.append("adapterModules names what an adapter imports: it needs adapter.")

    tools = d.get("tools")
    if tools is not None:
        if "service" in tools and "upstream" in tools:
            out.append("tools has both service and upstream: the MCP server is the extension's own service or one "
                       "https upstream.")
        elif "service" not in tools and "upstream" not in tools:
            out.append("tools needs service or upstream: where the assistant reaches the MCP server.")
        if "upstream" in tools:
            url_host(tools["upstream"], "tools.upstream", out)

    memory = d.get("memory")
    if memory is not None:
        if "source" in memory:
            if "group" in memory or "kind" in memory:
                out.append("memory has both source and group or kind: an engine connector gives group and kind, "
                           "a catalog extension gives source.")
        else:
            for key in ("group", "kind"):
                if key not in memory:
                    out.append(f"memory.{key} is required.")
        if "source" in memory and (d.get("legacy") or {}).get("module"):
            if "default" not in memory:
                out.append(LEGACY_DEFAULT_REQUIRED)
            elif memory["default"] != "carry":
                out.append(LEGACY_DEFAULT_CARRY)

    for i, a in enumerate(d.get("auth", [])):
        if a["kind"] == "keys" and "keys" not in d:
            out.append("keys is required for an auth of kind 'keys': the names of the secrets it needs.")
        if a["kind"] == "embedded-web":
            url_host(a["url"], f"auth[{i}].url", out)
    if "url" in d.get("price", {}):
        url_host(d["price"]["url"], "price.url", out)


# A service that already runs somewhere (legacy.module) keeps the memory its owner has: D25, G11.
LEGACY_DEFAULT_REQUIRED = ("memory.default is required with legacy.module: carry keeps the memory a running "
                           "installation has.")
LEGACY_DEFAULT_CARRY = ("memory.default must be carry with legacy.module: a service that is already running keeps "
                        "its memory.")


# Fields an add-on does not have beside its `addon` block: it does one thing, and Suslik's readers and writers
# are its only way to data (docs/modules/connectors.md "Add-ons").
ADDON_NOT_WITH = ("fetch", "episodes", "facts", "adapter", "transform", "upload", "tools", "memory", "brief")


def _addon_rules(d: dict, out: list[str]) -> None:
    """What the schema cannot say about an add-on: one schedule, one source or place per entry, a recipe's shape,
    and that only an add-on that names its hosts may hold a key (the key goes nowhere else)."""
    a = d["addon"]
    for key in ADDON_NOT_WITH:
        if key in d:
            out.append(f"{key} has no place beside addon: an add-on reads through its inputs and writes through its outputs.")
    s = a["schedule"]
    given = [k for k in ("at", "every", "after") if k in s]
    if len(given) != 1:
        out.append("addon.schedule says exactly one of at, every or after.")
    if "on" in s and "at" not in s:
        out.append("addon.schedule.on needs at: the time of day it runs on those days.")
    if "on" in s and len(set(s["on"])) != len(s["on"]):
        out.append("addon.schedule.on names a day twice.")
    if "every" in s:
        seconds = addon_every_seconds(s["every"])
        read = [k for e in a.get("inputs", []) for k in e]
        fast = bool(read) and all(k in FAST_INPUTS for k in read)
        floor = ADDON_FAST_MIN_SECONDS if fast else EVERY_MIN_MINUTES * 60
        if seconds is None or not floor <= seconds <= EVERY_MAX_MINUTES * 60:
            out.append(f"addon.schedule.every is {s['every']}; it must be between 30m and 7d "
                       "(30s for an add-on that reads only mail).")
    for name in ("inputs", "outputs"):
        for i, e in enumerate(a.get(name, [])):
            if len(e) != 1:
                out.append(f"addon.{name}[{i}] names exactly one {'source' if name == 'inputs' else 'place'}.")
    kinds = [k for e in a.get("outputs", []) for k in e]
    if len(kinds) != len(set(kinds)):
        out.append("addon.outputs names the same kind of place twice.")
    read = {e["vault"]["folder"].lower() for e in a.get("inputs", []) if "vault" in e}
    for e in a.get("outputs", []):
        if "vault" in e and e["vault"]["folder"].lower() in read:
            out.append("addon writes into the vault folder it reads: choose another folder for what it writes.")
    recipe = a.get("recipe")
    if recipe:
        if "backupCopy" not in kinds or len(kinds) != 1:
            out.append("addon.recipe backup-copy writes one backupCopy and nothing else.")
        for key in ("inputs", "params", "packages"):
            if a.get(key):
                out.append(f"addon.{key} has no place beside a recipe, which reads what it is made for.")
        if "after" not in s:
            out.append("addon.schedule for backup-copy is after: backup.")
    else:
        if "with" in a:
            out.append("addon.with belongs to a recipe.")
        if "after" in s:
            out.append("addon.schedule.after is for a recipe; an add-on of its own runs at a time or every so often.")
        if "backupCopy" in kinds:
            out.append("addon.outputs backupCopy is the backup-copy recipe's.")
    mail = {e["gmail"]["account"] for e in a.get("inputs", []) if "gmail" in e}
    if len(mail) != len([e for e in a.get("inputs", []) if "gmail" in e]):
        out.append("addon.inputs reads the same gmail account twice: name each account once.")
    names = [p.partition("==")[0] for p in a.get("packages", [])]
    if len(set(names)) != len(names):
        out.append("addon.packages names a library twice.")
    folders = [(e["files"]["account"], e["files"]["folder"]) for e in a.get("inputs", []) if "files" in e]
    if len(set(folders)) != len(folders):
        out.append("addon.inputs reads the same files folder twice: name each folder once.")
    if any("look" in e["files"] and "list" not in e["files"] for e in a.get("inputs", []) if "files" in e):
        out.append("addon.inputs files.look needs list: it looks at photos and videos the add-on gets the names of.")
    for e in a.get("outputs", []):
        if "mailForward" in e and e["mailForward"]["account"] not in mail:
            out.append("addon.outputs mailForward forwards mail of an account its gmail input does not read: it may "
                       "forward only the emails Suslik read for it.")
        if "mailForward" in e and len({t.lower() for t in e["mailForward"]["to"]}) != len(e["mailForward"]["to"]):
            out.append("addon.outputs mailForward names an address twice.")
    if a.get("inputs") and d.get("domains"):
        out.append("domains has no place beside addon.inputs: an add-on that reads your data does not reach the "
                   "internet, so nothing it reads can leave.")
    for i, au in enumerate(d.get("auth", [])):
        if au["kind"] not in ("none", "token"):
            out.append(f"auth[{i}] is {au['kind']}: an add-on takes no key, or one pasted token.")
        if au["kind"] == "token" and not d.get("domains"):
            out.append(f"auth[{i}] is a token, but the add-on names no host to send it to (domains).")


def _locations(d: dict) -> list[tuple[str, object]]:
    """(path, location) of every store's `at` and every publish's `to`."""
    return [(f"stores[{i}].at", s.get("at")) for i, s in enumerate(d.get("stores", [])) if isinstance(s, dict)] + \
        [(f"publish[{i}].to", p.get("to")) for i, p in enumerate(d.get("publish", [])) if isinstance(p, dict)]


def _in_checkout(at) -> bool:
    """A location (or a location's default) in the Suslik checkout: checkout, or checkout:<dir>."""
    value = at.get("default") if isinstance(at, dict) else at
    return isinstance(value, str) and value.partition(":")[0] == "checkout"


def _rules(d: dict, custom: bool, place: str, walker: "_Walker", base_dir: Path | None, out: list[str]) -> None:
    props = walker.root["properties"]
    templates = walker.templates
    kind = d.get("kind", "fetch")
    if custom:
        if not d["id"].startswith(CUSTOM_PREFIX):
            out.append(f"id must start with '{CUSTOM_PREFIX}': the owner's own connectors never share a name "
                       "with the catalog's.")
        if kind != "fetch":
            out.append(f"kind '{kind}' is for the catalog; the owner's own connectors fetch.")
        for key in _marked(props, "x-catalog"):
            if key in d:
                out.append(f"{key} is for the catalog's connectors only.")
        for path in walker.catalog:
            out.append(f"{path} is for the catalog's connectors only.")
    else:
        if d["id"].startswith(CUSTOM_PREFIX):
            out.append(f"id must not start with '{CUSTOM_PREFIX}': that prefix is for the owner's own connectors.")
        for key in _marked(props, "x-custom"):
            if d.get(key):
                out.append(f"{key} is for the owner's own connectors only.")

    # Where a description is read, and the kinds that belong there.
    if kind == "platform" and place != "platform":
        out.append("kind 'platform' is for the platform's own descriptions (place platform).")
    if place == "platform" and kind != "platform":
        out.append("kind must be 'platform' for a description of the platform's own parts.")
    if kind == "destination" and place != "destination":
        out.append("kind 'destination' is for the backup destinations' descriptions (place destination).")
    if place == "destination" and kind != "destination":
        out.append("kind must be 'destination' for a description of a backup destination.")
    if kind == "platform":
        allowed = _marked(props, "x-platform")
        for key in d:
            if key not in allowed:
                out.append(f"{key} has no place in a platform description, which may have only {_join(allowed)}.")
    if kind != "platform":
        for path, at in _locations(d):
            if _in_checkout(at):
                out.append(f"{path} is in the checkout, where only the platform's own parts keep anything.")
    if kind != "destination":
        for key in _marked(props, "x-destination"):
            if key in d:
                out.append(f"{key} is for destination descriptions only.")

    group = (d.get("memory") or {}).get("group")
    if group is not None and group != namespace_for(d["id"]):
        out.append(group_reason(d["id"]))

    _extension_rules(d, custom, walker, base_dir, out)
    if "addon" in d:
        _addon_rules(d, out)

    if kind != "fetch":
        # An engine field means something for another kind only where the schema's x-kinds says so; a platform
        # description's other fields were refused above, with the fields it may have.
        for key in _marked(props, "x-engine"):
            if key not in d or kind in props[key].get("x-kinds", []):
                continue
            if kind == "platform" and not props[key].get("x-platform"):
                continue
            out.append(f"{key} has no meaning for a connector of kind '{kind}', which runs elsewhere.")
        if kind == "keys" and "keys" not in d:
            out.append("keys is required for a connector of kind 'keys': the names of the secrets it needs.")
        if kind == "account":
            if "auth" not in d:
                out.append("auth is required for a description of kind 'account': it holds the sign-in the "
                           "extensions using it share.")
        for i, a in enumerate(d.get("auth", [])):
            for key in ("authorize", "token"):
                if a["kind"] == "oauth2":
                    url_host(a[key], f"auth[{i}].{key}", out)
        return
    # An extension with a facet hosted outside the engine (runs, a service, tools, …) need not fetch; one
    # that fetches (or names an adapter) still says its domains and how it signs in.
    hosted = any(k in d for k in _marked(props, "x-hosted"))
    if not hosted:
        if "keys" in d and not any(a["kind"] == "keys" for a in d.get("auth", [])):
            out.append("keys belongs to connectors of kind 'keys' only.")
        for key in ("domains", "auth"):
            if key not in d:
                out.append(f"{key} is required for a connector that fetches.")
        if "fetch" not in d and "adapter" not in d:
            out.append("fetch is required: a connector says what it fetches (or, in the catalog, names its adapter).")
    elif "fetch" in d or "adapter" in d:
        for key in ("domains", "auth"):
            if key not in d:
                out.append(f"{key} is required for a connector that fetches.")
    if d.get("transform") and "fetch" not in d and "upload" not in d:
        out.append("transform needs fetch: it turns what was fetched into episodes.")

    domains = d.get("domains", [])
    for i, dom in enumerate(domains):
        if _private(dom):
            out.append(f"domains[{i}] names {dom}, a private network name.")
    for i, a in enumerate(d.get("auth", [])):
        if custom and a.get("kind") == "oauth2":
            out.append(f"auth[{i}] is oauth2: signing in through OAuth is for the catalog's connectors only; "
                       "the owner's own connectors paste a token.")
        for key in ("authorize", "token"):
            if a.get("kind") == "oauth2":
                if hosted and "domains" not in d:
                    url_host(a[key], f"auth[{i}].{key}", out)
                else:
                    _check_url(a[key], f"auth[{i}].{key}", domains, out)
    if "link" in d:
        url_host(d["link"]["url"], "link.url", out)

    ids: set[str] = set()
    for i, f in enumerate(d.get("fetch", [])):
        if f["id"] in ids:
            out.append(f"fetch[{i}].id '{f['id']}' is used twice; each fetch has its own id.")
        ids.add(f["id"])
        _check_url(f["url"], f"fetch[{i}].url", domains, out)
        minutes = _every_minutes(f["every"])
        if minutes is None or not EVERY_MIN_MINUTES <= minutes <= EVERY_MAX_MINUTES:
            out.append(f"fetch[{i}].every is {f['every']}; it must be between 30m and 7d.")
        if "items" in f and "zip" in f:
            out.append(f"fetch[{i}] has both items and zip; an answer's items are either a list or parallel arrays.")
    if "fetch" in d:
        refs = [(f"episodes[{i}].from", e["from"]) for i, e in enumerate(d.get("episodes", []))]
        refs += [(f"facts[{i}].from", e["from"]) for i, e in enumerate(d.get("facts", []))]
        refs += [(f"brief.from[{i}]", r) for i, r in enumerate(d.get("brief", {}).get("from", []))]
        for where, ref in refs:
            if ref not in ids:
                out.append(f"{where} names '{ref}', which no fetch has as its id.")

    for path, text in templates:
        for name in template.filter_names(text):
            if not template.has_filter(name):
                out.append(f"{path} uses the filter '{name}', which templates do not have.")


# ── entry points ─────────────────────────────────────────────────────────────────────────────────
def _no_constants(name: str):
    raise ValueError(f"{name} is not a JSON number")


def _parse(text: str):
    return json.loads(text, parse_constant=_no_constants)


def load(text: str, *, custom: bool, place: str = "catalog", base_dir: Path | str | None = None) -> dict:
    """The definition in `text`, checked; raises Invalid with every reason it is refused.

    `place` is where it is read ($defs.place: catalog, platform, destination or custom); custom=True means
    place custom. `base_dir` is the description's directory: when given, the range sets egress tcp grants
    name must exist there."""
    if custom:
        place = "custom"
    if place not in PLACES:
        raise ValueError(f"place must be one of {', '.join(PLACES)}, not {place!r}")
    custom = place == "custom"
    try:
        d = _parse(text)
    except ValueError as e:
        raise Invalid([f"The definition is not valid JSON ({e})."]) from None
    walker = _Walker(_SCHEMA)
    out: list[str] = []
    walker.check(walker.root, d, "", out)
    for path, text_ in walker.templates:
        if not text_.startswith("https://"):  # a URL's dots and slashes are not a list
            words_in_template(text_, path, out)
    if not out:
        _rules(d, custom, place, walker, None if base_dir is None else Path(base_dir), out)
    if out:
        raise Invalid(list(dict.fromkeys(out)))
    return d


def _canonical(v):
    """Whole numbers written 7.0 or 7e0 are the number 7, as JavaScript reads them."""
    if isinstance(v, float) and v.is_integer():
        return int(v)
    if isinstance(v, list):
        return [_canonical(x) for x in v]
    if isinstance(v, dict):
        return {k: _canonical(x) for k, x in v.items()}
    return v


def digest(defn_text: str, transform: str | None, files: dict[str, str] | None = None) -> str:
    """What the owner approved: sha256 of the definition's canonical JSON (keys sorted, no spaces,
    non-ASCII kept), a newline, and the transform's source. Layout and key order do not change it;
    any change of meaning does. An add-on's files (addon.py, its tests, its samples: {name: text}) follow as one more
    newline and their canonical JSON, so the code, the tests and the samples he read are what he approves; without
    files the bytes are what they always were. The gateway computes the same bytes (definitionDigest)."""
    canon = json.dumps(_canonical(_parse(defn_text)), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    text = canon + "\n" + (transform or "")
    if files:
        text += "\n" + json.dumps(files, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
