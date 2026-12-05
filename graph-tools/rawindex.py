# SPDX-License-Identifier: AGPL-3.0-only
"""The raw-text index: every note of the vault (chats by conversation-day, email threads, the diary and notes,
meetings, the calendar) in one SQLite FTS5 table, searched with BM25. `ask` reads its passages first.

Why: the owner's imports are the ground truth. Measured on a private 550-question eval of his own data (2026-12-05),
graph facts alone held the answer for 49% of questions and Graphiti's search returned it for 28%. BM25 over the raw
text, queried in the owner's languages, returned it for 57% with passages alone. Most of that gain comes from
searching in several languages at once: the caller (the bot) passes Russian, English and French variants as `terms`.

    index = RawIndex(vault_dir, db_path, skip_dirs)
    index.update()                     # incremental: only files whose size or mtime changed; removed files leave
    index.search(["new flat", "new apartment", "nouvel appartement"], years={2021}, limit=10)

Units. A chat or mail log (a note with `**YYYY-MM-DD ...**` message headers) is cut into one unit per day, and a long
day on message boundaries. Any other note is one unit, cut on paragraph boundaries. Each unit's text starts with a
header line (folder, note title, day), so names and dates in the header are searchable too.

Words. FTS5's unicode61 tokenizer folds case and diacritics. Inflecting languages (Russian, French) change a word's
ending, so a query word is cut to the part its siblings in the index share (`stem_in`, from the index's own vocabulary)
and matched as a prefix: a city's name in one grammatical case finds it in the others. No word lists
(docs/NO_VOCABULARIES.md).

The index is private data: a second copy of the vault's text. It lives in graph-tools' own state directory (never in
the vault, so the vault's snapshots do not take it), its file is created 0600, and nothing here logs any text.
One writer (the updater thread); readers open their own read-only connections. Standard library only.
"""
from __future__ import annotations

import os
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
SCHEMA_VERSION = "1"



def fold(word: str) -> str:
    """A word as the index's tokenizer stores it: case folded, diacritics removed (Unicode data, no table)."""
    return "".join(c for c in unicodedata.normalize("NFKD", word.casefold()) if not unicodedata.combining(c))


def stem_in(vocab: list[str], word: str) -> str:
    """The part of `word` its inflected siblings in the index share (the index's own vocabulary, as
    lexicon.CorpusStats.stem does with the vault's words; no ending tables, docs/NO_VOCABULARIES.md): siblings
    differ from it only in their last two letters and are at most two letters longer. A capitalised word (a
    name) keeps at least five letters; a short word, or one with no sibling, stays whole."""
    low = fold(word)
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


def _match_token(word: str, vocab_of) -> str | None:
    """One query word as an FTS5 term: quoted (no operators can be injected); a prefix when its stem is shorter."""
    low = fold(word).replace('"', "")
    if not low:
        return None
    s = stem_in(vocab_of(low), word).replace('"', "")
    return f'"{s}"*' if s != low else f'"{s}"'


def query_words(text: str) -> list[str]:
    return [w for w in WORD.findall(text or "") if len(w) >= 2]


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
        con.executescript("""
            CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
            CREATE TABLE IF NOT EXISTS files(path TEXT PRIMARY KEY, mtime INTEGER, size INTEGER);
            CREATE TABLE IF NOT EXISTS chunks(id INTEGER PRIMARY KEY, path TEXT, day TEXT, body TEXT);
            CREATE INDEX IF NOT EXISTS chunks_path ON chunks(path);
            CREATE VIRTUAL TABLE IF NOT EXISTS docs USING fts5(body, content='chunks', content_rowid='id',
                tokenize='unicode61 remove_diacritics 2', prefix='3 4 5');
            CREATE VIRTUAL TABLE IF NOT EXISTS vocab USING fts5vocab(docs, 'row');
            CREATE TRIGGER IF NOT EXISTS chunks_ai AFTER INSERT ON chunks BEGIN
                INSERT INTO docs(rowid, body) VALUES (new.id, new.body); END;
            CREATE TRIGGER IF NOT EXISTS chunks_ad AFTER DELETE ON chunks BEGIN
                INSERT INTO docs(docs, rowid, body) VALUES ('delete', old.id, old.body); END;
        """)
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
                con.executemany("INSERT INTO chunks(path, day, body) VALUES (?,?,?)",
                                [(rel, day, body) for day, body in rows])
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

    def search(self, queries: list[str], years=(), days=(), limit: int = 10, per_query: int = 30,
               only_years=(), skip_prefixes=()) -> list[dict]:
        """The units that best match any of `queries` (each a few words; all of its words must occur, then any),
        fused by reciprocal rank; units on the asked days or in the asked years rank higher. `only_years` keeps
        units dated in those years alone, and `skip_prefixes` leaves out vault paths that start with one of them
        (both inside the query, so they do not use up `per_query`).
        -> [{"path", "day", "body", "score"}]"""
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
            groups = []
            for q in queries:
                toks = [t for t in (_match_token(w, vocab_of) for w in query_words(q)) if t]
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
        s = fold(w)[:max(3, len(fold(w)) - 2)]
        if len(s) >= 3:
            p = low.find(s)
            if p >= 0 and (pos < 0 or p < pos):
                pos = p
    start = max(0, pos - width // 3) if pos >= 0 else 0
    start = rest.rfind("\n", 0, start) + 1 if start else 0
    piece = rest[start:start + width]
    return f"{head}\n{'… ' if start else ''}{piece.strip()}{' …' if start + width < len(rest) else ''}"
