#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Two-way sync between the people registry and the Obsidian vault's People/<Name>.md notes.

Runs every ~10 minutes (systemd user timer people-notes.timer). One note per person, keyed by the
`person_id` frontmatter key, never by file name.

1. Read-back (Obsidian -> registry), against the state last written (table note_state):
   aliases added/removed, emails/phones added (removals are logged, not applied), `same_as: [[Other]]`
   (merge, the absorbed note is folded into the survivor's), `not_same: [[Other]]`, a renamed file
   (renames the person), a deleted note (remembered: not recreated until the person gets new user
   input), and adoption of hand-written notes without a person_id that resolve to exactly one person.
2. Projection (registry -> Obsidian): registry-owned frontmatter keys plus a generated block between
   PEOPLE_START/PEOPLE_END markers. Every other key and everything outside the block is left
   byte-for-byte. A file is written only when its content changes (the vault syncs to devices).

Who gets a note: people with real interaction (Telegram, a meeting voice, a calendar attendee, the
owner, anyone the user touched) or who already have one - not phone-book-only contacts.

  people_notes.py [--dry-run] [--vault PATH]      prints a one-line JSON summary
Env: PEOPLE_VAULT (vault root; default /vault inside the gateway container, else VAULT_HOST_DIR from the settings),
     PEOPLE_DB, BOT_ROOT (calendar-events.jsonl), MEETING_SYNC_DATA (voice bank + jobs).
"""
import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
import unicodedata
from collections import defaultdict
from datetime import date
from pathlib import Path

import people_match as M
import people_names as N
from people_registry import SPELLING_SOURCE, Registry, norm_identifier

START, END = "<!-- people:start -->", "<!-- people:end -->"
FOLDER = "People"
# registry-owned frontmatter keys, in the order they are added to a note
MANAGED = ("person_id", "aliases", "telegram", "emails", "phones", "last_contact", "tags", "same_as", "not_same")
WARN_DAYS = 7
SERVICE_TG = ("777000", "454000", "42777")   # Telegram's own notification accounts
MAX_LISTED = 10
STATE_SCHEMA = """
CREATE TABLE IF NOT EXISTS note_state (
  person_id TEXT PRIMARY KEY, path TEXT NOT NULL, written TEXT NOT NULL, written_at REAL,
  deleted_at REAL, user_sig TEXT, warnings TEXT);
"""
SOURCE_LABEL = {"telegram": "Telegram", "conversations": "Telegram", "aliases": "Telegram", "google-contacts": "Contacts",
                "calendar": "Calendar", "voice": "Meetings", "meeting-sync": "Meetings", "owner": "you", "user": "you"}


def default_vault() -> Path:
    if os.environ.get("PEOPLE_VAULT"):
        return Path(os.environ["PEOPLE_VAULT"])
    if Path("/vault").is_dir():   # the gateway container mounts the vault at /vault
        return Path("/vault")
    return Path(_settings().get("VAULT_HOST_DIR") or Path.home() / "obsidian" / "data" / "vault")


def _settings():
    sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..", "config"))
    import instance_settings
    return instance_settings


def bot_root() -> Path:
    return Path(os.environ.get("BOT_ROOT") or _settings().get("PROJECT_ROOT") or Path(__file__).resolve().parents[3])


def meeting_sync_data() -> Path:
    return Path(os.environ.get("MEETING_SYNC_DATA") or _settings().get("MEETING_SYNC_DATA"))


# ====================================================================== frontmatter (YAML subset)
KEY_RE = re.compile(r"^([^\s#\-'\"][^:]*?):(?:[ \t]+(.*?))?[ \t]*$")
PLAIN_RE = re.compile(r"[^\W\d_][\w .'()\-]*", re.U)
DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
YAML_WORDS = {"true", "false", "yes", "no", "on", "off", "null", "y", "n"}
LINK_RE = re.compile(r"\[\[([^\]|#]+)(?:[#|][^\]]*)?\]\]")


def split_note(text: str) -> tuple:
    """(frontmatter text or None, body). The frontmatter text excludes the --- fences."""
    if not (text.startswith("---\n") or text.startswith("---\r\n")):
        return None, text
    lines = text.splitlines(keepends=True)
    for i in range(1, len(lines)):
        if lines[i].rstrip() == "---":
            return "".join(lines[1:i]), "".join(lines[i + 1:])
    return None, text


def parse_fm(fm: str) -> list:
    """[[key, [raw lines]], ...]; continuation lines (block list items, comments) stay with their key."""
    entries = []
    for line in fm.splitlines(keepends=True):
        if not line.endswith("\n"):
            line += "\n"
        m = KEY_RE.match(line.rstrip("\r\n"))
        if m and not line[0].isspace():
            entries.append([m.group(1).strip(), [line]])
        elif entries:
            entries[-1][1].append(line)
        else:
            entries.append([None, [line]])
    return entries


def _strip_comment(s: str) -> str:
    quote = None
    for i, c in enumerate(s):
        if quote:
            if c == quote:
                quote = None
        elif c in "\"'" and (i == 0 or s[i - 1] in " [,"):
            quote = c
        elif c == "#" and (i == 0 or s[i - 1] in " \t"):
            return s[:i]
    return s


def _scalar(s: str) -> str:
    s = s.strip()
    if len(s) >= 2 and s[0] == s[-1] == '"':
        try:
            return str(json.loads(s))
        except ValueError:
            return s[1:-1]
    if len(s) >= 2 and s[0] == s[-1] == "'":
        return s[1:-1].replace("''", "'")
    return s


def _flow(s: str) -> list:
    inner = s[1:-1] if s.endswith("]") else s[1:]
    items, cur, depth, quote = [], "", 0, None
    for c in inner:
        if quote:
            cur += c
            if c == quote:
                quote = None
            continue
        if c in "\"'" and not cur.strip():
            quote = c
        elif c == "[":
            depth += 1
        elif c == "]":
            depth -= 1
        elif c == "," and depth == 0:
            items.append(cur)
            cur = ""
            continue
        cur += c
    items.append(cur)
    out = []
    for it in items:
        it = it.strip()
        if it.startswith("[") and it.endswith("]") and not it.startswith("[["):
            it = "[" + it + "]"   # YAML reads an unquoted [[Link]] as a nested list: it was meant as a link
        if it:
            out.append(_scalar(it))
    return out


def fm_value(lines: list):
    """str, list or None for one entry's raw lines."""
    rest = _strip_comment(lines[0].rstrip("\r\n").split(":", 1)[1]).strip()
    if rest:
        return _flow(rest) if rest.startswith("[") else _scalar(rest)
    items = []
    for line in lines[1:]:
        s = line.strip()
        if s == "-" or s.startswith("- "):
            v = _strip_comment(s[1:]).strip()
            items.append(_flow(v) if v.startswith("[") and not v.startswith("[[") else _scalar(v))
    flat = []
    for it in items:
        flat.extend(it if isinstance(it, list) else [it])
    return flat or None


def as_list(v) -> list:
    if v is None or v == "":
        return []
    return [str(x) for x in v if str(x).strip()] if isinstance(v, list) else [str(v)]


def fm_get(entries: list, key: str):
    for k, lines in entries:
        if k == key:
            return fm_value(lines)
    return None


def refs(entries: list, key: str) -> list:
    """Wikilink targets (or plain names) listed under same_as / not_same."""
    for k, lines in entries:
        if k == key:
            raw = "".join(lines).split(":", 1)[1]
            found = [m.strip() for m in LINK_RE.findall(raw)]
            return found or [x.strip() for x in as_list(fm_value(lines)) if x.strip()]
    return []


def q(v: str) -> str:
    """YAML scalar: plain when unambiguous, otherwise a double-quoted (JSON-compatible) string."""
    v = str(v)
    if DATE_RE.fullmatch(v) or (PLAIN_RE.fullmatch(v) and not v.endswith(" ") and v.lower() not in YAML_WORDS):
        return v
    return json.dumps(v, ensure_ascii=False)


def emit(key: str, v) -> str:
    if isinstance(v, list):
        if not v:
            return key + ": []\n"
        return key + ":\n" + "".join("  - " + q(x) + "\n" for x in v)
    return key + ": " + q(v) + "\n"


def build_fm(entries: list, managed: dict) -> str:
    """Registry keys rendered in place (new ones appended), every other entry kept verbatim."""
    out, seen = [], set()
    for key, lines in entries:
        if key in managed:
            if key not in seen and managed[key] is not None:
                out.append(emit(key, managed[key]))
            seen.add(key)
        else:
            out.append("".join(lines))
    for key in MANAGED:
        if key in managed and key not in seen and managed[key] is not None:
            out.append(emit(key, managed[key]))
    return "---\n" + "".join(out) + "---\n"


# ====================================================================== managed block
def split_block(body: str):
    s = body.find(START)
    e = body.find(END, s + len(START)) if s >= 0 else -1
    if s < 0 or e < 0:
        return None
    return body[:s], body[s:e + len(END)], body[e + len(END):]


def put_block(body: str, block: str) -> str:
    parts = split_block(body)
    if parts:
        return parts[0] + block + parts[2]
    if not body.strip():
        return block + "\n"
    m = re.match(r"(?:[ \t]*\r?\n)*# [^\n]*\n", body)   # after a leading H1, if the note has one
    if m:
        return body[:m.end()] + "\n" + block + "\n" + body[m.end():]
    return block + "\n\n" + body


def user_content(body: str) -> str:
    parts = split_block(body)
    if not parts:
        return body.strip()
    return "\n\n".join(x for x in (parts[0].strip(), parts[2].strip()) if x)


# ====================================================================== file names
def safe_stem(name: str, fallback: str) -> str:
    s = unicodedata.normalize("NFC", name or "")
    s = re.sub(r'[\\/:*?"<>|#^\[\]\x00-\x1f]', " ", s)
    s = re.sub(r"\s+", " ", s).strip().lstrip(".").strip()
    while len(s.encode("utf-8")) > 120:
        s = s[:-1]
    s = s.rstrip(" .")
    return s or fallback


def base_stem(stem: str) -> str:
    return re.sub(r" \(\d+\)$", "", stem)


def fold_path(rel: str) -> str:
    return unicodedata.normalize("NFC", rel).casefold()   # phones/macOS: case-insensitive file systems


# ====================================================================== the world outside the registry
def _head(p: Path, n: int = 4096) -> str:
    with open(p, "rb") as f:
        return f.read(n).decode("utf-8", "replace")


def _tail(p: Path, n: int = 8192) -> str:
    with open(p, "rb") as f:
        f.seek(0, 2)
        size = f.tell()
        f.seek(max(0, size - n))
        return f.read().decode("utf-8", "replace")


class World:
    """Telegram chats, recorded meetings and calendar events, indexed for the people they involve."""

    def __init__(self, vault: Path, root: Path | None = None, msync: Path | None = None, today: str | None = None):
        self.vault = vault
        self.today = today or date.today().isoformat()
        self.missing: list[str] = []
        self.tg: dict[str, dict] = {}                         # uid -> {link, count, last}
        self.meetings: dict[str, dict] = {}                   # meeting_id -> {link, date, title}
        self.by_voice: dict[str, set] = defaultdict(set)      # voice id -> meeting ids
        self.by_speaker: dict[str, set] = defaultdict(set)    # full-name key -> meeting ids
        self.by_email: dict[str, set] = defaultdict(set)      # attendee email -> event keys
        self.events: dict[tuple, str] = {}                    # (start, title) -> title
        self._telegram()
        self._meetings(msync or meeting_sync_data())
        self._calendar(root or bot_root())

    def _telegram(self):
        base = self.vault / "Telegram"
        if not base.is_dir():
            self.missing.append("Telegram")
            return
        best: dict[str, tuple] = {}
        for p in sorted(base.rglob("*.md")):
            try:
                fm, body = split_note(_head(p))
            except OSError:
                continue
            cid = str(fm_get(parse_fm(fm), "chat_id") or "") if fm else ""
            if not cid.isdigit():
                continue                                          # groups have negative ids
            # the default account's note before an extra account's (Telegram/_<label>/, docs/modules/telegram.md)
            extra = p.relative_to(base).parts[0].startswith("_")
            rank = (p.stem.endswith("-Restored"), extra, p.stem != p.parent.name, str(p))
            if cid not in best or rank < best[cid][0]:
                best[cid] = (rank, p, body)
        for cid, (_, p, body) in best.items():
            m = re.search(r"·\s*(\d+)\s+messages", body)
            dates = re.findall(r"^\*\*(\d{4}-\d{2}-\d{2})", _tail(p), re.M)
            self.tg[cid] = {"link": p.relative_to(self.vault).with_suffix("").as_posix(),
                            "count": int(m.group(1)) if m else None, "last": dates[-1] if dates else None}

    def _meetings(self, msync: Path):
        base = self.vault / "Real Meetings"
        if not base.is_dir():
            self.missing.append("Real Meetings")
            return
        for p in sorted(base.glob("*/*.md")):
            try:
                fm, _ = split_note(_head(p))
            except OSError:
                continue
            if not fm:
                continue
            entries = parse_fm(fm)
            mid = str(fm_get(entries, "meeting_id") or p.stem)
            title = re.sub(r"^\d\d-\d\d ", "", p.stem).split(" — ")[0]
            self.meetings[mid] = {"link": p.relative_to(self.vault).with_suffix("").as_posix(),
                                  "date": str(fm_get(entries, "date") or p.parent.name)[:10], "title": title}
            for k, lines in entries:
                if k and k.startswith("speaker_"):
                    name = str(fm_value(lines) or "")
                    if len(N.tokens(name)) >= 2:
                        self.by_speaker[N.key(name)].add(mid)
        bank = {}
        try:
            bank = json.loads((msync / "voices" / "bank.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.missing.append("voice bank")
        redirects = bank.get("redirects") or {}

        def final(v):
            seen = set()
            while v in redirects and v not in seen:
                seen.add(v)
                v = redirects[v]
            return v

        for vid, v in (bank.get("people") or {}).items():
            for s in v.get("samples") or []:
                parts = str(s.get("source", "")).split(":")
                if parts[0] == "meeting" and len(parts) > 1 and parts[1] in self.meetings:
                    self.by_voice[final(vid)].add(parts[1])
        for mid in self.meetings:
            try:
                speakers = json.loads((msync / "jobs" / mid / "voices.json").read_text(encoding="utf-8")).get("speakers") or {}
            except (OSError, ValueError):
                continue
            for s in speakers.values():
                if isinstance(s, dict) and s.get("person"):
                    self.by_voice[final(s["person"])].add(mid)

    def _calendar(self, root: Path):
        path = root / "data" / "calendar-events.jsonl"
        if not path.exists():
            self.missing.append("calendar")
            return
        for line in path.open(encoding="utf-8"):
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            attendees = [str(a).lower() for a in ev.get("attendees") or []]
            if len(attendees) < 2:
                continue                                          # alone in the event: nobody else to meet
            title = re.sub(r"\s+", " ", str(ev.get("summary") or "(no title)")).replace("[[", "").replace("]]", "").strip()
            k = (str(ev.get("start") or "")[:10], title.lower())
            self.events.setdefault(k, title)
            for a in attendees:
                self.by_email[a].add(k)


# ====================================================================== registry views
def init_state(reg: Registry) -> None:
    reg.db.executescript(STATE_SCHEMA)


def user_sig(reg: Registry, pid: str) -> str:
    rows = reg.db.execute("SELECT 'alias', text FROM alias WHERE person_id=? AND source='user' UNION ALL "
                          "SELECT kind, value FROM identifier WHERE person_id=? AND source='user'", (pid, pid)).fetchall()
    return hashlib.sha1(json.dumps(sorted(tuple(r) for r in rows), ensure_ascii=False).encode()).hexdigest()


def eligible(reg: Registry, world: World) -> set:
    """People with real interaction (not phone-book-only contacts)."""
    service = ",".join("'" + t + "'" for t in SERVICE_TG)
    out = {r[0] for r in reg.db.execute(
        "SELECT id FROM person p WHERE status='active' AND (is_owner=1"
        " OR EXISTS (SELECT 1 FROM identifier i WHERE i.person_id=p.id AND (i.kind='voice' OR i.source='user'"
        "            OR (i.kind='tg' AND i.value NOT IN (" + service + "))))"
        " OR EXISTS (SELECT 1 FROM alias a WHERE a.person_id=p.id AND a.source='user'))")}
    for r in reg.db.execute("SELECT i.person_id, i.value FROM identifier i JOIN person p ON p.id=i.person_id "
                            "WHERE i.kind='email' AND p.status='active'"):
        if r[1] in world.by_email:
            out.add(r[0])
    return out


def ids_of(reg: Registry, pid: str, kind: str) -> list:
    return [r[0] for r in reg.db.execute("SELECT value FROM identifier WHERE person_id=? AND kind=? ORDER BY value", (pid, kind))]


def phone_view(v: str) -> str:
    return "+" + v if v.isdigit() else v


class Info:
    """What a note says about one person."""

    def __init__(self, reg: Registry, pid: str, world: World, unique_keys: set):
        p = reg.person(pid)
        self.pid, self.name, self.owner = pid, p["display_name"], bool(p["is_owner"])
        rows = reg.db.execute("SELECT text, source FROM alias WHERE person_id=? ORDER BY text", (pid,)).fetchall()
        aliases = [r[0] for r in rows]
        # learned spellings resolve the name everywhere but are not names to list in the note
        self.aliases = [r[0] for r in rows if r[0] != self.name and r[1] != SPELLING_SOURCE]
        self.telegram = ids_of(reg, pid, "tg")
        self.emails = ids_of(reg, pid, "email")
        self.phones = [phone_view(v) for v in ids_of(reg, pid, "phone")]
        mids = set()
        for v in ids_of(reg, pid, "voice"):
            mids |= world.by_voice.get(v, set())
        for a in aliases:
            k = N.key(a)
            if len(N.tokens(a)) >= 2 and k in unique_keys:
                mids |= world.by_speaker.get(k, set())
        self.meetings = sorted((world.meetings[m] for m in mids if m in world.meetings), key=lambda m: (m["date"], m["link"]), reverse=True)
        evs = set()
        for e in self.emails:
            evs |= world.by_email.get(e, set())
        evs = sorted(evs, reverse=True)
        self.past = [(k[0], world.events[k]) for k in evs if k[0] <= world.today]
        self.upcoming = [(k[0], world.events[k]) for k in reversed(evs) if k[0] > world.today]
        self.chats = [world.tg[u] for u in self.telegram if u in world.tg]
        lasts = [c["last"] for c in self.chats if c.get("last")]
        lasts += [m["date"] for m in self.meetings[:1]] + [d for d, _ in self.past[:1]]
        self.last_contact = max(lasts) if lasts else None
        srcs = {SOURCE_LABEL.get(r[0], r[0]) for r in reg.db.execute(
            "SELECT source FROM alias WHERE person_id=? UNION SELECT source FROM identifier WHERE person_id=?", (pid, pid)) if r[0]}
        self.sources = sorted(srcs)

    def managed(self, tags: list, extra_aliases: list) -> dict:
        user_tags = [t for t in tags if t != "person"]
        aliases = self.aliases + [a for a in extra_aliases if a not in self.aliases and a != self.name]
        return {"person_id": self.pid, "aliases": aliases, "telegram": self.telegram, "emails": self.emails,
                "phones": self.phones, "last_contact": self.last_contact, "tags": ["person"] + user_tags,
                "same_as": [], "not_same": []}

    def block(self, warnings: list) -> str:
        out = [START]
        if warnings:
            out += ["> [!warning] People sync"] + ["> - " + w for w in warnings] + [""]
        for c in self.chats:
            bits = ["[[" + c["link"] + "|Telegram chat]]"]
            if c.get("count"):
                bits.append(f"{c['count']} messages")
            if c.get("last"):
                bits.append("last " + c["last"])
            out.append("- **Telegram:** " + " · ".join(bits))
        if self.meetings:
            out.append(f"- **Recorded meetings:** {len(self.meetings)}")
            out += [f"  - {m['date']} [[{m['link']}|{m['title']}]]" for m in self.meetings[:MAX_LISTED]]
        if self.past or self.upcoming:
            head = f"- **Calendar:** {len(self.past) + len(self.upcoming)} events"
            if self.upcoming:
                d, t = self.upcoming[0]
                head += f" · next {d} {t}"
            out.append(head)
            if not self.owner:   # the owner attends everything: the list would say nothing
                out += [f"  - {d} {t}" for d, t in self.past[:MAX_LISTED]]
        out.append("- **Sources:** " + (", ".join(self.sources) or "—"))
        out.append(END)
        return "\n".join(out)


# ====================================================================== notes on disk
class Note:
    def __init__(self, vault: Path, rel: str, text: str):
        self.vault, self.rel, self.text = vault, rel, text
        fm, self.body = split_note(text)
        self.has_fm = fm is not None
        self.entries = parse_fm(fm) if fm is not None else []
        self.pid = str(fm_get(self.entries, "person_id") or "").strip() or None

    @property
    def stem(self) -> str:
        return Path(self.rel).stem

    def values(self) -> dict:
        g = lambda k: as_list(fm_get(self.entries, k))
        lc = fm_get(self.entries, "last_contact")
        return {"aliases": g("aliases"), "telegram": g("telegram"), "emails": g("emails"), "phones": g("phones"),
                "tags": [t.lstrip("#") for t in g("tags")], "last_contact": str(lc) if lc else None,
                "same_as": refs(self.entries, "same_as"), "not_same": refs(self.entries, "not_same"),
                "present": {k for k, _ in self.entries}}


def scan_notes(vault: Path) -> dict:
    out = {}
    base = vault / FOLDER
    if base.is_dir():
        for p in sorted(base.rglob("*.md")):
            rel = p.relative_to(vault).as_posix()
            if "/." in "/" + rel:
                continue
            with open(p, encoding="utf-8", newline="") as f:
                out[rel] = Note(vault, rel, f.read())
    return out


# ====================================================================== sync
class Sync:
    def __init__(self, reg: Registry, vault: Path, world: World, dry: bool = False, now: float | None = None):
        self.reg, self.vault, self.world, self.dry = reg, vault, world, dry
        self.now = now or time.time()
        init_state(reg)
        self.notes = scan_notes(vault)
        self.state = {r["person_id"]: dict(r) for r in reg.db.execute("SELECT * FROM note_state")}
        self.warn: dict[str, list] = defaultdict(list)     # note rel -> new warnings
        self.extras: dict[str, list] = {}                  # note rel -> Obsidian-only aliases
        self.rendered: dict[str, str] = {}
        self.doomed: set = set()
        self.s = {"eligible": 0, "notes": 0, "created": 0, "updated": 0, "unchanged": 0, "adopted": 0, "applied_edits": 0,
                  "merged_notes": 0, "renamed_people": 0, "moved_files": 0, "deleted_by_user": 0, "skipped_deleted": 0,
                  "ambiguous": [], "duplicates": [], "unknown_ids": [], "unmanaged": 0, "warnings": 0}

    # ------------------------------------------------------------- helpers
    def r(self, pid):
        return self.reg.resolve(pid)

    def active(self, pid) -> bool:
        p = self.reg.person(pid) if pid else None
        return p is not None and p["status"] == "active"

    def registry_values(self, pid: str) -> dict:
        info = Info(self.reg, pid, self.world, set())
        return {"aliases": info.aliases, "telegram": info.telegram, "emails": info.emails, "phones": info.phones}

    def note_for_ref(self, ref: str, managed: dict) -> str | None:
        """Person id for a same_as / not_same reference: a linked note, a note alias, a person id or a unique name."""
        t = ref.strip().split("/")[-1]
        t = t[:-3] if t.lower().endswith(".md") else t
        if t.startswith("p_") and self.reg.person(t):
            return self.r(t)
        for rel, pid in managed.items():
            if fold_path(Path(rel).stem) == fold_path(t):
                return self.r(pid)
        hits = {self.r(pid) for rel, pid in managed.items()
                if any(fold_path(a) == fold_path(t) for a in self.notes[rel].values()["aliases"])}
        if len(hits) == 1:
            return hits.pop()
        rows = self.reg.find(t)
        return rows[0]["id"] if len(rows) == 1 else None

    # ------------------------------------------------------------- 1. which note is whose
    def claim(self) -> tuple:
        """-> ({rel: pid}, {rel: baseline values or None for first sight})"""
        managed, base, taken = {}, {}, set()
        live = {pid: st for pid, st in self.state.items() if not st["deleted_at"]}
        for pid, st in live.items():                 # the note where we last wrote it
            n = self.notes.get(st["path"])
            if n and st["path"] not in taken and (n.pid in (None, pid) or self.r(n.pid) == self.r(pid)
                                                  or not any(m.pid == pid for m in self.notes.values())):
                managed[st["path"]], base[st["path"]] = pid, json.loads(st["written"])
                taken.add(st["path"])
                if n.pid and self.r(n.pid) != self.r(pid):
                    self.warn[st["path"]].append("`person_id` is managed by the sync; restored.")
        claimed = set(managed.values())
        for pid, st in live.items():                 # moved / renamed by the user
            if pid in claimed:
                continue
            moved = [rel for rel, n in self.notes.items() if n.pid == pid and rel not in taken]
            if moved:
                managed[moved[0]], base[moved[0]] = pid, json.loads(st["written"])
                taken.add(moved[0])
                claimed.add(pid)
            else:                                     # deleted by the user: remember it
                st["deleted_at"] = self.now
                st["user_sig"] = user_sig(self.reg, self.r(pid))
                self.s["deleted_by_user"] += 1
                if not self.dry:
                    self.reg.db.execute("UPDATE note_state SET deleted_at=?, user_sig=? WHERE person_id=?",
                                        (self.now, st["user_sig"], pid))
        for rel, n in self.notes.items():            # person_id typed or kept by the user, no state yet
            if rel in taken or not n.pid:
                continue
            if not self.reg.person(n.pid):
                self.s["unknown_ids"].append(rel)
                taken.add(rel)
            elif self.r(n.pid) in {self.r(p) for p in managed.values()}:
                self.s["duplicates"].append(rel)
                taken.add(rel)
            else:
                managed[rel], base[rel] = n.pid, None
                taken.add(rel)
                if n.pid in self.state:
                    self.state[n.pid]["deleted_at"] = None   # the user brought it back
        self.reserved = set()
        for rel, n in self.notes.items():            # hand-written notes: adopt when they name one person
            if rel in taken:
                continue
            pids = self.adoption_candidates(n)
            if len(pids) == 1 and pids[0] not in {self.r(p) for p in managed.values()}:
                managed[rel], base[rel] = pids[0], None
                self.s["adopted"] += 1
            elif len(pids) > 1:
                self.s["ambiguous"].append({"note": rel, "candidates": pids})
                self.reserved |= set(pids)
            elif pids:
                self.s["duplicates"].append(rel)
            else:
                self.s["unmanaged"] += 1
        return managed, base

    def adoption_candidates(self, n: Note) -> list:
        v = n.values()
        hits = set()
        for kind, vals in (("email", v["emails"]), ("phone", v["phones"]), ("tg", v["telegram"])):
            for x in vals:
                pid = self.reg.by_identifier(kind, x)
                if pid:
                    hits.add(pid)
        if hits:
            return sorted(hits)
        names = [n.stem, str(fm_get(n.entries, "name") or "")] + v["aliases"]
        for name in names:
            if len(N.tokens(name)) < 2:
                continue                              # a first name alone never identifies anyone
            for r in self.reg.db.execute("SELECT DISTINCT p.id FROM alias a JOIN person p ON p.id=a.person_id "
                                         "WHERE p.status='active' AND a.norm=?", (N.key(name),)):
                hits.add(r[0])
        return sorted(hits)

    # ------------------------------------------------------------- 2. Obsidian -> registry
    def read_back(self, managed: dict, base: dict) -> None:
        reg = self.reg
        for rel in list(managed):
            n, b = self.notes[rel], base[rel]
            pid = self.r(managed[rel])
            if not self.active(pid):
                continue
            cur = n.values()
            first = b is None
            if first:
                b = self.registry_values(pid)
            w = self.warn[rel]
            extras = list(b.get("extra_aliases", []))
            applied = 0
            present = cur["present"]
            if first and N.tokens(base_stem(n.stem)) and base_stem(n.stem) not in b["aliases"] \
                    and base_stem(n.stem) != reg.person(pid)["display_name"]:
                reg.add_alias(pid, base_stem(n.stem), "user")   # adopted under its own file name: a name for them
                applied += 1
            # file renamed by the user -> rename the person
            if not first and self.state.get(managed[rel], {}).get("path") not in (None, rel):
                old = Path(self.state[managed[rel]]["path"]).stem
                new = base_stem(n.stem)
                if fold_path(base_stem(old)) != fold_path(new) and N.tokens(new):
                    reg.rename(pid, new)
                    self.s["renamed_people"] += 1
                    applied += 1
            # aliases
            for a in [a for a in cur["aliases"] if a not in b["aliases"] and a not in extras]:
                if a.strip() == reg.person(pid)["display_name"]:
                    continue
                reg.add_alias(pid, a, "user")
                if reg.db.execute("SELECT 1 FROM alias WHERE person_id=? AND text=?", (pid, a.strip())).fetchone():
                    applied += 1
                else:
                    extras.append(a)                 # not a name the registry keeps (e.g. "@nick"): Obsidian-only
            if not first and "aliases" in present:      # a missing key (a rewrite dropped it) removes nothing
                for a in [a for a in b["aliases"] + extras if a not in cur["aliases"]]:
                    if a in extras:
                        extras.remove(a)
                    else:
                        reg.remove_alias(pid, a)
                        applied += 1
            # emails / phones: additions are applied (shared ones merge), removals only logged
            for kind, key in (("email", "emails"), ("phone", "phones")):
                had = {norm_identifier(kind, x) for x in b[key]}
                for x in cur[key]:
                    v = norm_identifier(kind, x)
                    if v in had:
                        continue
                    if (kind == "email" and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", v)) or (kind == "phone" and len(v) < 7):
                        w.append(f"«{x}» doesn't look like {'an email' if kind == 'email' else 'a phone number'}; not saved.")
                        continue
                    owner = reg.by_identifier(kind, v)
                    if owner and owner != pid and reg.is_not_same(owner, pid):
                        w.append(f"{x} belongs to {reg.person(owner)['display_name']}, whom you marked as a different person; not added.")
                        continue
                    pid = reg.add_identifier(pid, kind, v, "user", verified=True)
                    applied += 1
                if not first and key in present:
                    gone = had - {norm_identifier(kind, x) for x in cur[key]}
                    for v in sorted(gone):
                        reg._log("note_identifier_removed", person=pid, kind=kind, value=v, note=rel)
                        w.append(f"Removing {phone_view(v) if kind == 'phone' else v} here doesn't detach it. "
                                 f"If it isn't theirs, tell the bot: «{kind} {v} isn't {reg.person(pid)['display_name']}'s».")
            if not first:
                if "telegram" in present and sorted(cur["telegram"]) != sorted(b.get("telegram", [])):
                    w.append("`telegram` is filled from Telegram; edits to it are ignored.")
                if "last_contact" in present and (cur["last_contact"] or None) != (b.get("last_contact") or None):
                    w.append("`last_contact` is computed; edits to it are ignored.")
            # same_as / not_same
            for verdict, key in (("same", "same_as"), ("different", "not_same")):
                for ref in cur[key]:
                    other = self.note_for_ref(ref, managed)
                    if not other:
                        w.append(f"{key}: couldn't tell who «{ref}» is (no such note, or several people with that name).")
                        continue
                    if self.r(other) == self.r(pid):
                        if verdict == "different":
                            w.append(f"not_same: «{ref}» is this same person; nothing done.")
                        continue
                    M.answer_members(reg, [pid, other], verdict, reason="obsidian " + key)
                    applied += 1
            pid = self.r(pid)
            managed[rel] = pid
            self.extras[rel] = extras
            if applied:
                reg._log("note_edits", person=pid, note=rel, applied=applied)
            self.s["applied_edits"] += applied

    # ------------------------------------------------------------- 3. registry -> Obsidian
    def fold_merged(self, managed: dict) -> dict:
        """Several notes now belong to one person: keep one, append the others' own content to it."""
        by_person = defaultdict(list)
        for rel, pid in managed.items():
            by_person[self.r(pid)].append(rel)
        out = {}
        for pid, rels in by_person.items():
            def rank(rel):
                st = self.state.get(pid)
                return (not (st and st["path"] == rel), self.notes[rel].pid != pid, rel)
            rels.sort(key=rank)
            keep = rels[0]
            out[keep] = pid
            note = self.notes[keep]
            for rel in rels[1:]:
                gone = self.notes[rel]
                content = user_content(gone.body)
                body = note.body
                if content:
                    if not body.endswith("\n"):
                        body += "\n"
                    body += "\n## Merged from " + gone.stem + "\n\n" + content + "\n"
                have = {k for k, _ in note.entries}
                entries = note.entries + [e for e in gone.entries if e[0] not in have and e[0] not in MANAGED and e[0]]
                tags = note.values()["tags"] + [t for t in gone.values()["tags"] if t not in note.values()["tags"]]
                text = build_fm(entries, {"tags": tags}) + body
                merged = Note(self.vault, keep, text)
                merged.text = note.text            # still the on-disk content: the change is written below
                self.notes[keep] = note = merged
                self.extras[keep] = self.extras.get(keep, []) + [a for a in self.extras.get(rel, []) if a not in self.extras.get(keep, [])]
                self.warn[keep] = self.warn.get(keep, []) + self.warn.get(rel, [])
                self.s["merged_notes"] += 1
                self.doomed.add(rel)                  # deleted once the survivor's note is written
                self.notes.pop(rel)
        return out

    def project(self, managed: dict) -> None:
        reg = self.reg
        targets = eligible(reg, self.world)
        self.s["eligible"] = len(targets)
        have = {pid: rel for rel, pid in managed.items()}
        for pid, st in self.state.items():          # deleted by the user: back only after new user input
            rp = self.r(pid)
            if st["deleted_at"] and rp not in have:
                if user_sig(reg, rp) == st["user_sig"]:
                    if rp in targets:
                        self.s["skipped_deleted"] += 1
                    targets.discard(rp)
                elif not self.dry:
                    reg.db.execute("UPDATE note_state SET deleted_at=NULL WHERE person_id=?", (pid,))
        targets -= self.reserved - set(have)
        targets |= set(have)
        targets = [p for p in targets if self.active(p)]
        self.s["notes"] = len(targets)
        taken = {fold_path(rel) for rel in list(self.notes) + list(self.doomed)}
        unique_keys = {r[0] for r in reg.db.execute(
            "SELECT a.norm FROM alias a JOIN person p ON p.id=a.person_id WHERE p.status='active' "
            "GROUP BY a.norm HAVING COUNT(DISTINCT a.person_id)=1")}
        order = sorted(targets, key=lambda p: (reg.person(p)["created_at"] or 0, p))
        for pid in order:
            info = Info(reg, pid, self.world, unique_keys)
            rel = have.get(pid)
            new_warns, extras = self.warn.get(rel, []), self.extras.get(rel, [])
            st = self.state.get(pid) or {}
            written = json.loads(st["written"]) if st.get("written") else {}
            if rel and written.get("name") and written["name"] != info.name and \
                    fold_path(base_stem(Path(rel).stem)) == fold_path(safe_stem(written["name"], pid)):
                new = self.free_path(info.name, pid, taken - {fold_path(rel)}, Path(rel).parent.as_posix())
                if new != rel:                         # renamed in the registry (bot, merge): follow it
                    if not self.dry:
                        (self.vault / new).parent.mkdir(parents=True, exist_ok=True)
                        os.rename(self.vault / rel, self.vault / new)
                    taken.discard(fold_path(rel))
                    taken.add(fold_path(new))
                    n = self.notes.pop(rel)
                    n.rel = new
                    self.notes[new] = n
                    rel = new
                    self.s["moved_files"] += 1
            if not rel:
                rel = self.free_path(info.name, pid, taken, FOLDER)
                taken.add(fold_path(rel))
            note = self.notes.get(rel)
            entries, body, old = (note.entries, note.body, note.text) if note else ([], "", None)
            tags = note.values()["tags"] if note else []
            vals = info.managed(tags, extras)
            warns = [w for t, w in json.loads(st.get("warnings") or "[]") if self.now - t < WARN_DAYS * 86400]
            fresh = [w for w in new_warns if w not in warns]
            warns += fresh
            self.s["warnings"] += len(fresh)
            text = build_fm(entries, vals) + put_block(body, info.block(warns))
            if text != old:
                self.s["created" if old is None else "updated"] += 1
                if self.dry:
                    self.rendered[rel] = text
                else:
                    p = self.vault / rel
                    p.parent.mkdir(parents=True, exist_ok=True)
                    with open(p, "w", encoding="utf-8", newline="") as f:
                        f.write(text)
            else:
                self.s["unchanged"] += 1
            new_written = {k: vals[k] for k in ("aliases", "telegram", "emails", "phones", "last_contact")}
            new_written.update(name=info.name, extra_aliases=extras)
            stored_warns = [[t, w] for t, w in json.loads(st.get("warnings") or "[]") if self.now - t < WARN_DAYS * 86400]
            stored_warns += [[self.now, w] for w in fresh]
            if not self.dry and (st.get("path") != rel or written != new_written or st.get("deleted_at")
                                 or json.loads(st.get("warnings") or "[]") != stored_warns):
                reg.db.execute("INSERT OR REPLACE INTO note_state(person_id, path, written, written_at, deleted_at, user_sig, warnings) "
                               "VALUES (?,?,?,?,NULL,NULL,?)", (pid, rel, json.dumps(new_written, ensure_ascii=False), self.now,
                                                                json.dumps(stored_warns, ensure_ascii=False)))
        if not self.dry:                              # state rows of people merged away
            for rel in self.doomed:
                (self.vault / rel).unlink(missing_ok=True)
            for pid in list(self.state):
                if self.r(pid) != pid:
                    reg.db.execute("DELETE FROM note_state WHERE person_id=?", (pid,))

    def free_path(self, name: str, pid: str, taken: set, folder: str) -> str:
        stem = safe_stem(name, pid)
        for i in range(1, 1000):
            cand = f"{folder}/{stem if i == 1 else stem + ' (' + str(i) + ')'}.md"
            if fold_path(cand) not in taken:
                return cand
        return f"{folder}/{pid}.md"

    def run(self) -> dict:
        managed, base = self.claim()
        self.read_back(managed, base)
        managed = self.fold_merged(managed)
        self.project(managed)
        if self.world.missing:
            self.s["missing_sources"] = self.world.missing
        return self.s


def sync(reg: Registry, vault: Path, world: World | None = None, dry: bool = False, now: float | None = None) -> Sync:
    s = Sync(reg, vault, world or World(vault), dry=dry, now=now)
    s.run()
    return s


def main(argv: list | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--dry-run", action="store_true", help="change nothing: work on a copy of the registry, write no files")
    ap.add_argument("--vault", type=Path, default=None)
    args = ap.parse_args(argv)
    vault = args.vault or default_vault()
    if not vault.is_dir():
        print(json.dumps({"error": f"no vault at {vault}"}))
        return 1
    reg = Registry()
    tmp = None
    if args.dry_run:                                  # read-back edits the registry: do it on a throwaway copy
        tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        tmp.close()
        dst = sqlite3.connect(tmp.name)
        reg.db.backup(dst)
        dst.close()
        reg = Registry(tmp.name)
    try:
        s = sync(reg, vault, dry=args.dry_run)
        print(json.dumps({"dry_run": args.dry_run, **s.s}, ensure_ascii=False))
    finally:
        if tmp:
            for suffix in ("", "-wal", "-shm"):
                try:
                    os.unlink(tmp.name + suffix)
                except OSError:
                    pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
