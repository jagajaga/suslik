#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""People — a grounded knowledge-graph panel behind Authelia (https://$DOMAIN/secure/people_merge).

The graph (Memgraph) uses a GROUNDED per-chat model: identity lives on the Telegram user_id, in
per-chat namespaces. A `group_id` of `tg_<userid>` is a 1:1 DM (a person); `tgchat_<chatid>`
is a group chat. (The old monolithic group_id='main' namespace is gone.)

  * Entities:  (:Entity {name, uuid, group_id, ...})
  * Facts:     (:Entity)-[:RELATES_TO {fact, group_id}]->(:Entity)   — `fact` is human-readable
  * Episodes:  (:Episodic {name, group_id})  where name encodes a date; -[:MENTIONS]->(:Entity)

The ROSTER (`roster.json`, a dict keyed by Telegram user_id string) is the identity control file
that drives ingestion AND this panel's display-name override. This panel lets you browse every
grounded namespace, read a person's facts/entities, and CURATE the roster (canonical name +
aliases). It does NOT rename graph nodes — it only writes the roster.

Security model (this page is internet-reachable, Authelia 2FA fronts it via Caddy forward_auth):
  * Unprivileged container (uid 1000), no docker socket. Talks ONLY to the graph over Bolt + the roster file.
  * Auth is upstream (Authelia). We read Remote-User purely for the audit log.
  * State-changing POSTs require a CSRF token (double-submit cookie).
  * The roster is written atomically (temp + os.replace) and every edit is journaled to the audit log.

Stdlib http.server + the Bolt driver (`neo4j` package). Caddy `handle_path /secure/people_merge*` strips the prefix,
so we route on "/", "/api/*", "/healthz".
"""
import glob
import json
import os
import re
import secrets as pysecrets
import sys
import time
import urllib.error
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

from anyascii import anyascii
from neo4j import GraphDatabase

sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config"))
import instance_settings as settings  # noqa: E402  (docs/PACKAGING.md)

import nickname_detect as nd   # grounded multi-source + adversarial-verify nickname mining

DATA = os.environ.get("PANEL_DATA", "/data")
PORT = int(os.environ.get("PANEL_PORT", "8000"))
NEO4J_URI = os.environ.get("NEO4J_URI", "bolt://memgraph:7687")
NEO4J_USER = os.environ.get("NEO4J_USER", "neo4j")
NEO4J_PASSWORD = os.environ.get("NEO4J_PASSWORD", "")
ROSTER_FILE = os.environ.get("ROSTER_FILE", "/roster.json")
SELF_NAME = os.environ.get("FEEDER_SELF_NAME") or settings.get("OWNER_NAME")  # the graph owner ("me"); excluded from names
AUDIT = os.path.join(DATA, "audit.log")

INSECURE_COOKIE = os.environ.get("PANEL_INSECURE_COOKIE") == "1"
CSRF_COOKIE = "csrf" if INSECURE_COOKIE else "__Host-csrf"

# group_id namespaces this panel surfaces: tg_<userid> (DM) or tgchat_<chatid> (group chat).
GROUNDED_PREFIXES = ("tg_", "tgchat_")
_ROSTER_LOCK = threading.Lock()   # serialize roster read-modify-write under ThreadingHTTPServer
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")          # the date token inside an Episodic.name
# The same token for Cypher's `=~`, passed as a parameter: written into the query text, '\d' is a
# string escape Memgraph rejects ("wrong token").
DATE_TOKEN = r"\d{4}-\d{2}-\d{2}"
DETAIL_FACT_LIMIT = 50
TOP_ENTITY_LIMIT = 20
NAME_MAX = 200
ALIAS_MAX = 120

# ----------------------------- candidate-alias detection -----------------------------
# Surface (never auto-apply) the person's likely alternate identifiers found in their grounded
# namespace: @handles, personal emails, and name-variants. The namespace also contains the OWNER's
# own identifiers and third parties, so we filter aggressively and let the human pick.
CANDIDATE_LIMIT = 12
CANDIDATE_PREFIX_LEN = 4                              # shared-prefix length for transliteration/declension
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
# the graph OWNER's own identifiers — these are "me", never a candidate for someone else
SELF_IDENTIFIERS = set(settings.get_list("OWNER_IDENTIFIERS"))
# forms other people use to address the owner — never a nickname of someone else
SELF_NICKNAMES = {f.lower() for f in settings.get_list("OWNER_NICKNAMES")}
# A role address (billing@, info@, support@): one whose local part the graph knows at this many
# different domains or more. A person's own address is theirs alone; a department's local part is
# the same everywhere. Learned from the graph's own email entities, no list of role words. Measured
# on the owner's graph: the local parts at 3+ domains are support, info, contact,
# billing, team, privacy, legal, hi, hello and the owner's own; no person's.
ROLE_DOMAINS = 3
ROLE_TTL = 3600.0
KIND_NAME, KIND_HANDLE, KIND_EMAIL = "name", "handle", "email"
# ranking: name-variants first (strongest signal it's THIS person), then handles, then emails
_KIND_RANK = {KIND_NAME: 0, KIND_HANDLE: 1, KIND_EMAIL: 2}

_driver = GraphDatabase.driver(NEO4J_URI, auth=(NEO4J_USER, NEO4J_PASSWORD))


def audit(user: str, action: str, detail: str) -> None:
    try:
        with open(AUDIT, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%F %T')}\t{user}\t{action}\t{detail}\n")
    except OSError as e:
        print(f"audit failed: {e}", file=sys.stderr)


# ----------------------------- roster (identity control file) -----------------------------
def load_roster() -> dict:
    """The roster keyed by Telegram user_id string. Missing/corrupt file -> empty (graceful)."""
    try:
        with open(ROSTER_FILE, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _user_id_of(group_id: str) -> str:
    """The id suffix after the namespace prefix: tg_123 -> 123, tgchat_456 -> 456."""
    for pfx in GROUNDED_PREFIXES:
        if group_id.startswith(pfx):
            return group_id[len(pfx):]
    return group_id


def _kind_of(group_id: str) -> str:
    return "group" if group_id.startswith("tgchat_") else "dm"


def _is_bot_handle(name: str) -> bool:
    """Telegram bot handles end in 'bot' (e.g. @weather_example_bot, @jobs_bot) — never a person."""
    return name.lower().endswith("bot")


_role_cache: dict = {"at": 0.0, "parts": frozenset()}
_role_lock = threading.Lock()


def _role_localparts() -> frozenset:
    """Local parts the graph's email entities use at ROLE_DOMAINS or more domains (cached an hour)."""
    with _role_lock:
        if _role_cache["at"] and time.monotonic() - _role_cache["at"] < ROLE_TTL:
            return _role_cache["parts"]
        domains: dict[str, set] = {}
        try:
            with _driver.session() as s:
                for r in s.run("MATCH (n:Entity) WHERE n.name CONTAINS '@' RETURN DISTINCT toLower(n.name) AS e"):
                    e = (r["e"] or "").strip()
                    if EMAIL_RE.match(e):
                        local, dom = e.split("@", 1)
                        domains.setdefault(local, set()).add(dom)
        except Exception as e:
            print(f"role addresses unavailable: {e}", file=sys.stderr)
            return _role_cache["parts"]
        _role_cache["parts"] = frozenset(lp for lp, ds in domains.items() if len(ds) >= ROLE_DOMAINS)
        _role_cache["at"] = time.monotonic()
        return _role_cache["parts"]


def _given_names(roster: dict) -> set:
    """The first words of the names in the roster, in Latin letters: what people here are called."""
    out = set()
    for r in (roster or {}).values():
        for n in [r.get("canonical", ""), *(r.get("aliases") or [])]:
            toks = str(n).split()
            if len(toks) >= 2:
                t = re.sub(r"[^a-z]", "", anyascii(toks[0]).lower())
                if len(t) >= 3:
                    out.add(t)
    return out


def _names_someone(address: str, given: set) -> bool:
    """An address whose local part carries a name people here go by (daniel.x@, ivan@): a person's,
    ranked before the ones that carry none (accounting@, jobs@)."""
    local = re.sub(r"[^a-z]", " ", address.split("@", 1)[0].lower())
    return any(t in given for t in local.split()) or any(local.replace(" ", "").startswith(g) for g in given)


def _is_role_email(name: str) -> bool:
    """An address whose local part is a role the graph sees at many domains (billing@, info@, …)."""
    return name.split("@", 1)[0].lower() in _role_localparts()


def _name_variant(name: str, canonical: str) -> bool:
    """A single-token name-variant of `canonical`: substring either way, or a shared >=4-char prefix.
    Single-token only, so descriptive phrases ('Отец Доната' = Donat's father) are NOT treated as
    aliases of the person — only true variants like declensions/transliterations qualify."""
    if not name or not canonical or " " in name:
        return False
    lo, lc = name.lower(), canonical.lower()
    if lo == lc:
        return False
    if lo in lc or lc in lo:
        return True
    return (len(name) >= CANDIDATE_PREFIX_LEN and len(canonical) >= CANDIDATE_PREFIX_LEN
            and lo[:CANDIDATE_PREFIX_LEN] == lc[:CANDIDATE_PREFIX_LEN])


def _classify_candidate(name: str, canonical: str, excluded: set[str], own: bool = False) -> str | None:
    """Return the candidate kind for an entity name, or None if it's noise/excluded/self.
    `excluded` is a lowercased set of names to skip (canonical + existing aliases + self ids)."""
    name = (name or "").strip()
    if not name or name.lower() in excluded:
        return None
    if name.startswith("@"):
        return None if _is_bot_handle(name) else KIND_HANDLE
    if EMAIL_RE.match(name):
        return None if not own and _is_role_email(name) else KIND_EMAIL
    if _name_variant(name, canonical):
        return KIND_NAME
    return None


def _person_stems(canonical: str) -> set[str]:
    """Lowercased name-forms used to recognise THIS person's own identifiers: the first name, its Latin
    transliteration (anyascii) and the Latin consonant skeleton (e.g. 'Донат' -> {донат,donat,dnt})."""
    stems: set[str] = set()
    first = re.sub(r"[^\w]", "", (canonical or "").lower().split()[0]) if (canonical or "").strip() else ""
    if len(first) >= 3:
        stems.add(first)
        lat = re.sub(r"[^a-z0-9]", "", anyascii(first).lower())
        if len(lat) >= 3:
            stems.add(lat)
            skel = re.sub(r"[aeiouy]", "", lat)
            if len(skel) >= 3:
                stems.add(skel)
    return stems


def _is_self_match(name: str, stems: set[str]) -> bool:
    """True if an identifier (handle/email) clearly belongs to the person — its token starts with or
    contains one of the person's name-stems — vs a third party they merely mentioned in the chat."""
    if not stems:
        return False
    tok = (name or "").lower().strip().lstrip("@").split("@", 1)[0]
    tok = re.sub(r"[^a-z0-9а-яё]", "", tok)
    return bool(tok) and any(tok.startswith(s) or s in tok for s in stems)


def detect_candidates(mentions: list[dict], canonical: str, existing_aliases) -> list[dict]:
    """Rank candidate aliases from this namespace's MENTIONS. `mentions` is [{name, mentions}].
    The person's OWN identifiers (name-stem matches, transliteration-aware) rank first so they're never
    crowded out by third-party handles/emails; then name-variants, @handles, emails (by mention count).
    Returns up to CANDIDATE_LIMIT of {name, mentions, kind}."""
    excluded = {s.lower() for s in SELF_IDENTIFIERS}
    excluded.add((canonical or "").lower())
    excluded.update(str(a).lower() for a in (existing_aliases or []))
    excluded.discard("")
    stems = _person_stems(canonical)

    out: list[dict] = []
    for row in mentions:
        name = row.get("name")
        own = _is_self_match(name, stems)
        kind = _classify_candidate(name, canonical, excluded, own)
        if kind:
            out.append({"name": name.strip(), "mentions": int(row.get("mentions") or 0), "kind": kind,
                        "_self": own})
    given = _given_names(load_roster())
    out.sort(key=lambda c: (0 if c["_self"] else 1, _KIND_RANK[c["kind"]],
                            0 if c["kind"] != KIND_EMAIL or _names_someone(c["name"], given) else 1, -c["mentions"]))
    for c in out:
        c.pop("_self", None)
    return out[:CANDIDATE_LIMIT]


# ----------------------------- nickname detection (on-demand, AI-filtered) -----------------------------
# People's nicknames (e.g. Донат -> "Донч"/"Дончик") live in the raw chat TEXT as vocatives, NOT as
# graph entities, so the graph candidate detector above misses them. We mine the Telegram vault
# markdown: extract forms-of-address from messages sent TO the person, then let a cheap LLM separate
# the real names/nicknames from the flood of filler words (нет, спасибо, давай, …). Fail-soft always:
# any error (no key, no folder, AI hiccup) returns {nicknames: [], note: "<reason>"} and never 500s.
TELEGRAM_DIR = os.environ.get("TELEGRAM_DIR", "/telegram")
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
ANTHROPIC_MODEL = "claude-haiku-4-5-20251001"
ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_TIMEOUT = 30

# message header in the vault markdown: **YYYY-MM-DD HH:MM · SenderName**
_MSG_HEADER_RE = re.compile(r"^\*\*\d{4}-\d{2}-\d{2} \d{2}:\d{2} · (.+?)\*\*\s*$")


def _norm_folder(s: str) -> str:
    """Normalize a name for folder matching: lowercase, '_'→' ', collapse whitespace. Vault folders
    use underscores for spaces ('Kirill_Vetrov'), so the canonical 'Kirill Vetrov' must be folded
    the same way to match."""
    return re.sub(r"\s+", " ", (s or "").lower().replace("_", " ")).strip()


def _resolve_chat_files(*names: str) -> list[str]:
    """The vault markdown files for a person's chat. Tries each candidate name (canonical first, then
    aliases) against the vault folders, matching with underscore/whitespace/case normalization. This
    matters two ways: vault folders use underscores ('Kirill_Vetrov') so a spaced canonical won't
    match raw; and after a conversation-derived rename the canonical no longer equals the folder, but
    the original chat title survives as an alias. `-Restored (YYYY)` files live INSIDE the matched
    folder and are all included. Returns [] when no candidate matches any folder."""
    if not os.path.isdir(TELEGRAM_DIR):
        return []
    wanted = [_norm_folder(n) for n in names if n and n.strip()]
    if not wanted:
        return []
    try:
        entries = sorted(os.listdir(TELEGRAM_DIR))
    except OSError:
        return []
    norm_index: dict[str, str] = {}
    for entry in entries:
        full = os.path.join(TELEGRAM_DIR, entry)
        if os.path.isdir(full):
            norm_index.setdefault(_norm_folder(entry), full)
    for w in wanted:                                   # canonical wins over aliases (names order)
        match = norm_index.get(w)
        if match:
            return sorted(glob.glob(os.path.join(match, "*.md")))
    return []


def _parse_messages(files: list[str]) -> list[tuple[str, str]]:
    """Parse the chat markdown into (sender, body) tuples. Tracks the current sender from each
    `**… · SENDER**` header; body = the non-empty, non-header, non-'#' lines that follow it."""
    msgs: list[tuple[str, str]] = []
    for fp in files:
        try:
            with open(fp, encoding="utf-8") as f:
                lines = f.read().splitlines()
        except OSError:
            continue
        sender, buf = None, []
        for line in lines:
            stripped = line.strip()
            header = _MSG_HEADER_RE.match(stripped)
            if header:
                if sender is not None and buf:
                    msgs.append((sender, "\n".join(buf)))
                sender, buf = header.group(1).strip(), []
                continue
            if sender is None or not stripped or stripped.startswith("#"):
                continue
            buf.append(stripped)
        if sender is not None and buf:
            msgs.append((sender, "\n".join(buf)))
    return msgs


# A form of address the owner uses in this many of his private chats or more ("Привет", "Ок",
# "Бро") is said to many people: its evidence for one person's nickname counts for 1/N and the
# judge sees the tag. Not dropped: «Ваня» is said to every Ivan and is still this Ivan's nickname.
# Counted over his chats in the background (generic_forms).
GENERIC_CHATS = 3
GENERIC_TTL = 24 * 3600.0
_generic = {"at": 0.0, "forms": {}, "building": False}
_generic_lock = threading.Lock()


def _build_generic() -> None:
    count: dict[str, int] = {}
    self_forms = {SELF_NAME.strip().lower()} | SELF_NICKNAMES | {s.lower() for s in SELF_IDENTIFIERS}
    owner_keys = {nd._skeleton(SELF_NAME)} | {nd._skeleton(f) for f in self_forms}
    try:
        folders = [os.path.join(TELEGRAM_DIR, e) for e in sorted(os.listdir(TELEGRAM_DIR))]
    except OSError:
        folders = []
    for folder in folders:
        files = sorted(glob.glob(os.path.join(folder, "*.md")))
        if not files:
            continue
        try:
            with open(files[0], encoding="utf-8", errors="ignore") as f:
                if "· private ·" not in f.read(2000):
                    continue
        except OSError:
            continue
        owner_msgs = [b for s_, b in _parse_messages(files) if nd._skeleton(s_) in owner_keys]
        for form in nd.address_forms(owner_msgs):
            count[form] = count.get(form, 0) + 1
    with _generic_lock:
        _generic.update(at=time.monotonic(), forms={f: c for f, c in count.items() if c >= GENERIC_CHATS},
                        building=False)


def generic_forms(wait: float = 0.0) -> dict:
    """Forms of address the owner uses in GENERIC_CHATS of his private chats or more -> in how many."""
    with _generic_lock:
        stale = not _generic["at"] or time.monotonic() - _generic["at"] > GENERIC_TTL
        if stale and not _generic["building"]:
            _generic["building"] = True
            threading.Thread(target=_build_generic, name="generic-forms", daemon=True).start()
    deadline = time.monotonic() + wait
    while not _generic["at"] and time.monotonic() < deadline:
        time.sleep(0.2)
    return _generic["forms"]


def detect_nicknames(group_id: str) -> dict:
    """On-demand: mine the chat transcript for this person's nicknames (vocatives), AI-filter, and
    post-filter. Always returns {nicknames, scanned, note} — never raises."""
    if not group_id or not any(group_id.startswith(p) for p in GROUNDED_PREFIXES):
        return {"nicknames": [], "scanned": 0, "note": "invalid group_id"}
    if _kind_of(group_id) != "dm":
        return {"nicknames": [], "scanned": 0, "note": "nickname detection is for direct messages only"}

    roster = load_roster()
    rentry = roster.get(_user_id_of(group_id))
    canonical = (rentry or {}).get("canonical", "").strip()
    aliases = [str(a) for a in (rentry or {}).get("aliases", []) if str(a).strip()]
    if not canonical:
        person = get_person(group_id)
        canonical = (person or {}).get("name", "").strip()
    if not canonical:
        return {"nicknames": [], "scanned": 0, "note": "this person has no name yet — name them first"}

    try:
        # canonical first, then aliases — after a rename the folder matches the original-title alias
        files = _resolve_chat_files(canonical, *aliases)
        if not files:
            return {"nicknames": [], "scanned": 0,
                    "note": f"no chat transcript found for {canonical!r}"}
        messages = _parse_messages(files)
        if not ANTHROPIC_API_KEY and not os.getenv("SUSLIK_GLOBAL_AI_MODE"):
            return {"nicknames": [], "scanned": len(messages),
                    "note": "AI key not configured (ANTHROPIC_API_KEY)"}
        self_forms = ({SELF_NAME.strip().lower()} | SELF_NICKNAMES
                      | {s.lower() for s in SELF_IDENTIFIERS})
        res = nd.detect(messages, canonical, aliases, self_forms, SELF_NAME,
                        model=ANTHROPIC_MODEL, api_url=ANTHROPIC_URL, api_key=ANTHROPIC_API_KEY,
                        timeout=ANTHROPIC_TIMEOUT, generic=generic_forms(wait=60.0))
        return {"nicknames": res.get("nicknames", []), "scanned": res.get("scanned", len(messages)),
                "note": res.get("note", "")}
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError) as e:
        print(f"detect_nicknames AI error: {e}", file=sys.stderr)
        return {"nicknames": [], "scanned": 0, "note": "AI request failed"}
    except Exception as e:  # never 500 — fail soft
        print(f"detect_nicknames error: {e}", file=sys.stderr)
        return {"nicknames": [], "scanned": 0, "note": "detection failed"}


def save_roster(group_id: str, canonical: str, aliases, user: str) -> dict:
    """Upsert roster[user_id] = {canonical, aliases, is_group, group_id} and write atomically.
    Only the roster is written — graph entity nodes are NOT renamed. Returns the updated entry."""
    if not group_id or not any(group_id.startswith(p) for p in GROUNDED_PREFIXES):
        return {"error": "invalid group_id"}
    canonical = (canonical or "").strip()
    if not canonical:
        return {"error": "canonical name is required"}
    if len(canonical) > NAME_MAX:
        return {"error": f"canonical name too long (max {NAME_MAX})"}
    if not isinstance(aliases, list):
        return {"error": "aliases must be a list"}
    # normalize: trim, drop blanks, cap length, dedupe (order-preserving), ensure canonical is in it
    clean: list[str] = []
    for a in [str(x).strip()[:ALIAS_MAX] for x in aliases]:
        if a and a not in clean:
            clean.append(a)
    if canonical not in clean:
        clean.insert(0, canonical)

    user_id = _user_id_of(group_id)
    entry = {"canonical": canonical, "aliases": clean,
             "is_group": _kind_of(group_id) == "group", "group_id": group_id}

    # F (lost update): serialize the read-modify-write so two concurrent POST /api/save under
    # ThreadingHTTPServer can't both load the same base, mutate, and clobber each other's edit.
    with _ROSTER_LOCK:
        roster = load_roster()
        roster[user_id] = entry
        try:
            tmp = ROSTER_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(roster, f, ensure_ascii=False, indent=1)
            os.replace(tmp, ROSTER_FILE)
        except OSError as e:
            print(f"roster write failed: {e}", file=sys.stderr)
            return {"error": f"could not write roster: {e}"}
    audit(user, "roster-edit", f"{group_id} -> canonical={canonical!r} aliases={clean}")
    return {"ok": True, "user_id": user_id, "entry": entry}


# ----------------------------- read queries -----------------------------
# One efficient pass over every grounded namespace: per-group_id aggregates (entities, facts,
# last-activity) plus the most-MENTIONED non-self entity name (display fallback when uncurated).
# Avoids N+1: the per-group subqueries run inside a single statement. Names/search/sort/filter
# /pagination are applied in Python so the roster's canonical name can override the graph name.
# The mentioned entity is filtered after a WITH: with the filter in the pattern, Memgraph scans
# every named Entity once per namespace (82 s for the list instead of 1.5 s).
_AGG_CYPHER = """
MATCH (n:Entity)
WHERE n.group_id STARTS WITH 'tg_' OR n.group_id STARTS WITH 'tgchat_'
WITH n.group_id AS g, count(n) AS entities
CALL {
  WITH g
  MATCH (:Entity {group_id:g})-[r:RELATES_TO]->(:Entity)
  RETURN count(r) AS facts
}
CALL {
  WITH g
  OPTIONAL MATCH (e:Episodic {group_id:g})
  WITH [tok IN split(coalesce(e.name,''),' ') WHERE tok =~ $date_token][0] AS d
  RETURN max(d) AS last
}
CALL {
  WITH g
  OPTIONAL MATCH (e:Episodic {group_id:g})-[:MENTIONS]->(m:Entity)
  WITH g, m WHERE m.group_id = g AND m.name IS NOT NULL AND m.name <> $selfname
  WITH m.name AS nm, count(*) AS c WHERE nm IS NOT NULL
  WITH nm ORDER BY c DESC LIMIT 1
  RETURN collect(nm) AS topnames
}
RETURN g AS group_id, entities, facts, last AS last_activity, topnames
"""


def _aggregate_namespaces() -> list[dict]:
    with _driver.session() as s:
        return [dict(r) for r in s.run(_AGG_CYPHER, selfname=SELF_NAME, date_token=DATE_TOKEN)]


def _decorate_row(raw: dict, roster: dict) -> dict:
    """Merge a graph-aggregate row with the roster to produce one People row."""
    group_id = raw["group_id"]
    user_id = _user_id_of(group_id)
    rentry = roster.get(user_id)
    if rentry:
        name = rentry.get("canonical") or user_id
        aliases = rentry.get("aliases", [])
    else:
        topnames = raw.get("topnames") or []
        name = topnames[0] if topnames else user_id
        aliases = []
    return {
        "group_id": group_id,
        "user_id": user_id,
        "kind": _kind_of(group_id),
        "name": name,
        "facts": raw.get("facts", 0) or 0,
        "entities": raw.get("entities", 0) or 0,
        "last_activity": raw.get("last_activity"),
        "curated": rentry is not None,
        "aliases": aliases,
    }


def list_people(search: str, sort: str, kind: str, curated_filter: str, skip: int, limit: int) -> dict:
    roster = load_roster()
    rows = [_decorate_row(r, roster) for r in _aggregate_namespaces()]

    if kind in ("dm", "group"):
        rows = [r for r in rows if r["kind"] == kind]
    if curated_filter == "curated":
        rows = [r for r in rows if r["curated"]]
    elif curated_filter == "uncurated":
        rows = [r for r in rows if not r["curated"]]
    if search:
        needle = search.lower()
        rows = [r for r in rows if needle in (r["name"] or "").lower()]

    if sort == "name":
        rows.sort(key=lambda r: (r["name"] or "").lower())
    elif sort == "last_activity":
        rows.sort(key=lambda r: (r["last_activity"] or ""), reverse=True)
    else:  # default + "facts"
        rows.sort(key=lambda r: r["facts"], reverse=True)

    total = len(rows)
    page = rows[skip:skip + limit]
    return {"people": page, "total": total, "skip": skip, "limit": limit}


def get_person(group_id: str) -> dict | None:
    if not group_id or not any(group_id.startswith(p) for p in GROUNDED_PREFIXES):
        return None
    roster = load_roster()
    user_id = _user_id_of(group_id)
    rentry = roster.get(user_id)
    with _driver.session() as s:
        exists = s.run(
            "OPTIONAL MATCH (n:Entity {group_id:$g}) WITH count(n) AS c "
            "OPTIONAL MATCH (e:Episodic {group_id:$g}) RETURN c AS entities, count(e) AS episodes",
            g=group_id).single()
        if not exists or (exists["entities"] == 0 and exists["episodes"] == 0):
            return None
        facts = [r["fact"] for r in s.run(
            "MATCH (:Entity {group_id:$g})-[r:RELATES_TO]->(:Entity) "
            "WHERE r.fact IS NOT NULL AND trim(r.fact) <> '' "
            "RETURN r.fact AS fact LIMIT $lim", g=group_id, lim=DETAIL_FACT_LIMIT)]
        top_entities = [dict(r) for r in s.run(
            "MATCH (n:Entity {group_id:$g}) WHERE n.name IS NOT NULL AND n.name <> $selfname "
            "OPTIONAL MATCH (n)-[r:RELATES_TO]-(:Entity {group_id:$g}) "
            "WITH n.name AS name, count(r) AS links ORDER BY links DESC LIMIT $lim "
            "RETURN name, links", g=group_id, selfname=SELF_NAME, lim=TOP_ENTITY_LIMIT)]
        ep = s.run(
            "MATCH (e:Episodic {group_id:$g}) "
            "WITH e, [tok IN split(coalesce(e.name,''),' ') WHERE tok =~ $date_token][0] AS d "
            "RETURN count(e) AS episode_count, max(d) AS last_activity", g=group_id, date_token=DATE_TOKEN).single()
        # one aggregate over this namespace's MENTIONS: candidate aliases are derived from these.
        mentions = [dict(r) for r in s.run(
            "MATCH (:Episodic {group_id:$g})-[:MENTIONS]->(m:Entity {group_id:$g}) "
            "WHERE m.name IS NOT NULL AND trim(m.name) <> '' "
            "RETURN m.name AS name, count(*) AS mentions ORDER BY mentions DESC", g=group_id)]

    if rentry:
        name = rentry.get("canonical") or user_id
    else:
        # fall back to the most-MENTIONED non-self entity, else the most-linked, else the id
        name = top_entities[0]["name"] if top_entities else user_id
    existing_aliases = rentry.get("aliases", []) if rentry else []
    candidates = detect_candidates(mentions, name, existing_aliases)
    return {
        "group_id": group_id,
        "user_id": user_id,
        "kind": _kind_of(group_id),
        "name": name,
        "roster": {"canonical": rentry.get("canonical", ""), "aliases": rentry.get("aliases", [])}
                  if rentry else None,
        "facts": facts,
        "top_entities": top_entities,
        "candidates": candidates,
        "last_activity": ep["last_activity"] if ep else None,
        "episode_count": ep["episode_count"] if ep else 0,
    }


def stats() -> dict:
    roster = load_roster()
    rows = _aggregate_namespaces()
    dm = sum(1 for r in rows if _kind_of(r["group_id"]) == "dm")
    group = len(rows) - dm
    curated = sum(1 for r in rows if _user_id_of(r["group_id"]) in roster)
    return {"people": len(rows), "dm": dm, "group": group,
            "curated": curated, "uncurated": len(rows) - curated}


PAGE = open(os.path.join(os.path.dirname(__file__), "index.html"), encoding="utf-8").read() \
    if os.path.exists(os.path.join(os.path.dirname(__file__), "index.html")) else "<INDEX_PLACEHOLDER>"


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _user(self) -> str:
        return self.headers.get("Remote-User") or self.headers.get("Remote-Email") or "owner"

    def _csrf_cookie(self) -> str:
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == CSRF_COOKIE:
                return v
        return ""

    def _send(self, code, body: bytes, ctype="application/json", extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def log_message(self, *a):  # quieter logs
        pass

    def do_GET(self):
        u = urlparse(self.path)
        path, q = u.path, parse_qs(u.query)
        if path == "/healthz":
            return self._send(200, b"ok", "text/plain")
        if path in ("/", "/index.html"):
            token = pysecrets.token_urlsafe(24)
            flags = "; Secure" if not INSECURE_COOKIE else ""
            cookie = f"{CSRF_COOKIE}={token}; Path=/; SameSite=Strict{flags}"
            html = PAGE.replace("__CSRF__", token)
            return self._send(200, html.encode("utf-8"), "text/html; charset=utf-8",
                              {"Set-Cookie": cookie})
        try:
            if path == "/api/stats":
                return self._json(stats())
            if path == "/api/people":
                skip = max(0, int(q.get("skip", ["0"])[0] or "0"))
                limit = min(200, max(1, int(q.get("limit", ["50"])[0] or "50")))
                return self._json(list_people(
                    q.get("search", [""])[0],
                    q.get("sort", ["facts"])[0],
                    q.get("kind", ["all"])[0],
                    q.get("curated", ["all"])[0],
                    skip, limit))
            if path.startswith("/api/person/"):
                gid = path.split("/api/person/", 1)[1]
                p = get_person(gid)
                return self._json(p) if p else self._json({"error": "not found"}, 404)
        except ValueError:
            return self._json({"error": "bad query params"}, 400)
        except Exception as e:  # never 500 the whole panel on a query slip
            print(f"GET {path} error: {e}", file=sys.stderr)
            return self._json({"error": str(e)}, 500)
        return self._json({"error": "not found"}, 404)

    def do_POST(self):
        if self.headers.get("X-CSRF", "") != self._csrf_cookie() or not self._csrf_cookie():
            return self._json({"error": "bad csrf"}, 403)
        length = int(self.headers.get("Content-Length", "0") or "0")
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            return self._json({"error": "bad json"}, 400)
        if not isinstance(body, dict):
            return self._json({"error": "body must be an object"}, 400)
        user, path = self._user(), urlparse(self.path).path
        try:
            if path == "/api/save":
                return self._json(save_roster(
                    body.get("group_id", ""),
                    body.get("canonical", ""),
                    body.get("aliases", []),
                    user))
            if path == "/api/detect_nicknames":
                gid = body.get("group_id", "")
                audit(user, "detect-nicknames", gid)
                return self._json(detect_nicknames(gid))
        except Exception as e:
            print(f"POST {path} error: {e}", file=sys.stderr)
            return self._json({"error": str(e)}, 500)
        return self._json({"error": "not found"}, 404)


def main():
    print(f"people-panel on :{PORT}  neo4j={NEO4J_URI}  roster={ROSTER_FILE}", file=sys.stderr)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
