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

The index is private data: a second copy of the vault's text. It lives in graph-tools' own state directory (never in
the vault, so the vault's snapshots do not take it), its file is created 0600, and nothing here logs any text.
One writer (the updater thread); readers open their own read-only connections. Standard library only.
"""
from __future__ import annotations

import json
import math
import os
import random
import re
import sqlite3
import threading
import time
import unicodedata
from dataclasses import asdict, dataclass
from pathlib import Path

DAY_HEADER = re.compile(r"^\*\*(\d{4}-\d{2}-\d{2})", re.M)
DATE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
WORD = re.compile(r"[^\W_]+(?:['’-][^\W_]+)*")
UNIT_MAX = 3000          # chars: a longer day or note is cut on a message or paragraph boundary
ALWAYS_SKIP = (".obsidian", ".smart-env", ".trash", "_trash")
SCHEMA_VERSION = "2"     # 2: wide letters indexed one by one (`keys`)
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


def cut(text: str, limit: int = UNIT_MAX, boundary: re.Pattern | None = None) -> list[str]:
    """`text` in pieces of at most `limit` chars, cut before a boundary line when there is one."""
    text = text.strip()
    out = []
    while len(text) > limit:
        window = text[:limit]
        cuts = [m.start() for m in (boundary or re.compile(r"\n\s*\n")).finditer(window) if m.start() > limit // 3]
        at = cuts[-1] if cuts else (window.rfind("\n") if window.rfind("\n") > limit // 3 else limit)
        out.append(text[:at].strip())
        text = text[at:].strip()
    if text:
        out.append(text)
    return out


def units(rel: str, text: str) -> list[tuple[str, str]]:
    """(day, unit text) for one note: one per conversation-day for a log, else the note in pieces."""
    folder, _, rest = rel.partition("/")
    title = Path(rel).stem
    parts = DAY_HEADER.split(text)
    out: list[tuple[str, str]] = []
    if len(parts) > 2:
        days: dict[str, list[str]] = {}
        for i in range(1, len(parts), 2):
            days.setdefault(parts[i], []).append("**" + parts[i] + parts[i + 1])
        for day, msgs in days.items():
            for piece in cut("".join(msgs), boundary=re.compile(r"^\*\*\d{4}-\d{2}-\d{2}", re.M)):
                out.append((day, piece))
    else:
        m = DATE.search(title) or DATE.search(text[:600])
        day = m.group(0) if m else ""
        for piece in cut(text):
            out.append((day, piece))
    head = f"{folder} · {title}" if rest else title
    return [(day, f"{head} · {day}\n{piece}" if day else f"{head}\n{piece}") for day, piece in out]


@dataclass
class UpdateStats:
    added: int = 0
    changed: int = 0
    removed: int = 0
    chunks: int = 0
    done: bool = True


class RawIndex:
    def __init__(self, vault_dir, db_path, skip_dirs=()):
        self.vault = Path(vault_dir)
        self.db = Path(db_path)
        self.skip = tuple(d.strip("/") for d in skip_dirs if d and d.strip("/"))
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
                    DROP TABLE IF EXISTS files; DROP TABLE IF EXISTS meta;
                """)
        con.executescript("""
            CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
            CREATE TABLE IF NOT EXISTS files(path TEXT PRIMARY KEY, mtime INTEGER, size INTEGER);
            CREATE TABLE IF NOT EXISTS chunks(id INTEGER PRIMARY KEY, path TEXT, day TEXT, body TEXT, keys TEXT);
            CREATE INDEX IF NOT EXISTS chunks_path ON chunks(path);
            CREATE INDEX IF NOT EXISTS chunks_day ON chunks(day);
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

    def _skipped(self, rel: str) -> bool:
        top = rel.split("/", 1)[0]
        return top in ALWAYS_SKIP or top.startswith(".") or "/_filtered" in rel or \
            any(rel == d or rel.startswith(d + "/") for d in self.skip)

    def _walk(self):
        for dirpath, dirnames, files in os.walk(self.vault):
            reld = os.path.relpath(dirpath, self.vault)
            reld = "" if reld == "." else reld
            dirnames[:] = [d for d in dirnames if not self._skipped(f"{reld}/{d}" if reld else d)]
            for fn in files:
                if fn.endswith(".md"):
                    rel = f"{reld}/{fn}" if reld else fn
                    if not self._skipped(rel):
                        yield rel

    def update(self, max_seconds: float | None = None) -> dict:
        """Bring the index up to date with the vault. Returns counts; stops early after max_seconds (resumes next
        call: files not yet seen keep their old rows)."""
        if not self._lock.acquire(blocking=False):
            return {"busy": True}
        t0 = time.monotonic()
        res = UpdateStats()
        try:
            con = self._connect_rw()
            known = {p: (m, s) for p, m, s in con.execute("SELECT path, mtime, size FROM files")}
            seen = set()
            pending = 0
            for rel in self._walk():
                seen.add(rel)
                try:
                    st = os.stat(self.vault / rel)
                except OSError:
                    continue
                sig = (int(st.st_mtime), st.st_size)
                if known.get(rel) == sig:
                    continue
                try:
                    text = (self.vault / rel).read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                con.execute("DELETE FROM chunks WHERE path=?", (rel,))
                rows = units(rel, text)
                # `keys` is what the full-text index reads when it differs from the text: wide letters spaced
                con.executemany("INSERT INTO chunks(path, day, body, keys) VALUES (?,?,?,?)",
                                [(rel, day, body, spaced(body) if WIDE.search(body) else None)
                                 for day, body in rows])
                con.execute("INSERT OR REPLACE INTO files VALUES (?,?,?)", (rel, *sig))
                if rel in known:
                    res.changed += 1
                else:
                    res.added += 1
                res.chunks += len(rows)
                pending += 1
                if pending >= 200:
                    con.commit(); pending = 0
                if max_seconds is not None and time.monotonic() - t0 > max_seconds:
                    res.done = False
                    break
            if res.done:
                for rel in set(known) - seen:
                    con.execute("DELETE FROM chunks WHERE path=?", (rel,))
                    con.execute("DELETE FROM files WHERE path=?", (rel,))
                    res.removed += 1
                con.execute("INSERT OR REPLACE INTO meta VALUES ('updated', ?)", (str(int(time.time())),))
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
        -> [{"id", "path", "day", "body", "score"}]"""
        con = self._connect_ro()
        if con is None:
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
                out.append({"id": rid, "path": path, "day": day, "body": body, "score": score})
            out.sort(key=lambda r: -r["score"])
            return out[:limit]
        except sqlite3.Error:
            return []
        finally:
            con.close()

    def holding(self, day: str, lines: list[str], limit: int = 4) -> list[dict]:
        """The units of `day` that hold one of `lines` word for word: where a message known from elsewhere (the graph
        keeps a copy of each it read) stands in the vault. -> [{"id", "path", "day", "body"}]"""
        lines = [ln for ln in lines if ln.strip()]
        con = self._connect_ro() if day and lines else None
        if con is None:
            return []
        try:
            rows = con.execute("SELECT id, path, day, body FROM chunks WHERE day = ? AND ("
                               + " OR ".join(["instr(body, ?) > 0"] * len(lines)) + ") ORDER BY id LIMIT ?",
                               (day, *lines, limit)).fetchall()
            return [{"id": i, "path": path, "day": on, "body": body} for i, path, on, body in rows]
        except sqlite3.Error:
            return []
        finally:
            con.close()


def query_keys(words: list[str]) -> list[str]:
    """What to look for in a folded text for each query word: the word without its last two letters (its ending)."""
    keys = []
    for w in (q for text in words for q in query_words(text)):
        s = fold(w) if WIDE.search(w) else fold(w)[:max(3, len(fold(w)) - 2)]
        if (len(s) >= 3 or WIDE.search(s)) and s not in keys:
            keys.append(s)
    return keys


def word_weights(words: list[str], bodies: list[str]) -> dict[str, float]:
    """How much each query word tells `bodies` apart: a word in most of them says little about which part answers."""
    low = [fold(b) for b in bodies]
    return {k: math.log(1 + len(low) / (1 + sum(k in b for b in low))) for k in query_keys(words)}


def _segments(text: str, longest: int = 300) -> list[tuple[int, int]]:
    """`text` as consecutive spans: its lines, a long one cut at a space."""
    out, at = [], 0
    for line in text.splitlines(keepends=True):
        end = at + len(line)
        while end - at > longest:
            cut_at = text.rfind(" ", at + 1, at + longest) + 1 or at + longest
            out.append((at, cut_at))
            at = cut_at
        out.append((at, end))
        at = end
    return out


def _best_window(text: str, weights: dict[str, float], width: int) -> tuple[float, int, int]:
    """(weight, start, end) of the `width` characters of `text` that hold the most of the weighed words, each counted
    once. A message in it keeps the line that says who wrote it and when."""
    segs = _segments(text)
    found = [{k for k in weights if k in low} for low in (fold(text[a:b]) for a, b in segs)]
    best = (0.0, 0, min(len(text), width))
    for i, (start, _) in enumerate(segs):
        if not found[i]:
            continue                        # a better window starts at a line that matches
        have: set[str] = set()
        last = i
        for j in range(i, len(segs)):
            if segs[j][1] - start > width and j > i:
                break
            if found[j] - have:
                have |= found[j]
                last = j
        weight = sum(weights[k] for k in have)
        if weight > best[0] + 1e-9:
            best = (weight, start, segs[last][1])
    weight, start, end = best
    if weight:                              # the room left over: a third of it before the first match, the rest after
        start = max(0, start - max(0, width - (end - start)) // 3)
        start = text.rfind("\n", 0, start) + 1 if start else 0
        end = min(len(text), start + width)
        heads = [m.start() for m in MESSAGE_HEADER.finditer(text, 0, start)]
        if heads and not MESSAGE_HEADER.match(text, start) and start - heads[-1] < width // 2:
            start = heads[-1]
    return weight, start, end


def excerpt(body: str, words: list[str], width: int = 900, weights: dict[str, float] | None = None) -> str:
    """The part of `body` that says the most of `words` (the unit's header line kept). `weights` (word_weights) tells
    which of them count; without it all count the same."""
    head, _, rest = body.partition("\n")
    if len(rest) <= width:
        return body
    _, start, end = _best_window(rest, weights if weights is not None else dict.fromkeys(query_keys(words), 1.0), width)
    return f"{head}\n{'… ' if start else ''}{rest[start:end].strip()}{' …' if end < len(rest) else ''}"


def weight_in(body: str, weights: dict[str, float], width: int = 900) -> float:
    """How much of the weighed words the best part of `body` says (excerpt)."""
    return _best_window(body.partition("\n")[2], weights, width)[0]
