# SPDX-License-Identifier: AGPL-3.0-only
"""Reading a question with what the system already knows, instead of word lists.

The owner's rule: no hand-written vocabularies (stopwords, intent maps, diminutive, kinship or
ending tables, month lists). Each of those had a source of truth the stack already holds:

  - filler words (who, когда, the, такой)  -> statistics of the owner's own vault (CorpusStats): a
    word in a large share of a stratified sample of notes, and written in lower case when it is
    not the first word of a sentence, is filler in any language; a name is capitalised there;
  - a word's other inflected forms ("плитки", "плитка", "плитку") -> the words that occur in that
    same vault (CorpusStats.stem: the prefix the word shares with its siblings);
  - month names -> CLDR locale data (babel) for the languages in OWNER_LANGUAGES;
  - what a word or a name means across languages and scripts (grandpa ~ Дед, Выдумским ~ Vydumski)
    -> the stack's embedder (Embedder) and the graph's own entity names (their name_embedding is
    indexed in Memgraph: Graph.near_names);
  - which calendar entries a question is about (a flight question finds "Flight to …") -> the
    embeddings of the calendar's own titles (CalendarIndex).

Everything fails open: no embedder, no graph, a sample still building — a method answers "unknown"
and ask() falls back to plain matching. Standard library plus babel.
"""
from __future__ import annotations

import base64
import bisect
import json
import math
import os
import re
import threading
import time
import urllib.request
from array import array
from collections import defaultdict
from pathlib import Path

WORD = re.compile(r"[^\W\d_][\w'’\-]*")
_HEADER = re.compile(r"^\*\*\d{4}-\d\d-\d\d[^*]*\*\*\s*$")      # a vault chat note's message header
_SENTENCE_END = re.compile(r"[.!?…:;\n]\s*$")
_ADDRESS = re.compile(r"\S+@\S+|\w+://\S+|\bwww\.\S+|\b[\w-]+(?:\.[\w-]+)+\b")   # mail, URLs, domains: not prose

EMBEDDER_URL = os.environ.get("GRAPH_TOOLS_EMBEDDER_URL", "http://embedder:8000/v1/embeddings")
EMBEDDER_MODEL, EMBEDDER_DIMS = "voyage-4-nano", 1024     # the graph's embedder (graphiti-feeder/embedding.py)
NODE_VECTOR_INDEX = "entity_name_embedding"               # graphiti_memgraph/search.py
EDGE_VECTOR_INDEX = "edge_fact_embedding"


def common_prefix(a: str, b: str) -> int:
    n = 0
    for x, y in zip(a, b):
        if x != y:
            break
        n += 1
    return n


def inflected(word: str, base: str) -> bool:
    """`word` is `base` with another ending: they differ only in their last letters (a case or number
    ending in any language) and share most of both. Lower-case input in one script. No table of
    endings: one length rule for every language —
      the last letter only, on words of 3+ letters    Аня / Ане, июня / июне, мая / мае
      3+ shared, base +1 letter at most, word +3      Ваня / Ваней, Дед / дедом, Гоша / Гоши
      4+ shared, base +2 letters at most, word +3     Узорский / Узорским, января / январе
    A word that is only the start of the other is not another form of it («Ира», «Ирак»; «Marc»,
    «March»). «Федя» and «Федор» are two words."""
    if not word or not base:
        return False
    if word == base:
        return True
    lcp = common_prefix(word, base)
    wt, bt = len(word) - lcp, len(base) - lcp
    if not wt:                       # a word cut short is not another ending ("Marc" is not "March")
        return False
    if lcp >= 2 and wt <= 1 and bt <= 1 and min(len(word), len(base)) >= 3:
        return True
    if lcp >= 3 and bt <= 1 and wt <= 3:
        return True
    return lcp >= 4 and bt <= 2 and wt <= 3


# ── the owner's own corpus ──────────────────────────────────────────────────────────────────────
class CorpusStats:
    """Document frequency and mid-sentence capitalisation of every word in a stratified sample of
    the vault's notes (the same number of notes from each top-level folder, so one big source — mail
    headers, a calendar — does not decide what is common). Built in the background; refreshed daily."""

    SAMPLE = 3000                 # notes
    MAX_CHARS = 200_000           # read per note
    REFRESH = 24 * 3600.0
    # Filler: in at least this share of notes AND capitalised in at most this share of its
    # mid-sentence occurrences. Measured on the owner's vault: the question
    # words of both languages (и, что, the, когда, who, такой, напиши) sit at 4-40 % with capitalisation
    # at most 28 % ("new", of New York); names as frequent are capitalised in 49-97 % of their uses
    # (an employer or a city less so, when it also appears in lower case), once mail
    # addresses and URLs are left out of the counts.
    COMMON_SHARE = 0.04
    CAPITALISED_SHARE = 0.3

    def __init__(self, vault: Path, sample: int | None = None, reader=None):
        """`reader`: graph-tools passes vault_search, whose `head` and `epoch` keep a read-only copy's withheld text out
        of the counts. Without one the notes are read as they are: this file is also used by itself (draft-check)."""
        self.vault = Path(vault)
        self.reader = reader
        self.sample = sample or self.SAMPLE
        self.n = 0
        self.df: dict[str, int] = {}
        self.cap: dict[str, tuple[int, int]] = {}         # word -> (capitalised, lower) mid-sentence
        self.words: list[str] = []                         # sorted vocabulary (stem lookups)
        self.built = 0.0
        self.epoch = None                                  # what the vault withheld when they were counted
        self._lock = threading.Lock()
        self._building = False

    # building ------------------------------------------------------------------------------------
    def _files(self) -> list[Path]:
        by: dict[str, list[Path]] = defaultdict(list)
        for p in sorted(self.vault.rglob("*.md")):
            rel = p.relative_to(self.vault).parts
            by[rel[0] if len(rel) > 1 else "."].append(p)
        quota = max(1, self.sample // max(1, len(by)))
        out: list[Path] = []
        for _k, fs in sorted(by.items()):
            step = max(1, len(fs) // quota)
            out += fs[::step][:quota]
        return out

    def _epoch(self):
        return self.reader.epoch() if self.reader is not None else ""

    def _head(self, path) -> str:
        if self.reader is not None:
            return self.reader.head(path, self.MAX_CHARS)
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read(self.MAX_CHARS)

    def build(self) -> None:
        epoch = self._epoch()
        df: dict[str, int] = defaultdict(int)
        cap: dict[str, list[int]] = defaultdict(lambda: [0, 0])
        n = 0
        for f in self._files():
            try:
                text = self._head(f)
            except OSError:
                continue
            if text.startswith("---"):
                end = text.find("\n---", 3)
                text = text[end + 4:] if end > 0 else text
            n += 1
            seen = set()
            for line in text.splitlines():
                if _HEADER.match(line.strip()):
                    continue
                line = _ADDRESS.sub(" ", line)
                for m in WORD.finditer(line):
                    w = m.group(0).strip("'’-")
                    if not w:
                        continue
                    low = w.casefold()
                    seen.add(low)
                    before = line[:m.start()]
                    if before.strip() and not _SENTENCE_END.search(before):
                        cap[low][0 if w[:1].isupper() else 1] += 1
            for w in seen:
                df[w] += 1
        with self._lock:
            self.n = n
            self.df = dict(df)
            self.cap = {w: (c[0], c[1]) for w, c in cap.items()}
            self.words = sorted(self.df)
            self.built, self.epoch = time.monotonic(), epoch

    def ensure(self, wait: float = 0.0) -> bool:
        """Start a (re)build when there is none or it is old; wait up to `wait` seconds for the first."""
        stale = not self.built or time.monotonic() - self.built > self.REFRESH or self.epoch != self._epoch()
        if stale and not self._building:
            self._building = True

            def run():
                try:
                    self.build()
                finally:
                    self._building = False
            threading.Thread(target=run, name="corpus-stats", daemon=True).start()
        if not self.built and wait > 0:
            deadline = time.monotonic() + wait
            while not self.built and time.monotonic() < deadline:
                time.sleep(0.05)
        return bool(self.built)

    # questions -----------------------------------------------------------------------------------
    def share(self, word: str) -> float:
        return self.df.get(word.casefold(), 0) / self.n if self.n else 0.0

    def capitalised(self, word: str) -> float | None:
        c, low = self.cap.get(word.casefold(), (0, 0))
        return c / (c + low) if c + low else None

    def common(self, word: str) -> bool:
        """Filler: frequent in the owner's notes and not a name (names stay capitalised mid-sentence)."""
        if not self.n:
            return False
        cap = self.capitalised(word)
        return self.share(word) >= self.COMMON_SHARE and (cap is None or cap <= self.CAPITALISED_SHARE)

    def stem(self, word: str) -> str:
        """The part of `word` its inflected siblings in the vault share («плитки» -> «плитк», as the
        notes also say «плитка», «плитку»), for a substring search that finds every form: siblings
        differ from it only in their last two letters and are at most two letters longer. A
        capitalised word (a name) keeps at least five letters. The word itself when the vault has no
        sibling or the word is short."""
        low = word.casefold()
        if len(low) < 5 or not self.words:
            return word
        lo = max(5 if word[:1].isupper() else 4, len(low) - 2)
        if lo >= len(low):
            return word
        prefix = low[:lo]
        i = bisect.bisect_left(self.words, prefix)
        best = len(low)
        while i < len(self.words) and self.words[i].startswith(prefix):
            s = self.words[i]
            i += 1
            if s != low and len(s) <= len(low) + 2:
                best = min(best, common_prefix(s, low))
        return word[:best]


# ── locale data ─────────────────────────────────────────────────────────────────────────────────
class Months:
    """Month names of the owner's languages from CLDR (babel): wide and abbreviated, the format form
    ("сентября", as in a date) and the stand-alone one ("сентябрь"). A word is a month when it is one
    of them, or one of four letters or more with its last letter changed ("январе", "июне"; not
    "marching", "Мартин", "maybe")."""

    def __init__(self, languages: list[str]):
        self.names: dict[str, int] = {}
        try:
            from babel import Locale
        except ImportError:                     # degrade: digits-only dates still parse
            return
        for lang in languages or ["en"]:
            try:
                loc = Locale.parse(lang)
            except Exception:
                continue
            for ctx in ("format", "stand-alone"):
                for width in ("wide", "abbreviated"):
                    for num, name in loc.months[ctx][width].items():
                        self.names.setdefault(name.casefold().rstrip("."), num)
        self._long = [(n, m) for n, m in self.names.items() if len(n) >= 4]

    @staticmethod
    def _form_of(w: str, n: str) -> bool:
        """`w` is month name `n` with its last letter changed («январе», «сентябре», «июне»), held closer
        than names are: «Мартин», «Марси» are not «март», «Marc» is not «March»."""
        lcp = common_prefix(w, n)
        return lcp >= 3 and len(w) - lcp == 1 and len(n) - lcp <= 1

    def __call__(self, word: str, abbreviated: bool = False) -> int | None:
        """The month `word` names, else None. `abbreviated`: also the first four letters or more of a
        month name ("sept") — only where a day number stands next to it, since "Marc" is a name."""
        w = (word or "").casefold().rstrip(".")
        if w in self.names:
            return self.names[w]
        if len(w) >= 4:
            hits = {m for n, m in self._long if self._form_of(w, n) or (abbreviated and n.startswith(w))}
            if len(hits) == 1:
                return hits.pop()
        return None


# ── the embedder and the graph's names ──────────────────────────────────────────────────────────
def unit_vector(v) -> array:
    """A float32 copy of `v` scaled to length 1 (cosine is then a dot product; 4 bytes a number)."""
    a = array("f", v)
    n = math.sqrt(math.fsum(x * x for x in a))
    if n:
        for i in range(len(a)):
            a[i] /= n
    return a


def dot(a, b) -> float:
    return math.sumprod(a, b) if hasattr(math, "sumprod") else sum(x * y for x, y in zip(a, b))


class Embedder:
    """The stack's embedder, with a small memory of what it embedded. Never raises: None when it is
    down or slower than `timeout`. Vectors come back as unit float32 arrays."""

    def __init__(self, url: str = EMBEDDER_URL, cache: int = 4096):
        self.url = url
        self.cache: dict[tuple[str, str], array] = {}
        self.max = cache
        self._lock = threading.Lock()

    def embed(self, texts: list[str], kind: str = "document", timeout: float = 8.0) -> list[array] | None:
        if not texts:
            return []
        want = [t for t in dict.fromkeys(texts) if (kind, t) not in self.cache]
        if want:
            body = {"model": EMBEDDER_MODEL, "input": want, "dimensions": EMBEDDER_DIMS, "input_type": kind}
            req = urllib.request.Request(self.url, data=json.dumps(body).encode(), method="POST",
                                         headers={"content-type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    data = json.loads(r.read())["data"]
            except Exception:
                return None
            with self._lock:
                if len(self.cache) + len(want) > self.max:
                    self.cache.clear()
                for t, d in zip(want, data):
                    self.cache[(kind, t)] = unit_vector(d["embedding"])
        got = [self.cache.get((kind, t)) for t in texts]
        return None if any(g is None for g in got) else got


class Graph:
    """The graph's own names: exact entity names, and the names nearest a text by embedding."""

    def __init__(self, driver):
        self.driver = driver

    def known(self, names: list[str]) -> set[str]:
        """Which of `names` are an entity's exact name (as written) somewhere in the graph."""
        if self.driver is None or not names:
            return set()
        try:
            with self.driver.session() as s:
                return {r["n"] for r in s.run("UNWIND $names AS x MATCH (n:Entity {name: x}) RETURN DISTINCT n.name AS n",
                                              names=list(dict.fromkeys(names)))}
        except Exception:
            return set()

    def near_names(self, vector, k: int = 20, floor: float = 0.0) -> list[tuple[str, float]]:
        """Distinct entity names nearest `vector` (a document embedding of a name), best first."""
        if self.driver is None or vector is None:
            return []
        try:
            with self.driver.session() as s:
                rows = s.run(f'CALL vector_search.search("{NODE_VECTOR_INDEX}", $k, $v) YIELD node, similarity '
                             "RETURN node.name AS n, similarity AS s", k=k, v=list(vector)).data()
        except Exception:
            return []
        out: dict[str, float] = {}
        for r in rows:
            if r["n"] and r["s"] >= floor and r["n"] not in out:
                out[r["n"]] = r["s"]
        return sorted(out.items(), key=lambda kv: -kv[1])


# ── the calendar's own titles ───────────────────────────────────────────────────────────────────
class CalendarIndex:
    """Every distinct calendar entry title with its embedding, kept in memory (and in a cache file
    when the container has somewhere to write), refreshed when the Calendar folder changes. The first
    build embeds every title in the background; until it is done, `similar` answers nothing."""

    REFRESH = 600.0
    BATCH = 64

    def __init__(self, vault: Path, embedder: Embedder, cache_file: str | None = None):
        self.root = Path(vault) / "Calendar"
        self.embedder = embedder
        self.cache_file = cache_file or os.environ.get("GRAPH_TOOLS_CALENDAR_CACHE", "/tmp/graph-tools-calendar.json")
        self.entries: dict[str, list[tuple[str, str]]] = {}   # title -> [(day, '## heading')]
        self.vectors: dict[str, array] = {}
        self.checked = 0.0
        self._sig = None
        self._building = False
        self._load_cache()

    def _load_cache(self) -> None:
        try:
            with open(self.cache_file, encoding="utf-8") as f:
                raw = json.load(f)
            vectors = {}
            for k, v in raw.items():
                a = array("f")
                a.frombytes(base64.b64decode(v))
                vectors[k] = a
            self.vectors = vectors
        except (OSError, ValueError, TypeError):
            self.vectors = {}

    def _save_cache(self) -> None:
        try:
            tmp = self.cache_file + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({k: base64.b64encode(v.tobytes()).decode() for k, v in self.vectors.items()}, f)
            os.replace(tmp, self.cache_file)
        except OSError:
            pass

    @staticmethod
    def title_of(heading: str) -> str:
        """'## 09:50–13:35 · Flight to Golvik (XX 123)' -> 'Flight to Golvik (XX 123)'."""
        h = heading[3:].strip() if heading.startswith("## ") else heading.strip()
        return h.split(" · ", 1)[1].strip() if " · " in h else h

    def _scan(self) -> None:
        entries: dict[str, list[tuple[str, str]]] = defaultdict(list)
        for f in sorted(self.root.glob("*/*.md")):
            try:
                text = f.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for ln in text.splitlines():
                if ln.startswith("## "):
                    entries[self.title_of(ln)].append((f.stem, ln[3:].strip()))
        self.entries = dict(entries)

    def refresh(self) -> None:
        if self._building or time.monotonic() - self.checked < self.REFRESH:
            return
        self.checked = time.monotonic()
        try:
            files = list(self.root.glob("*/*.md"))
            sig = (len(files), max((f.stat().st_mtime for f in files), default=0))
        except OSError:
            return
        if sig == self._sig and self.entries:
            return
        self._building = True

        def run():
            try:
                self._scan()
                todo = [t for t in self.entries if t not in self.vectors]
                for i in range(0, len(todo), self.BATCH):
                    vs = self.embedder.embed(todo[i:i + self.BATCH], "document", timeout=120)
                    if vs is None:
                        return                                     # embedder away: next refresh resumes
                    for t, v in zip(todo[i:i + self.BATCH], vs):
                        if v is not None:
                            self.vectors[t] = v
                    if (i // self.BATCH) % 20 == 19:
                        self._save_cache()
                self._save_cache()
                self._sig = sig
            finally:
                self._building = False
        threading.Thread(target=run, name="calendar-index", daemon=True).start()

    def similar(self, qvec, limit: int = 12, floor: float = 0.0) -> list[tuple[float, str]]:
        """(cosine, title) of the titles nearest a question embedding, best first."""
        if qvec is None:
            return []
        entries = self.entries                      # a snapshot: the index fills in the background
        scored = [(dot(qvec, v), t) for t, v in list(self.vectors.items()) if t in entries]
        scored = [x for x in scored if x[0] >= floor]
        scored.sort(reverse=True)
        return scored[:limit]


class TextIndex:
    """Embeddings of a set of texts by key (recorded meetings: title and summary), kept in memory and
    in a cache file, filled in the background as texts appear or change. `similar` answers from what
    is embedded so far."""

    BATCH = 32

    def __init__(self, embedder: Embedder, cache_file: str):
        self.embedder = embedder
        self.cache_file = cache_file
        self.vectors: dict[str, array] = {}
        self._building = False
        try:
            with open(cache_file, encoding="utf-8") as f:
                for k, v in json.load(f).items():
                    a = array("f")
                    a.frombytes(base64.b64decode(v))
                    self.vectors[k] = a
        except (OSError, ValueError, TypeError):
            pass

    @staticmethod
    def key(name: str, text: str) -> str:
        import hashlib
        return name + "#" + hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]

    def update(self, items: dict[str, str]) -> None:
        """items: name -> text. Embeds the ones not embedded yet, in the background."""
        todo = {self.key(k, t): t for k, t in items.items() if t and self.key(k, t) not in self.vectors}
        if not todo or self._building:
            return
        self._building = True

        def run():
            try:
                keys = list(todo)
                for i in range(0, len(keys), self.BATCH):
                    chunk = keys[i:i + self.BATCH]
                    vs = self.embedder.embed([todo[k] for k in chunk], "document", timeout=120)
                    if vs is None:
                        return
                    self.vectors.update(zip(chunk, vs))
                tmp = self.cache_file + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump({k: base64.b64encode(v.tobytes()).decode() for k, v in self.vectors.items()}, f)
                os.replace(tmp, self.cache_file)
            except OSError:
                pass
            finally:
                self._building = False
        threading.Thread(target=run, name="text-index", daemon=True).start()

    def similar(self, qvec, items: dict[str, str], limit: int = 3, floor: float = 0.0) -> list[tuple[float, str]]:
        """(cosine, name) of the items nearest a question embedding, best first."""
        if qvec is None:
            return []
        scored = []
        vectors = dict(self.vectors)                # a snapshot: the index fills in the background
        for name, text in items.items():
            v = vectors.get(self.key(name, text))
            if v is not None:
                sc = dot(qvec, v)
                if sc >= floor:
                    scored.append((sc, name))
        scored.sort(reverse=True)
        return scored[:limit]
