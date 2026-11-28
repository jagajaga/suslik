# SPDX-License-Identifier: AGPL-3.0-only
"""Load and check a connector definition (connector.json) before anything runs it.

Two layers, both here and both mirrored by the gateway (suslik/src/connector-def.js) so a
definition the app accepts is one the engine runs:

  - the schema (connectors/schema.json, JSON Schema draft 2020-12): walked by a small validator of
    the keywords the schema uses, because the sandbox image has no jsonschema package;
  - the rules a schema cannot say: every URL is https on 443 and inside `domains`, no IP literals
    or private names, schedules between 30 minutes and 7 days, fetch references resolve, catalog
    and custom fields stay on their side, and no list of words hides in a definition (the
    vocabulary rule, docs/NO_VOCABULARIES.md, applies to definitions too).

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
# Top-level names that end a host name only on a private network: never reachable through the
# egress proxy, so never allowed in a definition.
PRIVATE_SUFFIXES = ("local", "internal", "localhost")
# Pieces of a template a list of words would be written as ("a, b, c and d", "a|b|c|d").
_LIST_SEPARATORS = re.compile(r"[,;|.:!?]")
_HOST = re.compile(r"^[a-z0-9.-]+$")
_EVERY = re.compile(r"^([0-9]+)([mhd])$")
_UNIT_MINUTES = {"m": 1, "h": 60, "d": 24 * 60}


class Invalid(Exception):
    """A definition the engine refuses; `reasons` are plain sentences, one per problem."""

    def __init__(self, reasons: list[str]):
        super().__init__("; ".join(reasons))
        self.reasons = reasons


def _schema() -> dict:
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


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
            saved = len(self.templates)
            self.check(b, value, path, errs)
            if errs:
                del self.templates[saved:]
            results.append(errs)
        passing = [r for r in results if not r]
        if len(passing) == 1:
            return
        if passing:
            out.append(f"{_where(path)} matches more than one shape it may take.")
            return
        # Name the branch the value means by its constants (auth's `kind`), and report its problems.
        consts: dict[str, list] = {}
        meant = []
        for b, errs in zip(branches, results):
            props = self.resolve(b).get("properties", {})
            fixed = {k: self.resolve(p)["const"] for k, p in props.items() if "const" in self.resolve(p)}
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
            out.append(f"{_where(path)} does not match any shape it may take.")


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


def _rules(d: dict, custom: bool, props: dict, templates: list[tuple[str, str]], out: list[str]) -> None:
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
    else:
        if d["id"].startswith(CUSTOM_PREFIX):
            out.append(f"id must not start with '{CUSTOM_PREFIX}': that prefix is for the owner's own connectors.")
        for key in _marked(props, "x-custom"):
            if d.get(key):
                out.append(f"{key} is for the owner's own connectors only.")

    group = (d.get("memory") or {}).get("group")
    if group is not None and group != namespace_for(d["id"]):
        out.append(group_reason(d["id"]))

    if kind != "fetch":
        for key in _marked(props, "x-engine"):
            if key in d:
                out.append(f"{key} has no meaning for a connector of kind '{kind}', which runs elsewhere.")
        if kind == "keys" and "keys" not in d:
            out.append("keys is required for a connector of kind 'keys': the names of the secrets it needs.")
        return
    if "keys" in d:
        out.append("keys belongs to connectors of kind 'keys' only.")
    for key in ("domains", "auth"):
        if key not in d:
            out.append(f"{key} is required for a connector that fetches.")
    if "fetch" not in d and "adapter" not in d:
        out.append("fetch is required: a connector says what it fetches (or, in the catalog, names its adapter).")
    if d.get("transform") and "fetch" not in d:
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
                _check_url(a[key], f"auth[{i}].{key}", domains, out)
        for j, f in enumerate([a.get("field")] if "field" in a else a.get("fields", [])):
            if "pattern" in f:
                try:
                    re.compile(f["pattern"])
                except re.error as e:
                    where = f"auth[{i}].field.pattern" if "field" in a else f"auth[{i}].fields[{j}].pattern"
                    out.append(f"{where} is not a regular expression ({e}).")
                    continue
                where = f"auth[{i}].field.pattern" if "field" in a else f"auth[{i}].fields[{j}].pattern"
                if len(f["pattern"]) > PATTERN_MAX:
                    out.append(f"{where} is longer than {PATTERN_MAX} characters.")
                elif slow_pattern(f["pattern"]):
                    out.append(f"{where} could take very long to check: a part that repeats must not itself repeat or "
                               f"choose between options (it is {json.dumps(f['pattern'][:80], ensure_ascii=False)}).")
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


def load(text: str, *, custom: bool) -> dict:
    """The definition in `text`, checked; raises Invalid with every reason it is refused."""
    try:
        d = _parse(text)
    except ValueError as e:
        raise Invalid([f"The definition is not valid JSON ({e})."]) from None
    walker = _Walker(_schema())
    out: list[str] = []
    walker.check(walker.root, d, "", out)
    for path, text_ in walker.templates:
        if not text_.startswith("https://"):  # a URL's dots and slashes are not a list
            words_in_template(text_, path, out)
    if not out:
        _rules(d, custom, walker.root["properties"], walker.templates, out)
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


def digest(defn_text: str, transform: str | None) -> str:
    """What the owner approved: sha256 of the definition's canonical JSON (keys sorted, no spaces,
    non-ASCII kept), a newline, and the transform's source. Layout and key order do not change it;
    any change of meaning does. The gateway computes the same bytes (definitionDigest)."""
    canon = json.dumps(_canonical(_parse(defn_text)), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256((canon + "\n" + (transform or "")).encode("utf-8")).hexdigest()
