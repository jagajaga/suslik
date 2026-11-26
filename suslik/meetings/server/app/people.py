# SPDX-License-Identifier: AGPL-3.0-only
"""The owner's people registry (the bot's `people-registry` skill), as the meetings service sees it.

The registry is the single authority on who is who across Telegram, Google Contacts, the calendar,
email, phone and meeting voices. Its code and SQLite database live in the bot's part of the repository and are mounted
into the container (code read-only, database read-write). Nothing is vendored: the modules are
imported from PEOPLE_REGISTRY_DIR at runtime, and everything fails open - without the registry the
people endpoints answer 503 and voices work exactly as before.

The database is shared with the Telegram bot and host jobs, so every use opens its own connection
(the registry's 30 s busy timeout, autocommit = short transactions) and closes it before returning;
nothing holds a connection across requests.

Voices: whenever a voice gets a name (app, Telegram, Obsidian, merges), `on_voices_changed` links
it to a registry person (`Registry.link_voice`), and a merged voice's person gets the surviving
voice id too, so the registry's identifier rule unites them.
"""

from __future__ import annotations

import importlib
import json
import logging
import re
import sys
import threading
import time
from contextlib import contextmanager, nullcontext
from pathlib import Path

log = logging.getLogger("suslik.meetings.people")

# Where a name or identifier came from -> the chip the app shows.
ALIAS_SOURCES = {"telegram": "telegram", "conversations": "telegram", "aliases": "telegram",
                 "google-contacts": "contacts", "calendar": "calendar", "voice": "voice", "meeting-sync": "voice"}
KIND_SOURCES = {"tg": "telegram", "gcontact": "contacts", "voice": "voice", "wa": "whatsapp"}
SOURCE_ORDER = ("voice", "telegram", "contacts", "calendar", "whatsapp")
VERDICTS = ("same", "different", "skip")
KINDS = ("tg", "email", "phone", "voice", "wa", "gcontact")
# The tag on what this service writes to the registry. Compatibility: the registry and the bot's people notes know this
# service by its former name, and existing records carry it, so the tag (and reading it, ALIAS_SOURCES) stays.
SOURCE = "meeting-sync"
# person.status of a record the owner marked as not a person (people_registry.NOT_PERSON) and what it can be instead.
NOT_PERSON = "not_person"
NOT_PERSON_KINDS = ("bot", "channel", "group", "junk")


class Unavailable(RuntimeError):
    """The registry code or database is not mounted (people features are off)."""


def _like(s: str) -> str:
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _name_key(name: str) -> str:
    return " ".join(name.casefold().split())


class Session:
    """One short-lived registry connection plus the queries the meetings service needs."""

    def __init__(self, reg, match, names):
        self.reg, self.M, self.N = reg, match, names
        self.db = reg.db

    # ------------------------------------------------------------------ lookups
    def active(self, pid: str | None) -> str | None:
        """The surviving person for an id, or None."""
        if not pid:
            return None
        pid = self.reg.resolve(pid)
        row = self.reg.person(pid)
        return pid if row is not None and row["status"] == "active" else None

    def record(self, pid: str | None) -> str | None:
        """The surviving record for an id: a person, or one the owner marked as not a person; else None."""
        if not pid:
            return None
        pid = self.reg.resolve(pid)
        row = self.reg.person(pid)
        return pid if row is not None and row["status"] in ("active", NOT_PERSON) else None

    def not_people(self) -> list[dict]:
        """Records marked as not a person, newest first: {id, name, what, decidedAt}."""
        return [{"id": r["id"], "name": r["name"], "what": r["what"], "decidedAt": r["decided_at"]}
                for r in self.reg.not_people()]

    def by_voice(self, voice_id: str) -> str | None:
        return self.active(self.reg.by_identifier("voice", voice_id))

    def voice_map(self) -> dict[str, list[str]]:
        """person -> the meeting voice ids linked to them."""
        out: dict[str, list[str]] = {}
        for r in self.db.execute("SELECT person_id, value FROM identifier WHERE kind='voice' ORDER BY value"):
            out.setdefault(self.reg.resolve(r["person_id"]), []).append(r["value"])
        return out

    def names(self, pids) -> dict[str, str]:
        pids, out = list(pids), {}
        for i in range(0, len(pids), 500):
            chunk = pids[i:i + 500]
            marks = ",".join("?" * len(chunk))
            out.update({r["id"]: r["display_name"] for r in
                        self.db.execute(f"SELECT id, display_name FROM person WHERE id IN ({marks})", chunk)})
        return out

    def search(self, query: str) -> dict[str, float]:
        """Candidates for a query -> rank (0 = exact; a display-name match beats another alias). Names match in any script and word order, by word
        prefix ("алекс пет" finds "Aleksandr Petrov"); emails and phone numbers by substring.
        An empty query lists everyone with a meeting voice."""
        q = query.strip()
        found: dict[str, float] = {}

        def add(pid, rank):
            pid = self.active(pid)
            if pid and rank < found.get(pid, 99):
                found[pid] = rank

        if not q:
            for r in self.db.execute("SELECT DISTINCT person_id FROM identifier WHERE kind='voice'"):
                add(r["person_id"], 1)
            return found
        for kind in ("email", "phone", "tg"):
            add(self.reg.by_identifier(kind, q), 0)
        if ("@" in q or "." in q) and not re.search(r"\s", q):  # an address or a domain
            for r in self.db.execute("SELECT person_id FROM identifier WHERE kind='email' AND value LIKE ? ESCAPE '\\' LIMIT 50",
                                     (f"%{_like(q.lower())}%",)):
                add(r["person_id"], 1)
        digits = re.sub(r"\D", "", q)
        if len(digits) >= 4 and len(digits) >= 0.6 * len(re.sub(r"[\s()+\-.]", "", q)):
            for r in self.db.execute("SELECT person_id FROM identifier WHERE kind IN ('phone','wa') AND value LIKE ? LIMIT 50",
                                     (f"%{digits}%",)):
                add(r["person_id"], 1)
        words = [w for w in (self.N.fold(t) for t in self.N.tokens(q)) if w]
        if words:
            key = self.N.key(q)
            cond = " AND ".join("(' ' || a.norm) LIKE ? ESCAPE '\\'" for _ in words)
            rows = self.db.execute(
                f"SELECT a.person_id, a.norm, a.text = p.display_name AS main FROM alias a JOIN person p ON p.id=a.person_id "
                f"WHERE p.status='active' AND {cond} LIMIT 400", [f"% {_like(w)}%" for w in words])
            for r in rows:
                add(r["person_id"], (0 if r["norm"] == key else 2) + (0 if r["main"] else 0.5))
        if len(q) >= 2 or not words:
            for r in self.db.execute("SELECT a.person_id FROM alias a JOIN person p ON p.id=a.person_id "
                                     "WHERE p.status='active' AND a.text LIKE ? ESCAPE '\\' LIMIT 100", (f"%{_like(q)}%",)):
                add(r["person_id"], 3)
        return found

    def summary(self, pid: str) -> dict:
        """What a list row shows: name, a few other names, where we know them from, hints."""
        c = self.reg.card(pid)
        srcs = {ALIAS_SOURCES.get(r["source"]) for r in
                self.db.execute("SELECT DISTINCT source FROM alias WHERE person_id=?", (c["id"],))}
        hints = set()
        for i in c["identifiers"]:
            srcs |= {KIND_SOURCES.get(i["kind"]), ALIAS_SOURCES.get(i["source"])}
            if i["kind"] == "email":
                hints.add(i["value"].split("@")[-1])
            elif i["kind"] in ("phone", "wa") and len(i["value"]) >= 4:
                hints.add("…" + i["value"][-4:])
        others = [a for a in c["aliases"] if a != c["name"]]
        return {"id": c["id"], "name": c["name"], "owner": c["owner"], "aliases": others[:3],
                "sources": [s for s in SOURCE_ORDER if s in srcs], "hints": sorted(hints)[:3],
                "voices": [i["value"] for i in c["identifiers"] if i["kind"] == "voice"]}

    def card(self, pid: str) -> dict:
        c = self.reg.card(pid)
        out = self.summary(c["id"])
        out["aliases"] = [a for a in c["aliases"] if a != c["name"]]
        out["identifiers"] = [{"kind": i["kind"], "value": i["value"], "source": i["source"], "verified": bool(i["verified"])}
                              for i in c["identifiers"]]
        out["notPerson"] = c.get("not_person")      # what the owner said it is instead (bot, channel, group, junk), or None
        return out

    def full_name_match(self, name: str) -> dict | None:
        """The one active person whose full name (2+ words, any script/order) is exactly this name."""
        if len(self.N.tokens(name)) < 2:
            return None
        rows = self.db.execute("SELECT DISTINCT p.id, p.display_name FROM alias a JOIN person p ON p.id=a.person_id "
                               "WHERE p.status='active' AND a.norm=?", (self.N.key(name),)).fetchall()
        return {"id": rows[0]["id"], "name": rows[0]["display_name"]} if len(rows) == 1 else None

    # ------------------------------------------------------------------ "same person?" questions
    def questions(self, n: int) -> tuple[list[dict], int]:
        groups = self.M.groups(self.reg, 10**6)
        for g in groups[:n]:
            g["why"] = ""
            if g["cids"]:
                row = self.db.execute("SELECT evidence FROM candidate WHERE id=?", (g["cids"][0],)).fetchone()
                try:
                    g["why"] = (json.loads(row["evidence"] or "{}") or {}).get("why", "") if row else ""
                except ValueError:
                    pass
        return groups[:n], len(groups)

    # ------------------------------------------------------------------ voices
    def link_to(self, voice_id: str, pid: str) -> str:
        """Attach a voice to exactly this person (moving it off whoever had it)."""
        pid = self.reg.resolve(pid)
        current = self.reg.by_identifier("voice", voice_id)
        if current == pid:
            return pid
        if current:
            self.db.execute("DELETE FROM identifier WHERE kind='voice' AND value=?", (voice_id,))
        return self.reg.add_identifier(pid, "voice", voice_id, SOURCE, verified=True)

    def voice_merged(self, src: str, dst: str) -> None:
        """Voice src was folded into dst: src's person also owns dst (the registry then merges them)."""
        pid = self.reg.by_identifier("voice", src)
        if pid and src != dst:
            self.reg.add_identifier(pid, "voice", dst, SOURCE, verified=True)


class People:
    """Entry point; holds no connection. All methods except the HTTP-facing ones never raise."""

    RETRY_S = 60.0

    def __init__(self, code_dir: Path | str | None, db_path: Path | str | None):
        self.code_dir = Path(code_dir) if code_dir else None
        self.db_path = Path(db_path) if db_path else None
        self._mods = None
        self._failed_at: float | None = None
        self._lock = threading.Lock()
        self._prefer: dict[str, str] = {}  # voice name -> the registry person the user picked for it

    def _modules(self):
        if self._mods:
            return self._mods
        with self._lock:
            if self._mods:
                return self._mods
            if self._failed_at is not None and time.time() - self._failed_at < self.RETRY_S:
                raise Unavailable("people registry is not available")
            try:
                if not self.code_dir or not (self.code_dir / "people_registry.py").is_file():
                    raise Unavailable(f"no people registry code in {self.code_dir}")
                if str(self.code_dir) not in sys.path:
                    sys.path.insert(0, str(self.code_dir))
                self._mods = tuple(importlib.import_module(m) for m in ("people_registry", "people_match", "people_names"))
            except Exception as exc:  # noqa: BLE001 - fail open
                self._failed_at = time.time()
                log.warning("people registry off: %s", exc)
                raise exc if isinstance(exc, Unavailable) else Unavailable(str(exc)) from exc
            log.info("people registry: %s", self.db_path)
            return self._mods

    @property
    def available(self) -> bool:
        try:
            self._modules()
        except Unavailable:
            return False
        return bool(self.db_path and self.db_path.is_file())

    @contextmanager
    def session(self):
        R, M, N = self._modules()
        if not self.db_path or not self.db_path.is_file():  # never let the registry create an empty database here
            raise Unavailable(f"no people registry database at {self.db_path}")
        reg = R.Registry(self.db_path)
        try:
            yield Session(reg, M, N)
        finally:
            reg.db.close()

    # ------------------------------------------------------------------ voices (called under VOICE_LOCK)
    def attach(self, bank) -> None:
        listeners = bank.listeners
        if self.on_voices_changed not in listeners:
            listeners.append(self.on_voices_changed)

    def prefer(self, name: str, person_id: str | None):
        """While naming a voice `name`, link it to this registry person (the user picked them)."""
        if not person_id:
            return nullcontext()

        @contextmanager
        def ctx():
            self._prefer[_name_key(name)] = person_id
            try:
                yield
            finally:
                self._prefer.pop(_name_key(name), None)
        return ctx()

    def _sync_voice(self, s: Session, bank, vid: str) -> bool:
        p = bank.people.get(vid)
        if p and not p.get("owner") and not p.get("name") and p.get("registry_name"):
            # The user took the name back: the voice no longer belongs to that registry person.
            s.db.execute("DELETE FROM identifier WHERE kind='voice' AND value=?", (vid,))
            p.pop("registry_name", None)
            return True
        if not p or p.get("owner") or not p.get("name"):
            return False
        name = p["name"]
        current = s.reg.by_identifier("voice", vid)
        picked = s.active(self._prefer.get(_name_key(name)))
        if picked:
            if current != picked:
                s.link_to(vid, picked)
        elif p.get("registry_name") == name and current:
            return False
        else:
            s.reg.link_voice(vid, name, SOURCE)
        p["registry_name"] = name
        return True

    def on_voices_changed(self, bank, affected: set[str], remap: dict[str, str]) -> None:
        """Voices were named, renamed or merged: keep the registry in step (named voices first, so a
        merge then unites their people)."""
        if not self.available:
            return
        try:
            with self.session() as s:
                for vid in sorted({bank.resolve_id(v) for v in set(affected) | set(remap.values())}):
                    self._sync_voice(s, bank, vid)
                for src, dst in remap.items():
                    s.voice_merged(src, bank.resolve_id(dst))
        except Exception:  # noqa: BLE001 - the registry is a bonus; naming must never fail because of it
            log.exception("people registry update failed")

    def backfill(self, bank) -> int:
        """Link every named voice the registry does not know yet (idempotent). Returns how many changed."""
        if not self.available:
            return 0
        n = 0
        try:
            with self.session() as s:
                for vid in sorted(bank.people):
                    n += self._sync_voice(s, bank, vid)
        except Exception:  # noqa: BLE001
            log.exception("people registry backfill failed")
        return n

    def full_name_matches(self, names) -> dict[str, dict]:
        """name -> the one registry person with exactly that full name (for name suggestions)."""
        names = {n for n in names if n}
        if not names or not self.available:
            return {}
        try:
            with self.session() as s:
                return {n: m for n in names if (m := s.full_name_match(n))}
        except Exception:  # noqa: BLE001
            log.exception("people registry lookup failed")
            return {}
