# SPDX-License-Identifier: AGPL-3.0-only
"""The raw-text index: every note of the vault (chats by conversation-day, email threads, the diary and notes,
meetings, the calendar) in one SQLite FTS5 table, searched with BM25. `ask` reads its passages first.

Why: the owner's imports are the ground truth. Measured on a private 550-question eval of his own data (2026-12-05),
graph facts alone held the answer for 49% of questions and Graphiti's search returned it for 28%. BM25 over the raw
text, queried in the owner's languages, returned it for 57% with passages alone. Most of that gain comes from
searching in several languages at once: the caller (the bot) passes the same queries in each language of the records.

    index = RawIndex(vault_dir, db_path, skip_dirs)
    index.update()                     # incremental: only files whose size or mtime changed; removed files leave
    index.search(["new flat", "new apartment"], years={2021}, limit=10)
    index.languages()                  # the languages the records are written in, each as its most frequent words

Units. A chat or mail log (a note with `**YYYY-MM-DD ...**` message headers) is cut into one unit per day, and a long
day on message boundaries. Any other note is one unit, cut on paragraph boundaries. Each unit's text starts with a
header line (folder, note title, day), so names and dates in the header are searchable too.

Words. FTS5's unicode61 tokenizer folds case and diacritics, and a query word is cut into tokens by that same
tokenizer, so both sides always agree. Inflecting languages change a word's ending, so a query word is cut to the part
its siblings in the index share (`stem_in`, from the index's own vocabulary) and matched as a prefix: a city's name in
one grammatical case finds it in the others. Scripts written without spaces between words have no word boundaries for
the tokenizer to find, so every wide letter (East Asian width W or F, from Unicode data) is indexed as a token of its
own and a query word written in them is matched as a phrase: a word anywhere inside a run of text. No word lists
(docs/NO_VOCABULARIES.md).

Languages. Which languages the records are in is read from the records, never configured: `language_groups` finds
the words that fill a large share of units and groups those that occur in the same units. A language's function words
occur together and seldom with another language's, so each group is one language, shown by its most frequent words.
The bot, which reads any language, recognises them and writes its queries in each (ask.py puts them in every pack).
No language list, no detector, no word list.

Withheld units. On the experimental instance's read-only copy (GRAPH_READ_ONLY_COPY) the units of the owner's
locked-away contours are sealed (contour_seal.py) and must never be served. `Withheld` names them by the hash of their
text: a unit with a sealed text is withheld wherever that text is now, under any number and in any note (the note grew,
was renamed, moved or copied), and while a sealed text of a note is in none of its units (it was changed, or is cut
otherwise) the whole note is, until contour-seal has judged the note as it is now. The index stores no withheld unit,
only a row in `held`; re-cuts the notes whose withheld units changed before any other; and `search` returns nothing
when the withheld set cannot be read, or, in the same read transaction as the query, any stored unit is withheld.
`note_units`, `lines_of` and `read_note` give vault_search.View the same units, so a reader of the vault that does not
use the index blanks the same text. What a log says before its first message (its frontmatter and title) is a unit of
its own (number TOP) for that, and is not indexed, so every word of a note can be locked.

The index is private data: a second copy of the vault's text. It lives in graph-tools' own state directory (never in
the vault, so the vault's snapshots do not take it), its file is created 0600, and nothing here logs any text.
One writer (the updater thread); readers open their own read-only connections. Standard library only.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import random
import re
import sqlite3
import threading
import time
import unicodedata
from bisect import bisect_left
from dataclasses import asdict, dataclass
from functools import cached_property
from pathlib import Path

# A message of a log: its dated line, and before it the subject of the mail conversation it opens (gmail_backup.py's
# "## subject" and "_date · n msgs_" lines), so that a subject is in its own conversation's unit, not the one before.
MESSAGE = re.compile(r"^(?:## [^\n]*\n_\d{4}-\d{2}-\d{2} · \d+ msgs_\n(?:[ \t]*\n)*)?\*\*(\d{4}-\d{2}-\d{2})", re.M)
DATE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
WORD = re.compile(r"[^\W_]+(?:['’-][^\W_]+)*")
UNIT_MAX = 3000          # chars: a longer day or note is cut on a message or paragraph boundary
ALWAYS_SKIP = (".obsidian", ".smart-env", ".trash", "_trash")
TOP = -1                 # the unit of what a log says before its first message: labelled and sealed, never indexed
COUNT = re.compile(r"^(>[^\n]* · )\d+(?= [^\W\d_]+(?: ·|$))", re.M)     # "> Telegram · private · 3 messages": the 3
SCHEMA_VERSION = "3"     # 2: wide letters indexed one by one (`keys`); 3: each unit's number and the hash of its text
TOKENIZE = "unicode61 remove_diacritics 2"
FRONTMATTER = re.compile(r"\A---\n.*?\n---\n", re.S)
MESSAGE_HEADER = re.compile(r"^\*\*\d{4}-\d{2}-\d{2}[^\n]*$", re.M)
SAMPLE_UNITS = 3000      # units read to find the languages: a language in 1% of the records still has 30 of them
LANGUAGE_WORDS = 8       # words shown for each language
LANGUAGES_EVERY_S = 6 * 3600


def _wide_letters() -> re.Pattern:
    """One character class of every letter of East Asian width W or F (Unicode data): the scripts written without
    spaces between words (Han, kana, and the like)."""
    runs, start = [], None
    for cp in range(0x40000):
        ch = chr(cp)
        if ch.isalpha() and unicodedata.east_asian_width(ch) in ("W", "F"):
            if start is None:
                start = cp
        elif start is not None:
            runs.append((start, cp - 1))
            start = None
    return re.compile("[" + "".join(re.escape(chr(a)) + ("-" + re.escape(chr(b)) if b > a else "")
                                    for a, b in runs) + "]")


WIDE = _wide_letters()


def spaced(text: str) -> str:
    """`text` with every wide letter a word of its own, as the index stores it."""
    return WIDE.sub(r" \g<0> ", text)



def fold(word: str) -> str:
    """A word as the index's tokenizer stores it: case folded, diacritics removed (Unicode data, no table)."""
    return "".join(c for c in unicodedata.normalize("NFKD", word.casefold()) if not unicodedata.combining(c))


def stem_in(vocab: list[str], word: str, low: str | None = None) -> str:
    """The part of `word` its inflected siblings in the index share (the index's own vocabulary, as
    lexicon.CorpusStats.stem does with the vault's words; no ending tables, docs/NO_VOCABULARIES.md): siblings
    differ from it only in their last two letters and are at most two letters longer. A capitalised word (a
    name) keeps at least five letters; a short word, or one with no sibling, stays whole. `low` is the word as the
    index stores it, when the caller has it from the tokenizer."""
    low = low or fold(word)
    if len(low) < 5:
        return low
    lo = max(5 if word[:1].isupper() else 4, len(low) - 2)
    if lo >= len(low):
        return low
    best = len(low)
    for s in vocab:
        if s != low and s.startswith(low[:lo]) and len(s) <= len(low) + 2:
            best = min(best, len(os.path.commonprefix([s, low])))
    return low[:best]


def tokenizer():
    """word -> the tokens the index's own tokenizer makes of it, in order (an in-memory FTS5 table)."""
    mem = sqlite3.connect(":memory:")
    mem.execute(f"CREATE VIRTUAL TABLE t USING fts5(b, tokenize='{TOKENIZE}')")
    mem.execute("CREATE VIRTUAL TABLE ti USING fts5vocab(t, 'instance')")

    def tokens(word: str) -> list[str]:
        mem.execute("DELETE FROM t")
        mem.execute("INSERT INTO t(rowid, b) VALUES (1, ?)", (spaced(word),))
        return [t for (t,) in mem.execute("SELECT term FROM ti ORDER BY offset")]
    return tokens


def _match_token(word: str, vocab_of, tokens_of) -> str | None:
    """One query word as an FTS5 term: quoted (no operators can be injected); a prefix when its stem is shorter; a
    phrase when the tokenizer makes several tokens of it (wide letters, or marks it splits on)."""
    toks = [t.replace('"', "") for t in tokens_of(word)]
    toks = [t for t in toks if t]
    if not toks:
        return None
    if len(toks) > 1:
        return '"' + " ".join(toks) + '"'
    low = toks[0]
    s = stem_in(vocab_of(low), word, low).replace('"', "")
    return f'"{s}"*' if s != low else f'"{s}"'


def query_words(text: str) -> list[str]:
    return [w for w in WORD.findall(text or "") if len(w) >= 2 or WIDE.search(w)]


def unit_words(body: str) -> set[str]:
    """The words a unit is written in, for telling its language: no header line (folder and note), frontmatter or
    message headers (dates and senders), no words with digits; wide letters one by one."""
    _, _, rest = body.partition("\n")
    rest = MESSAGE_HEADER.sub("", FRONTMATTER.sub("", rest))
    return {w.casefold() for w in WORD.findall(spaced(rest)) if not any(c.isdigit() for c in w)}


def language_groups(bodies: list[str], words: int = LANGUAGE_WORDS, max_groups: int = 8) -> list[dict]:
    """The languages `bodies` are written in, each as its most frequent words and its share of the units:
    [{"share": 0.7, "words": [...]}], largest first.

    How, with no language list: take the words found in many units, most frequent first. A word joins the group whose
    core words share most of its units (half or more); a word whose units are mostly outside every group's starts a
    new group. Function words of one language fill the same units, so a group is a language."""
    n = len(bodies)
    if not n:
        return []
    docs: dict[str, set[int]] = {}
    for i, b in enumerate(bodies):
        for w in unit_words(b):
            docs.setdefault(w, set()).add(i)
    least = max(2, n // 100)
    top = sorted((w for w, d in docs.items() if len(d) >= least), key=lambda w: (-len(docs[w]), w))[:300]
    core = 5                                     # a group's first words define the units it covers
    groups: list[dict] = []
    for w in top:
        d = docs[w]
        best, share = None, 0.0
        for g in groups:
            o = len(d & g["units"]) / len(d)
            if o > share:
                best, share = g, o
        if best is not None and share >= 0.5:
            if len(best["words"]) < words:
                best["words"].append(w)
                if len(best["words"]) <= core:
                    best["units"] |= d
            continue
        covered = set().union(*(g["units"] for g in groups))
        if len(groups) < max_groups and len(d - covered) * 2 >= len(d):
            groups.append({"words": [w], "units": set(d)})
    groups.sort(key=lambda g: -len(g["units"]))
    return [{"share": round(len(g["units"]) / n, 2), "words": g["words"]} for g in groups]


def written_in(body: str, group: dict) -> bool:
    """Whether a unit is written in a language of `language_groups` (two of its words, or its one word)."""
    ws = set(group.get("words") or [])
    return len(ws & unit_words(body)) >= min(2, len(ws))


def _stripped(text: str, a: int, b: int) -> tuple[int, int]:
    """text[a:b] without the whitespace at either end (as str.strip), as a span of `text`."""
    while a < b and text[a].isspace():
        a += 1
    while b > a and text[b - 1].isspace():
        b -= 1
    return a, b


def spans(text: str, limit: int = UNIT_MAX, boundary: re.Pattern | None = None) -> list[tuple[int, int]]:
    """Where `cut` cuts `text`: each piece as a (start, end) span of it."""
    s, e = _stripped(text, 0, len(text))
    out = []
    while e - s > limit:
        window = text[s:s + limit]
        cuts = [m.start() for m in (boundary or re.compile(r"\n\s*\n")).finditer(window) if m.start() > limit // 3]
        at = cuts[-1] if cuts else (window.rfind("\n") if window.rfind("\n") > limit // 3 else limit)
        out.append(_stripped(text, s, s + at))
        s, e = _stripped(text, s + at, e)
    if e > s:
        out.append((s, e))
    return out


def cut(text: str, limit: int = UNIT_MAX, boundary: re.Pattern | None = None) -> list[str]:
    """`text` in pieces of at most `limit` chars, cut before a boundary line when there is one."""
    return [text[a:b] for a, b in spans(text, limit, boundary)]


@dataclass(frozen=True)
class Unit:
    """One unit of a note: its number in the note (the `#unit` of its label key, docs/CIRCLES.md §5.2), its day, its
    header line (folder, title, day), its text, and where the text is in the note: spans of the note's text (a day's
    messages need not be next to each other)."""
    n: int
    day: str
    head: str
    text: str
    at: tuple

    @property
    def body(self) -> str:
        """The unit as the index stores it and the labeller reads it: its header line, then its text."""
        return f"{self.head}\n{self.text}"


def note_units(rel: str, text: str) -> list[Unit]:
    """Every unit of one note: one per conversation-day for a log (a long day in pieces, cut on message
    boundaries) and last what it says before its first message (TOP), else the note in pieces cut on paragraph
    boundaries. Every character of a note but white space is in one of them."""
    folder, _, rest = rel.partition("/")
    title = Path(rel).stem
    starts = [(m.start(), m.group(1)) for m in MESSAGE.finditer(text)]
    out: list[tuple[int, str, str, tuple]] = []
    if starts:
        # each message is "**YYYY-MM-DD…" up to the next one; a day is its messages, joined in their order
        days: dict[str, list[tuple[int, int]]] = {}
        for (a, day), b in zip(starts, [s for s, _ in starts[1:]] + [len(text)]):
            days.setdefault(day, []).append((a, b))
        for day, msgs in days.items():
            joined = "".join(text[a:b] for a, b in msgs)
            where, at = [], 0                           # (start in joined, start in text, length) of each message
            for a, b in msgs:
                where.append((at, a, b - a))
                at += b - a
            for ps, pe in spans(joined, boundary=MESSAGE):
                piece = tuple((t + max(ps, j) - j, t + min(pe, j + n) - j) for j, t, n in where
                              if max(ps, j) < min(pe, j + n))
                out.append((len(out), day, joined[ps:pe], piece))
        a, b = _stripped(text, 0, starts[0][0])
        if b > a:
            # without the log's own count of its messages, which every import changes: it would be new text each time
            out.append((TOP, "", COUNT.sub(r"\1", text[a:b]), ((a, b),)))
    else:
        m = DATE.search(title) or DATE.search(text[:600])
        day = m.group(0) if m else ""
        for a, b in spans(text):
            out.append((len(out), day, text[a:b], ((a, b),) if b > a else ()))
    head = f"{folder} · {title}" if rest else title
    return [Unit(n, day, f"{head} · {day}" if day else head, piece, at) for n, day, piece, at in out]


def units(rel: str, text: str) -> list[tuple[str, str]]:
    """(day, unit text) of one note's units the index stores, in the note's order (note_units)."""
    return [(u.day, u.body) for u in note_units(rel, text) if u.n != TOP]


def text_sha(text: str) -> str:
    """The hash a unit is sealed and withheld by: of its text without its header line, so that the note's name and
    place do not change it."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def decode_note(raw: bytes) -> str:
    """A note's bytes as its text (what Path.read_text makes of them: UTF-8, bad bytes replaced, any line ending
    read as \n)."""
    return io.TextIOWrapper(io.BytesIO(raw), encoding="utf-8", errors="replace").read()


def read_note(path) -> str:
    """A note's text, read the one way the index, contour-label, contour-seal and the copy's vault readers read it."""
    return decode_note(Path(path).read_bytes())


def lines_of(text: str, at) -> set[int]:
    """The numbers (1-based, lines ending in \\n, as grep counts them) of every line any of the spans touches."""
    ends = [m.start() for m in re.finditer("\n", text)]          # found once: a long log has many thousands of spans
    out: set[int] = set()
    for a, b in at:
        if b > a:
            out.update(range(bisect_left(ends, a) + 1, bisect_left(ends, b - 1) + 2))
    return out


def skipped(rel: str, skip=()) -> bool:
    """Whether a vault path is left out of the index: the app's own folders, hidden ones, `_filtered`, `skip`, and a
    name that is not UTF-8 (no store can hold it)."""
    if not rel.isascii():
        try:
            rel.encode("utf-8")
        except UnicodeEncodeError:
            return True
    top = rel.split("/", 1)[0]
    return top in ALWAYS_SKIP or top.startswith(".") or "/_filtered" in rel or \
        any(rel == d or rel.startswith(d + "/") for d in skip)


def readable(rel: str) -> bool:
    """Whether the labeller reads a vault path (vault_files with nothing left out), so that its text can be locked
    away: a read-only copy serves no other."""
    return rel.endswith(".md") and not skipped(rel)


def leads_out(vault, rel: str) -> bool:
    """Whether a vault path is a link to nothing, or to a file outside the vault. contour-seal reads no such note, so
    it is not labelled, and a read-only copy neither indexes nor serves it."""
    full = os.path.join(vault, rel)
    return os.path.islink(full) and (not os.path.exists(full) or os.path.relpath(
        os.path.realpath(full), os.path.realpath(vault)).startswith(".."))


def own_files(vault):
    """The notes contour-label and contour-seal read (relative paths): vault_files, without the links that lead out."""
    return (rel for rel in vault_files(vault) if not leads_out(vault, rel))


def vault_files(vault, skip=()):
    """Every note of the vault the index reads (relative paths), in the order it reads them."""
    vault = Path(vault)
    skip = tuple(d.strip("/") for d in skip if d and d.strip("/"))
    for dirpath, dirnames, files in os.walk(vault):
        reld = os.path.relpath(dirpath, vault)
        reld = "" if reld == "." else reld
        dirnames[:] = [d for d in dirnames if not skipped(f"{reld}/{d}" if reld else d, skip)]
        for fn in files:
            if fn.endswith(".md"):
                rel = f"{reld}/{fn}" if reld else fn
                if not skipped(rel, skip):
                    yield rel


@dataclass
class UpdateStats:
    added: int = 0
    changed: int = 0
    removed: int = 0
    chunks: int = 0
    withheld: int = 0
    done: bool = True


@dataclass(frozen=True)
class Withheld:
    """The units the index must never hold (on a read-only copy, sealed_copy.withheld: the sealed store's units), by
    the hash of their text (text_sha), under the note each was sealed from.

    A unit with a sealed text is withheld in whatever note it is. While a sealed text of a note is in none of its
    units, nobody has judged what it became (a changed day, a piece cut elsewhere): the whole note is withheld, until
    contour-seal has seen every unit of it labelled (contour_seal.py, _release)."""
    notes: dict                      # path -> frozenset of text hashes
    digest: str = ""

    @cached_property
    def texts(self) -> frozenset:
        return frozenset().union(*self.notes.values())

    def whole(self, path: str, shas) -> bool:
        """Whether a note whose units' texts have the hashes `shas` is withheld whole."""
        return not self.notes.get(path, frozenset()) <= set(shas)

    def locked(self, path: str, units) -> set:
        """The numbers of the withheld units of a note whose units are `units`: (number, text hash) of each."""
        units = list(units)
        whole = self.whole(path, (s for _, s in units))
        return {n for n, s in units if whole or s in self.texts}


def _batches(values, n: int = 500):
    values = sorted(values)
    return (values[i:i + n] for i in range(0, len(values), n))


class RawIndex:
    def __init__(self, vault_dir, db_path, skip_dirs=(), withheld=None):
        self.vault = Path(vault_dir)
        self.db = Path(db_path)
        self.skip = tuple(d.strip("/") for d in skip_dirs if d and d.strip("/"))
        # None: every unit is indexed and served. Else a callable returning the Withheld set now (raising when it
        # cannot tell): no such unit is stored, and nothing is served while one is there (search).
        self.withheld = withheld
        self._lock = threading.Lock()
        self.last_update = 0.0
        self.last_error = ""

    # ── writing (one writer) ─────────────────────────────────────────────────────────────────────
    def _connect_rw(self) -> sqlite3.Connection:
        self.db.parent.mkdir(parents=True, exist_ok=True)
        new = not self.db.exists()
        if new:
            fd = os.open(self.db, os.O_CREAT | os.O_WRONLY, 0o600)
            os.close(fd)
        con = sqlite3.connect(self.db, timeout=30)
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")
        if con.execute("SELECT 1 FROM sqlite_master WHERE name='meta'").fetchone():
            row = con.execute("SELECT v FROM meta WHERE k='schema'").fetchone()
            if row is None or row[0] != SCHEMA_VERSION:   # another layout: rebuilt from the vault
                con.executescript("""
                    DROP TRIGGER IF EXISTS chunks_ai; DROP TRIGGER IF EXISTS chunks_ad;
                    DROP TABLE IF EXISTS vocab; DROP TABLE IF EXISTS docs; DROP TABLE IF EXISTS chunks;
                    DROP TABLE IF EXISTS files; DROP TABLE IF EXISTS meta; DROP TABLE IF EXISTS held;
                """)
        con.executescript("""
            CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
            CREATE TABLE IF NOT EXISTS files(path TEXT PRIMARY KEY, mtime INTEGER, size INTEGER);
            CREATE TABLE IF NOT EXISTS chunks(id INTEGER PRIMARY KEY, path TEXT, day TEXT, body TEXT, keys TEXT,
                unit INTEGER, sha TEXT);
            CREATE TABLE IF NOT EXISTS held(path TEXT, unit INTEGER, sha TEXT);
            CREATE INDEX IF NOT EXISTS held_path ON held(path);
            CREATE INDEX IF NOT EXISTS chunks_path ON chunks(path, unit);
            CREATE INDEX IF NOT EXISTS chunks_sha ON chunks(sha);
            CREATE VIRTUAL TABLE IF NOT EXISTS docs USING fts5(body, content='chunks', content_rowid='id',
                tokenize='{TOKENIZE}', prefix='3 4 5');
            CREATE VIRTUAL TABLE IF NOT EXISTS vocab USING fts5vocab(docs, 'row');
            CREATE TRIGGER IF NOT EXISTS chunks_ai AFTER INSERT ON chunks BEGIN
                INSERT INTO docs(rowid, body) VALUES (new.id, coalesce(new.keys, new.body)); END;
            CREATE TRIGGER IF NOT EXISTS chunks_ad AFTER DELETE ON chunks BEGIN
                INSERT INTO docs(docs, rowid, body) VALUES ('delete', old.id, coalesce(old.keys, old.body)); END;
        """.replace("{TOKENIZE}", TOKENIZE))
        row = con.execute("SELECT v FROM meta WHERE k='schema'").fetchone()
        if row is None:
            con.execute("INSERT INTO meta VALUES ('schema', ?)", (SCHEMA_VERSION,))
            con.commit()
        return con

    def _walk(self):
        files = vault_files(self.vault, self.skip)
        return files if self.withheld is None else (rel for rel in files if not leads_out(self.vault, rel))

    @staticmethod
    def _holding(con: sqlite3.Connection, w: Withheld) -> dict:
        """{path: how many} of the stored units `w` withholds, each note as the index cut it (its stored units and the
        ones it left out, `held`)."""
        out: dict = {}
        for part in _batches(w.texts):
            for path, n in con.execute(f"SELECT path, count(*) FROM chunks WHERE sha IN ({','.join('?' * len(part))}) "
                                       "GROUP BY path", part):
                out[path] = out.get(path, 0) + n
        for path in w.notes:
            stored = [s for (s,) in con.execute("SELECT sha FROM chunks WHERE path = ?", (path,))]
            if stored and w.whole(path, stored + [s for (s,) in con.execute("SELECT sha FROM held WHERE path = ?", (path,))]):
                out[path] = len(stored)
        return out

    def _cut(self, con: sqlite3.Connection, rel: str, w: Withheld | None) -> tuple | None:
        """(units stored, units withheld) after one note is cut again; None when it cannot be read."""
        try:
            st = os.stat(self.vault / rel)
            text = read_note(self.vault / rel)
        except OSError:
            return None
        us = [(u, text_sha(u.text)) for u in note_units(rel, text)]
        locked = w.locked(rel, [(u.n, sha) for u, sha in us]) if w is not None else set()
        stored = [(u, sha) for u, sha in us if u.n != TOP and u.n not in locked]
        con.execute("DELETE FROM chunks WHERE path=?", (rel,))
        con.execute("DELETE FROM held WHERE path=?", (rel,))
        # `keys` is what the full-text index reads when it differs from the text: wide letters spaced
        con.executemany("INSERT INTO chunks(path, day, body, keys, unit, sha) VALUES (?,?,?,?,?,?)",
                        [(rel, u.day, u.body, spaced(u.body) if WIDE.search(u.body) else None, u.n, sha)
                         for u, sha in stored])
        con.executemany("INSERT INTO held(path, unit, sha) VALUES (?,?,?)",
                        [(rel, u.n, sha) for u, sha in us if u.n == TOP or u.n in locked])
        con.execute("INSERT OR REPLACE INTO files VALUES (?,?,?)", (rel, int(st.st_mtime), st.st_size))
        return len(stored), len(locked)

    def update(self, max_seconds: float | None = None) -> dict:
        """Bring the index up to date with the vault. Returns counts; stops early after max_seconds (resumes next
        call: files not yet seen keep their old rows)."""
        if not self._lock.acquire(blocking=False):
            return {"busy": True}
        t0 = time.monotonic()
        res = UpdateStats()
        try:
            w = self.withheld() if self.withheld is not None else None
        except Exception as e:  # noqa: BLE001 - what is withheld cannot be told: nothing is written (search refuses)
            self._lock.release()
            self.last_error = f"withheld: {type(e).__name__}"
            return {**asdict(UpdateStats(done=False)), "error": self.last_error}
        try:
            con = self._connect_rw()
            known = {p: (m, s) for p, m, s in con.execute("SELECT path, mtime, size FROM files")}
            done: set = set()
            if w is not None:
                row = con.execute("SELECT v FROM meta WHERE k='withheld'").fetchone()
                if row is None or row[0] != w.digest:
                    # what is withheld changed: every note that has or had a withheld unit is cut again, first
                    con.execute("DELETE FROM meta WHERE k IN ('withheld', 'languages_at')")
                    had = {p for (p,) in con.execute("SELECT DISTINCT path FROM held WHERE unit != ?", (TOP,))}
                    for rel in sorted(set(w.notes) | had | set(self._holding(con, w))):
                        if not skipped(rel, self.skip) and not leads_out(self.vault, rel) and (got := self._cut(con, rel, w)) is not None:
                            done.add(rel)
                            res.changed += rel in known
                            res.added += rel not in known
                            res.chunks += got[0]
                            res.withheld += got[1]
                    con.commit()
            seen = set()
            pending = 0
            for rel in self._walk():
                seen.add(rel)
                if rel in done:
                    continue
                try:
                    st = os.stat(self.vault / rel)
                except OSError:
                    continue
                sig = (int(st.st_mtime), st.st_size)
                if known.get(rel) == sig:
                    continue
                got = self._cut(con, rel, w)
                if got is None:
                    continue
                if rel in known:
                    res.changed += 1
                else:
                    res.added += 1
                res.chunks += got[0]
                res.withheld += got[1]
                pending += 1
                if pending >= 200:
                    con.commit(); pending = 0
                if max_seconds is not None and time.monotonic() - t0 > max_seconds:
                    res.done = False
                    break
            if res.done:
                for rel in set(known) - seen:
                    con.execute("DELETE FROM chunks WHERE path=?", (rel,))
                    con.execute("DELETE FROM held WHERE path=?", (rel,))
                    con.execute("DELETE FROM files WHERE path=?", (rel,))
                    res.removed += 1
                con.execute("INSERT OR REPLACE INTO meta VALUES ('updated', ?)", (str(int(time.time())),))
                if w is not None:
                    con.execute("INSERT OR REPLACE INTO meta VALUES ('withheld', ?)", (w.digest,))
                con.commit()
                self._profile_languages(con, res.added + res.changed + res.removed > 0)
            con.commit()
            con.close()
            self.last_update = time.time()
            self.last_error = ""
        except sqlite3.Error as e:
            self.last_error = f"{type(e).__name__}: {e}"
        finally:
            self._lock.release()
        out = asdict(res)
        if self.last_error:
            out["error"] = self.last_error
        return out

    def _profile_languages(self, con: sqlite3.Connection, changed: bool) -> None:
        """Find the records' languages again (`language_groups` over a sample of units) when there is no profile
        yet, or the records changed and either the profile is LANGUAGES_EVERY_S old or the number of units moved by
        a tenth since (a first import into an empty vault)."""
        at = con.execute("SELECT v FROM meta WHERE k='languages_at'").fetchone()
        was = con.execute("SELECT v FROM meta WHERE k='languages_units'").fetchone()
        ids = [i for (i,) in con.execute("SELECT id FROM chunks")]
        if at is not None and was is not None and not (changed and (
                time.time() - float(at[0]) >= LANGUAGES_EVERY_S or abs(len(ids) - int(was[0])) * 10 > int(was[0]))):
            return
        pick = random.sample(ids, SAMPLE_UNITS) if len(ids) > SAMPLE_UNITS else ids
        bodies = []
        for i in range(0, len(pick), 500):
            part = pick[i:i + 500]
            bodies += [b for (b,) in con.execute(
                f"SELECT body FROM chunks WHERE id IN ({','.join('?' * len(part))})", part)]
        con.execute("INSERT OR REPLACE INTO meta VALUES ('languages', ?)", (json.dumps(language_groups(bodies)),))
        con.execute("INSERT OR REPLACE INTO meta VALUES ('languages_at', ?)", (str(time.time()),))
        con.execute("INSERT OR REPLACE INTO meta VALUES ('languages_units', ?)", (str(len(ids)),))

    # ── reading ───────────────────────────────────────────────────────────────────────────────────
    def _connect_ro(self) -> sqlite3.Connection | None:
        if not self.db.exists():
            return None
        try:
            return sqlite3.connect(f"file:{self.db}?mode=ro", uri=True, timeout=5)
        except sqlite3.Error:
            return None

    def status(self) -> dict:
        con = self._connect_ro()
        if con is None:
            return {"ready": False}
        try:
            files = con.execute("SELECT count(*) FROM files").fetchone()[0]
            chunks = con.execute("SELECT count(*) FROM chunks").fetchone()[0]
            upd = con.execute("SELECT v FROM meta WHERE k='updated'").fetchone()
            return {"ready": upd is not None, "files": files, "chunks": chunks,
                    "updated": int(upd[0]) if upd else None}
        except sqlite3.Error:
            return {"ready": False}
        finally:
            con.close()

    def behind(self) -> bool:
        """Whether the withheld set changed since the last full pass (the updater then runs one at once). True when
        it cannot tell."""
        if self.withheld is None:
            return False
        con = self._connect_ro()
        if con is None:
            return True
        try:
            row = con.execute("SELECT v FROM meta WHERE k='withheld'").fetchone()
            return row is None or row[0] != self.withheld().digest
        except Exception:  # noqa: BLE001
            return True
        finally:
            con.close()

    def held(self) -> int:
        """How many stored units are withheld now (0 without `withheld`). Raises when it cannot tell."""
        if self.withheld is None:
            return 0
        w = self.withheld()
        con = self._connect_ro()
        if con is None:
            return 0
        try:
            return sum(self._holding(con, w).values())
        finally:
            con.close()

    def languages(self) -> list[dict]:
        """The languages the records are written in (`language_groups`, as of the last update): [] before the
        first one."""
        con = self._connect_ro()
        if con is None:
            return []
        try:
            row = con.execute("SELECT v FROM meta WHERE k='languages'").fetchone()
            return json.loads(row[0]) if row else []
        except (sqlite3.Error, ValueError):
            return []
        finally:
            con.close()

    def search(self, queries: list[str], years=(), days=(), limit: int = 10, per_query: int = 30,
               only_years=(), skip_prefixes=()) -> list[dict]:
        """The units that best match any of `queries` (each a few words; all of its words must occur, then any),
        fused by reciprocal rank; units on the asked days or in the asked years rank higher. `only_years` keeps
        units dated in those years alone, and `skip_prefixes` leaves out vault paths that start with one of them
        (both inside the query, so they do not use up `per_query`).
        -> [{"path", "day", "body", "score"}]

        With `withheld` (a read-only copy): nothing, unless what is withheld now can be told and the index holds
        none of it. The check and the search read one snapshot of the index (one read transaction), so what the
        check found absent is absent from what the search returns."""
        w = None
        if self.withheld is not None:
            try:
                w = self.withheld()
            except Exception:  # noqa: BLE001 - cannot tell what is withheld: no passage
                return []
        con = self._connect_ro()
        if con is None:
            return []
        if w is not None:
            try:
                con.execute("BEGIN")
                if self._holding(con, w):
                    con.close()
                    return []
            except sqlite3.Error:
                con.close()
                return []
        years = {str(y) for y in years}
        days = {str(d) for d in days}
        only = sorted({str(y) for y in only_years})
        skips = [str(p) for p in skip_prefixes if str(p)]
        where, extra = "", []
        if only:
            where += f" AND substr(chunks.day, 1, 4) IN ({','.join('?' * len(only))})"
            extra += only
        for p in skips:
            where += " AND substr(chunks.path, 1, ?) != ?"
            extra += [len(p), p]
        sql = (f"SELECT docs.rowid FROM docs JOIN chunks ON chunks.id = docs.rowid WHERE docs MATCH ?{where} "
               "ORDER BY docs.rank LIMIT ?") if where else "SELECT rowid FROM docs WHERE docs MATCH ? ORDER BY rank LIMIT ?"
        fused: dict[int, list] = {}
        try:
            def vocab_of(low):
                lo = low[:4]
                return [t for (t,) in con.execute("SELECT term FROM vocab WHERE term >= ? AND term < ? LIMIT 400",
                                                  (lo, lo + "\U0010ffff"))]
            tokens_of = tokenizer()
            groups = []
            for q in queries:
                toks = [t for t in (_match_token(w, vocab_of, tokens_of) for w in query_words(q)) if t]
                if toks:
                    groups.append(list(dict.fromkeys(toks))[:6])
            for toks in groups:
                exprs = [(" AND ".join(toks), 1.0)]
                if len(toks) > 1:
                    exprs.append((" OR ".join(toks), 0.4))
                for expr, weight in exprs:
                    try:
                        rows = con.execute(sql, (expr, *extra, per_query)).fetchall()
                    except sqlite3.Error:
                        continue
                    for rank, (rid,) in enumerate(rows):
                        fused.setdefault(rid, [0.0])[0] += weight / (60 + rank)
            if not fused:
                return []
            ids = list(fused)
            meta = {}
            for i in range(0, len(ids), 500):
                part = ids[i:i + 500]
                for rid, path, day, body in con.execute(
                        f"SELECT id, path, day, body FROM chunks WHERE id IN ({','.join('?' * len(part))})", part):
                    meta[rid] = (path, day, body)
            out = []
            for rid, (score,) in fused.items():
                if rid not in meta:
                    continue
                path, day, body = meta[rid]
                if day and (day in days):
                    score *= 2.0
                elif day and day[:4] in years:
                    score *= 1.5
                out.append({"path": path, "day": day, "body": body, "score": score})
            out.sort(key=lambda r: -r["score"])
            return out[:limit]
        except sqlite3.Error:
            return []
        finally:
            con.close()


def excerpt(body: str, words: list[str], width: int = 900) -> str:
    """A window of `body` around its first matching word (the unit's header line kept)."""
    head, _, rest = body.partition("\n")
    if len(rest) <= width:
        return body
    low = fold(rest)
    pos = -1
    for w in words:
        s = fold(w) if WIDE.search(w) else fold(w)[:max(3, len(fold(w)) - 2)]
        if len(s) >= 3 or WIDE.search(s):
            p = low.find(s)
            if p >= 0 and (pos < 0 or p < pos):
                pos = p
    start = max(0, pos - width // 3) if pos >= 0 else 0
    start = rest.rfind("\n", 0, start) + 1 if start else 0
    piece = rest[start:start + width]
    return f"{head}\n{'… ' if start else ''}{piece.strip()}{' …' if start + width < len(rest) else ''}"
