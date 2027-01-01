# SPDX-License-Identifier: AGPL-3.0-only
"""People registry <-> knowledge graph: one identity for a person across every source.

The graph is deliberately split into per-source namespaces (anti-fusion): a Telegram 1:1 chat is
`tg_<uid>`, an email correspondent `gmail_<sanitized email>`, groups `tgchat_<id>`, plus shared ones
(`meetings`, `main`, `notes_*`, `location`). Nothing in the graph says that `Коля Рига` in
`tg_100000305`, `Nikolai Petrov` in `gmail_n_petrov_x_com` and `Николай Петров` in `meetings` are one
human. The people registry (openclaw/skills/people-registry, SQLite) does: one person row with every
identifier (tg uids, emails, voices, …) and every alias in any script.

This module is the READ-ONLY bridge used by graph-tools (engine.py, context_reflex.py) and by the
linker (link_people.py):

  - `PeopleLink.resolve(query)`   name / identifier / person id `p_…`  ->  a Person (with anchors:
                                  own namespaces + alias names) or a disambiguation list.
  - `PeopleLink.identify(...)`    graph entity (name, namespace, person_id) -> person id.
  - `LinkIndex` + `desired_link`  the linker's rules for writing `person_id` onto Entity nodes.

Linking rules (the same in the read path and in the linker, so a not-yet-linked graph answers the same):
  own  - an entity in a person's OWN namespace (`tg_<their uid>` / `gmail_<their email>`) whose folded
         2+-token name equals one of THEIR aliases: the chat partner, even when that alias is shared
         with other (often duplicate) registry records.
  name - anywhere else, an entity whose folded name has 2+ tokens and equals an alias of exactly ONE
         active registry person.
  Never a bare first name, in any namespace: «Коля» is many people, and a contact saved as «Комета»
  must not swallow the country. (Single-token partners are still found at read time by engine.py
  through the roster / own-namespace alias lookup — they just don't get a stored person_id.)

The registry DB is opened `mode=ro`. In WAL mode a read-only connection still needs the -shm file, so
the DB directory must be writable by this process (verified: a `:ro` bind mount fails to open,
`unable to open database file`). Everything here is fail-open: callers fall back to the roster.
"""
from __future__ import annotations

import os
import re
import sqlite3
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

PID_RE = re.compile(r"^p_[0-9a-f]{6,}$")
_HERE = Path(__file__).resolve().parent


def _import_registry():
    """people_registry + people_names, from PEOPLE_REGISTRY_CODE, /people-registry or the repo."""
    try:
        import people_names
        import people_registry
        return people_registry, people_names
    except ModuleNotFoundError:
        pass
    for d in (os.environ.get("PEOPLE_REGISTRY_CODE", ""), "/people-registry",
              str(_HERE.parent / "openclaw" / "skills" / "people-registry")):
        if d and os.path.isfile(os.path.join(d, "people_registry.py")):
            if d not in sys.path:
                sys.path.insert(0, d)
            import people_names
            import people_registry
            return people_registry, people_names
    raise ModuleNotFoundError("people_registry (set PEOPLE_REGISTRY_CODE)")


def default_db_path() -> str:
    if os.environ.get("PEOPLE_DB"):
        return os.environ["PEOPLE_DB"]
    if os.path.exists("/people-db/people.db"):
        return "/people-db/people.db"
    return str(_HERE.parent / "openclaw" / "people-registry" / "people.db")


def tg_namespace(uid: str) -> str:
    """Same sanitisation as graphiti-feeder/feeder.py::_gid_sanitize."""
    return "tg_" + re.sub(r"[^A-Za-z0-9_-]", "_", str(uid))


def gmail_namespace(email: str) -> str:
    """Same as graphiti-feeder/gmail_feeder.py::namespace_for."""
    return "gmail_" + re.sub(r"[^A-Za-z0-9]+", "_", email).strip("_")


def open_ro(path: str) -> sqlite3.Connection:
    if not os.path.exists(path):
        raise FileNotFoundError(path)
    db = sqlite3.connect(f"file:{quote(os.path.abspath(path))}?mode=ro", uri=True, timeout=5,
                         check_same_thread=False, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("SELECT 1 FROM person LIMIT 1").fetchall()
    return db


@dataclass
class Person:
    id: str
    name: str
    owner: bool = False
    aliases: list[str] = field(default_factory=list)
    keys: set[str] = field(default_factory=set)          # folded alias keys (people_names.key)
    multi_aliases: list[str] = field(default_factory=list)  # aliases with 2+ name tokens
    tg: list[str] = field(default_factory=list)
    emails: list[str] = field(default_factory=list)
    n_identifiers: int = 0

    @property
    def namespaces(self) -> list[str]:
        """The person's OWN graph namespaces: their 1:1 Telegram chats, then their email threads."""
        return [tg_namespace(u) for u in self.tg] + [gmail_namespace(e) for e in self.emails]

    @property
    def names_lower(self) -> list[str]:
        return sorted({a.lower() for a in [self.name, *self.aliases] if a})

    @property
    def multi_lower(self) -> list[str]:
        return sorted({a.lower() for a in self.multi_aliases})

    def label(self) -> str:
        return f"{self.name} ({self.id})"

    def hint(self) -> str:
        bits = []
        if self.tg:
            bits.append("Telegram chat" + ("s" if len(self.tg) > 1 else ""))
        if self.emails:
            bits.append(self.emails[0] + (f" +{len(self.emails) - 1}" if len(self.emails) > 1 else ""))
        # distinctive full-name aliases first («Коля Рига»), bare first names last
        other = [a for a in self.multi_aliases + self.aliases if a != self.name]
        other = list(dict.fromkeys(other))[:2]
        if other:
            bits.append("aka " + " / ".join(other))
        if not bits:
            bits.append(f"{self.n_identifiers} identifier(s)" if self.n_identifiers else "name only")
        return "; ".join(bits)


@dataclass
class Resolution:
    person: Person | None = None
    others: list[Person] = field(default_factory=list)       # same-name records we did NOT pick
    candidates: list[Person] = field(default_factory=list)   # non-empty = ambiguous, ask the user
    suggestions: list[Person] = field(default_factory=list)  # only PARTIAL name matches: not resolved

    @property
    def ambiguous(self) -> bool:
        return bool(self.candidates)


class PeopleLink:
    """Read-only view of the registry for graph-tools. Thread-safe (one connection, one lock)."""

    def __init__(self, db_path: str | None = None):
        self._PR, self.N = _import_registry()
        self.path = db_path or default_db_path()
        self._lock = threading.RLock()
        self._open()

    # ── connection ──────────────────────────────────────────────────────────────────────────────
    def _open(self):
        reg = self._PR.Registry.__new__(self._PR.Registry)   # bypass __init__: its CREATE/PRAGMA write
        reg.path = Path(self.path)
        reg.db = open_ro(self.path)
        self.reg = reg
        self._ino = os.stat(self.path).st_ino
        self._ver = None
        self._cache: dict = {}

    def _fresh(self):
        """Reopen if the DB file was replaced; drop caches when another connection committed."""
        try:
            ino = os.stat(self.path).st_ino
        except OSError:
            return
        if ino != self._ino:
            try:
                self.reg.db.close()
            finally:
                self._open()
        ver = self.reg.db.execute("PRAGMA data_version").fetchone()[0]
        if ver != self._ver:
            self._ver, self._cache = ver, {}

    def close(self):
        self.reg.db.close()

    # ── people ──────────────────────────────────────────────────────────────────────────────────
    def person(self, pid: str) -> Person | None:
        with self._lock:
            self._fresh()
            return self._person(pid)

    def _person(self, pid: str) -> Person | None:
        pid = self.reg.resolve(pid)
        hit = self._cache.get(("p", pid))
        if hit is not None:
            return hit
        row = self.reg.db.execute("SELECT * FROM person WHERE id=?", (pid,)).fetchone()
        if row is None or row["status"] != "active":
            return None
        aliases, keys, multi = [], set(), []
        for a in self.reg.db.execute("SELECT text, norm FROM alias WHERE person_id=? ORDER BY text", (pid,)):
            aliases.append(a["text"])
            if a["norm"]:
                keys.add(a["norm"])
            if len(self.N.tokens(a["text"])) >= 2:
                multi.append(a["text"])
        tg, emails, n = [], [], 0
        for r in self.reg.db.execute("SELECT kind, value FROM identifier WHERE person_id=? ORDER BY added_at, value",
                                     (pid,)):
            n += 1
            if r["kind"] == "tg":
                tg.append(r["value"])
            elif r["kind"] == "email":
                emails.append(r["value"])
        p = Person(id=pid, name=row["display_name"], owner=bool(row["is_owner"]), aliases=aliases, keys=keys,
                   multi_aliases=multi, tg=tg, emails=emails, n_identifiers=n)
        self._cache[("p", pid)] = p
        return p

    def not_people(self) -> frozenset:
        """Ids of the records the owner marked as not a person (a bot, a channel, a group, junk). person() never
        returns them; this is for what still holds their id (graph entities until link-people unlinks them)."""
        with self._lock:
            self._fresh()
            hit = self._cache.get("not_people")
            if hit is None:
                try:
                    hit = frozenset(r[0] for r in self.reg.db.execute(
                        "SELECT id FROM person WHERE status=?", (getattr(self._PR, "NOT_PERSON", "not_person"),)))
                except sqlite3.Error:
                    hit = frozenset()
                self._cache["not_people"] = hit
            return hit

    def name_words(self, fold) -> dict[str, set]:
        """Every word of the active people's names, folded with `fold`, with the ids of who has it."""
        out: dict[str, set] = {}
        with self._lock:
            self._fresh()
            for r in self.reg.db.execute("SELECT a.text, p.id FROM alias a JOIN person p ON p.id=a.person_id "
                                         "WHERE p.status='active'"):
                for word in self.N.tokens(r["text"]):
                    for part in re.findall(r"[^\W_]+", word):
                        out.setdefault(fold(part), set()).add(r["id"])
        return out

    def by_tg(self, uid: str) -> Person | None:
        with self._lock:
            self._fresh()
            pid = self.reg.by_identifier("tg", str(uid))
            return self._person(pid) if pid else None

    def owner_of_namespace(self, ns: str) -> Person | None:
        """The person whose OWN namespace this is (tg_<uid> / gmail_<email>), else None."""
        with self._lock:
            self._fresh()
            return self._owner_of_namespace(ns)

    def _owner_of_namespace(self, ns: str) -> Person | None:
        if not ns:
            return None
        if ns.startswith("tg_"):
            pid = self.reg.by_identifier("tg", ns[3:])
            return self._person(pid) if pid else None
        if ns.startswith("gmail_"):
            m = self._cache.get("gmail_ns")
            if m is None:
                m = {}
                for r in self.reg.db.execute("SELECT value, person_id FROM identifier WHERE kind='email'"):
                    m.setdefault(gmail_namespace(r["value"]), set()).add(self.reg.resolve(r["person_id"]))
                self._cache["gmail_ns"] = m
            pids = m.get(ns, set())
            return self._person(next(iter(pids))) if len(pids) == 1 else None
        return None

    def unique_name(self, name: str) -> str | None:
        """Person id when the folded name has 2+ tokens and is an alias of exactly one active person."""
        with self._lock:
            self._fresh()
            return self._unique_name(name)

    def _unique_name(self, name: str) -> str | None:
        k = self.N.key(name or "")
        if len(k.split()) < 2:
            return None
        ck = ("u", k)
        if ck not in self._cache:
            rows = self.reg.db.execute(
                "SELECT DISTINCT p.id FROM alias a JOIN person p ON p.id=a.person_id "
                "WHERE p.status='active' AND a.norm=?", (k,)).fetchall()
            self._cache[ck] = rows[0]["id"] if len(rows) == 1 else None
        return self._cache[ck]

    def identify(self, name: str, ns: str | None = None, node_pid: str | None = None) -> str | None:
        """Graph entity -> person id: its stored person_id (merge-resolved), else the own-namespace
        partner rule, else the unique 2+-token name rule. Same rules as the linker."""
        with self._lock:
            self._fresh()
            if node_pid:
                p = self._person(node_pid)
                if p:
                    return p.id
            k = self.N.key(name or "")
            if len(k.split()) < 2:               # never on a bare first name, own namespace included
                return None
            own = self._owner_of_namespace(ns or "")
            if own and k in own.keys:
                return own.id
            return self._unique_name(name)

    def is_owner(self, pid: str | None) -> bool:
        p = self.person(pid) if pid else None
        return bool(p and p.owner)

    def owner(self) -> Person | None:
        """The registry's owner record (is_owner), or None."""
        with self._lock:
            self._fresh()
            row = self.reg.db.execute(
                "SELECT id FROM person WHERE is_owner=1 AND status='active' ORDER BY id LIMIT 1").fetchone()
            return self._person(row["id"]) if row else None

    # ── query resolution ────────────────────────────────────────────────────────────────────────
    def resolve(self, query: str) -> Resolution:
        """A query (person id, identifier, or name in any script/order) -> one person, or candidates.

        Only an EXACT folded name resolves (or a `p_…` id / email / phone / tg id / voice id).
        Registry.find() also matches names that merely start/end with the query and bare first names;
        those are returned as `suggestions` and never resolve — otherwise a place or a company asked
        about («Мадрид») is hijacked by a contact who happens to contain it («Carl Madrigal CF»).

        Several exact matches are narrowed to the single one that has a Telegram chat: the registry
        still holds unmerged duplicates (a contacts copy and a Telegram copy of one human) and the chat
        is where the graph knows them. The records passed over are returned in `others` so the caller
        can say so. Anything still plural is ambiguous: the caller lists `candidates` and asks."""
        q = (query or "").strip()
        if not q:
            return Resolution()
        with self._lock:
            self._fresh()
            if PID_RE.match(q):
                return Resolution(person=self._person(q))
            for kind in ("email", "phone", "tg", "voice"):
                pid = self.reg.by_identifier(kind, q)
                if pid:
                    return Resolution(person=self._person(pid))
            k = self.N.key(q)
            if not k:
                return Resolution()
            ids = dict.fromkeys(self.reg.resolve(r["id"]) for r in self.reg.db.execute(
                "SELECT DISTINCT p.id FROM alias a JOIN person p ON p.id=a.person_id "
                "WHERE p.status='active' AND a.norm=?", (k,)))
            pool = [p for p in (self._person(i) for i in ids) if p]
            if not pool:
                sugg = list(dict.fromkeys(self.reg.resolve(r["id"]) for r in self.reg.find(q, limit=8)))
                return Resolution(suggestions=[p for p in (self._person(i) for i in sugg) if p])
            if len(pool) == 1:
                return Resolution(person=pool[0])
            chat = [p for p in pool if p.tg]
            if len(chat) == 1:
                return Resolution(person=chat[0], others=[p for p in pool if p is not chat[0]])
            pool.sort(key=lambda p: (not p.tg, -p.n_identifiers, p.name))
            return Resolution(candidates=pool)

    def mentions(self, text: str, max_people: int = 3, max_tokens: int = 200) -> list[Person]:
        """Registry people named in free text by a unique 2-3 token name (never a bare first name)."""
        toks = self.N.tokens(text or "")[:max_tokens]
        out: list[Person] = []
        seen: set[str] = set()
        i = 0
        with self._lock:
            self._fresh()
            while i < len(toks) and len(out) < max_people:
                for n in (3, 2):
                    if i + n <= len(toks):
                        pid = self._unique_name(" ".join(toks[i:i + n]))
                        if pid:
                            if pid not in seen:
                                p = self._person(pid)
                                if p and not p.owner:
                                    seen.add(pid)
                                    out.append(p)
                            i += n
                            break
                else:
                    i += 1
        return out


def disambiguation(query: str, candidates: list[Person], limit: int = 8) -> str:
    lines = [f"'{query}' matches {len(candidates)} people in the people registry — ask the user which one, "
             f"then call again with the person id (p_…):"]
    for p in candidates[:limit]:
        lines.append(f"- {p.name} ({p.id}) — {p.hint()}")
    if len(candidates) > limit:
        lines.append(f"- … and {len(candidates) - limit} more (use a fuller name)")
    return "\n".join(lines)


def suggestions_note(suggestions: list[Person], limit: int = 5) -> str:
    if not suggestions:
        return ""
    return ("People registry — no one is called exactly that; similar names: "
            + "; ".join(f"{p.name} ({p.id})" for p in suggestions[:limit])
            + ". If one of them is meant, call again with the id.")


def others_note(query: str, others: list[Person], limit: int = 4) -> str:
    if not others:
        return ""
    ids = ", ".join(f"{p.name} ({p.id})" for p in others[:limit])
    more = f" +{len(others) - limit}" if len(others) > limit else ""
    return (f"_Note: the registry also has {len(others)} other record(s) named '{query}' without a chat: "
            f"{ids}{more}. If you meant one of them, call again with its id._")


def from_env() -> PeopleLink | None:
    """Fail-open constructor: None when the registry code or DB is not reachable."""
    if os.environ.get("GRAPH_TOOLS_PEOPLE", "1").lower() in ("0", "false", "no", "off"):
        return None
    try:
        return PeopleLink(default_db_path())
    except Exception as exc:  # noqa: BLE001
        print(f"people registry unavailable, using roster only: {exc}", file=sys.stderr)
        return None


# ── linker rules (shared with link_people.py) ──────────────────────────────────────────────────────

class LinkIndex:
    """Everything the linker needs from the registry, loaded once in bulk."""

    def __init__(self, ns_owner: dict[str, str], keys_by_pid: dict[str, set[str]],
                 name_owner: dict[str, str], ambiguous_keys: set[str], key_fn):
        self.ns_owner = ns_owner              # own namespace -> person id
        self.keys_by_pid = keys_by_pid        # person id -> folded alias keys (any token count)
        self.name_owner = name_owner          # 2+-token key -> the ONE person with that alias
        self.ambiguous_keys = ambiguous_keys  # 2+-token keys shared by several people (not linked)
        self.key = key_fn

    @classmethod
    def from_db(cls, db: sqlite3.Connection, N, resolve) -> "LinkIndex":
        active = {r[0] for r in db.execute("SELECT id FROM person WHERE status='active'")}
        keys_by_pid: dict[str, set[str]] = {}
        holders: dict[str, set[str]] = {}
        for pid, norm in db.execute("SELECT person_id, norm FROM alias"):
            pid = resolve(pid)
            if pid in active and norm:
                keys_by_pid.setdefault(pid, set()).add(norm)
                holders.setdefault(norm, set()).add(pid)
        ns_sets: dict[str, set[str]] = {}
        for kind, value, pid in db.execute("SELECT kind, value, person_id FROM identifier WHERE kind IN ('tg','email')"):
            pid = resolve(pid)
            if pid in active:
                ns = tg_namespace(value) if kind == "tg" else gmail_namespace(value)
                ns_sets.setdefault(ns, set()).add(pid)
        ns_owner = {ns: next(iter(p)) for ns, p in ns_sets.items() if len(p) == 1}
        multi = {k: p for k, p in holders.items() if len(k.split()) >= 2}
        name_owner = {k: next(iter(p)) for k, p in multi.items() if len(p) == 1}
        return cls(ns_owner, keys_by_pid, name_owner, {k for k, p in multi.items() if len(p) > 1}, N.key)

    def desired(self, name: str, ns: str) -> tuple[str | None, str | None]:
        """(person_id, rule) this entity should carry, or (None, None)."""
        k = self.key(name or "")
        if len(k.split()) < 2:                   # never on a bare first name, own namespace included
            return None, None
        own = self.ns_owner.get(ns or "")
        if own and k in self.keys_by_pid.get(own, ()):
            return own, "own"
        pid = self.name_owner.get(k)
        if pid:
            return pid, "name"
        return None, None


def plan_links(nodes, index: LinkIndex) -> list[dict]:
    """Changes that make every node's person_id equal to the desired one (idempotent).

    nodes: iterable of {uuid, name, g, pid, rule}. Returns [{uuid, name, g, old, pid, rule}] where
    pid None means REMOVE (a stale link: alias removed, identifier split, or a merge that changed the
    surviving id — merged ids never survive because only ACTIVE people are link targets)."""
    out = []
    for n in nodes:
        pid, rule = index.desired(n.get("name"), n.get("g"))
        if n.get("pid") != pid or (pid and n.get("rule") != rule):
            out.append({"uuid": n["uuid"], "name": n.get("name"), "g": n.get("g"), "old": n.get("pid"),
                        "pid": pid, "rule": rule})
    return out
