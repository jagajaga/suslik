# SPDX-License-Identifier: AGPL-3.0-only
"""Raw full-text search over the Obsidian vault, for the graph-tools hybrid retriever.

The entity graph only knows what extraction captured; specifics — a shop address,
an order confirmation, a ticket, a one-off brand name — often live only in the raw
markdown. This module greps the read-only vault mounted at ``$VAULT_DIR`` so
``recall()`` can blend those raw hits with graph facts, and the ``vault_search``
MCP tool can surface them on demand.

Confined by construction: the search root is the fixed ``$VAULT_DIR`` (never a
user-supplied path), and terms only ever reach grep as ``-e <term>`` argv values
(no shell, and a leading ``-`` can't be read as a flag). Output is captured as
bytes and decoded with ``errors="replace"`` so one malformed note can't break the
whole search; the pure-Python fallback is wall-clock bounded. Standard library only.

On a read-only copy (the experimental instance, GRAPH_READ_ONLY_COPY=1) server.py sets ``VIEW``: the vault as it
may be served there, without the raw-text units of the owner's locked-away contours (`View`). Every reader of the
vault in graph-tools other than the raw-text index (which never stores them, rawindex.py) goes through it: grep's
matches (`served`), and whole notes (`read`). Without it, the vault is read as it is.
"""

import hashlib
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import unquote

import rawindex as _R

# The vault as a read-only copy may serve it (a View), set by server.py there; None: the vault as it is.
VIEW = None


class View:
    """The vault without the lines of the raw-text units it withholds (`withheld()`: a rawindex.Withheld, on a
    read-only copy the sealed store's units, sealed_copy.Gate.units).

    In every note, each line a withheld unit's text touches (rawindex.note_units: where the index cuts it) is blank, and
    a grep match is served only when it is the text of a line that is not, in the note as read here (a note that changed
    since grep read it is matched against what it holds now). Nothing is served of a note whose sealed text is in none
    of its units any more (rawindex.Withheld.whole), of one the labeller never reads (rawindex.readable: the app's own
    folders, the trash, `_filtered`), when what is withheld cannot be told, when the note cannot be read, or when a lone
    carriage return would make grep count the lines of one with a withheld unit otherwise."""

    def __init__(self, vault_dir: str, withheld):
        self.roots = (os.path.abspath(vault_dir), os.path.realpath(vault_dir))
        self.withheld = withheld
        self._cuts: dict = {}            # note -> (what is withheld, the note's bytes: hashes; what that gave)

    def _rels(self, path) -> set:
        """The note's names in the vault: as it is given, and where it really is. A file outside the
        vault has a name starting with "..", which rawindex.readable refuses: nothing of it is served."""
        p = str(path)
        name, real = (os.path.relpath(q, root).replace(os.sep, "/")
                      for root, q in zip(self.roots, (os.path.abspath(p), os.path.realpath(p))))
        return {real} if name.startswith("..") else {name, real}

    def note(self, path):
        """None: nothing of the note may be served; else (its text, the numbers of its blank lines)."""
        try:
            w = self.withheld()
        except Exception:  # noqa: BLE001 - cannot tell what is withheld: nothing
            return None
        rels = self._rels(path)
        if not rels or not all(_R.readable(r) for r in rels):
            return None
        try:
            raw = Path(path).read_bytes()
        except OSError:
            return None
        text = _R.decode_note(raw)
        key = (w.digest, hashlib.sha256(raw).digest())
        was = self._cuts.get(str(path))
        if was is None or was[0] != key:
            was = (key, self._blank(w, rels, raw, text))
            self._cuts[str(path)] = was
        return None if was[1] is None else (text, was[1])

    @staticmethod
    def _blank(w, rels, raw: bytes, text: str):
        """The numbers of the note's lines that are withheld; None when all of it is."""
        if not w.texts:
            return frozenset()
        units = [(u, _R.text_sha(u.text)) for u in _R.note_units(min(rels), text)]
        shas = [(u.n, sha) for u, sha in units]
        if any(w.whole(rel, (sha for _, sha in shas)) for rel in rels):
            return None
        locked = w.locked(min(rels), shas)
        if locked and b"\r" in raw.replace(b"\r\n", b""):
            return None
        return frozenset(_R.lines_of(text, [span for u, _ in units if u.n in locked for span in u.at]))

    def whole(self, path) -> bool:
        """Whether all of a note may be served."""
        got = self.note(path)
        return got is not None and not got[1]

    def opens(self, path) -> bool:
        """Whether what a note begins with (its title, a meeting's summary) may be served."""
        got = self.note(path)
        first = got and next((i for i, ln in enumerate(got[0].split("\n"), 1) if ln.strip()), None)
        return bool(first) and first not in got[1]

    def read(self, path) -> str:
        """A note's text, its withheld lines blank ("" when none of it may be served). Raises OSError as reading
        does."""
        got = self.note(path)
        if got is None:
            Path(path).stat()                 # a note that is not there reads as not there
            return ""
        text, blank = got
        if not blank:
            return text
        return "\n".join("" if i in blank else ln for i, ln in enumerate(text.split("\n"), 1))

    def served(self, matches):
        """Those of the grep matches (path, line number, text) that may be served, one by one. Only the note being
        matched is held: grep gives a note's matches together."""
        at, note = None, None
        for path, lineno, text in matches:
            if path != at:
                got = self.note(path)
                at, note = path, got and (got[0].split("\n") if got[1] else None, got[1])
            if note is None:
                continue
            lines, blank = note
            if not blank or (lineno not in blank and 0 < lineno <= len(lines)
                             and lines[lineno - 1] == text.removesuffix("\r")):
                yield path, lineno, text


def read(path) -> str:
    """A note as graph-tools may serve it here (VIEW), else as it is: UTF-8, bad bytes replaced."""
    if VIEW is not None:
        return VIEW.read(path)
    return Path(path).read_text(encoding="utf-8", errors="replace")


def head(path, n: int) -> str:
    """The first `n` characters of `read`."""
    if VIEW is not None:
        return VIEW.read(path)[:n]
    with open(path, encoding="utf-8", errors="replace") as f:
        return f.read(n)


def epoch():
    """What the vault's readers here depend on besides the notes themselves, for a cache of what they read: "" for
    the vault as it is; on a read-only copy what it withholds now; None when that cannot be told (serve nothing)."""
    if VIEW is None:
        return ""
    try:
        return VIEW.withheld().digest
    except Exception:  # noqa: BLE001
        return None


def per_file() -> list[str]:
    """grep's own limit on one note's matches. None where a view takes matches away afterwards: withheld lines would
    use it up (`served` applies it then)."""
    return [f"-m{_PER_FILE_CAP}"] if VIEW is None else []


def served(matches):
    """grep's matches (path, line number, text) that may be served here (VIEW), at most _PER_FILE_CAP of a note."""
    if VIEW is None:
        return list(matches)
    n: dict = {}
    out = []
    for m in VIEW.served(matches):
        n[m[0]] = n.get(m[0], 0) + 1
        if n[m[0]] <= _PER_FILE_CAP:
            out.append(m)
    return out


def grep_served(cmd: list[str], timeout: float) -> tuple[list[tuple[str, int, str]], int]:
    """(the matches of a `grep -nZ` that may be served here, its exit status: negative when it ran out of time). Its
    output is read as it comes: without grep's own limit (`per_file`) a common word matches most of a large vault."""
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    timer = threading.Timer(timeout, p.kill)
    timer.start()

    def matches():
        for raw in p.stdout:                                   # "PATH\0LINENO:TEXT"
            path, sep, rest = raw.decode("utf-8", errors="replace").removesuffix("\n").partition("\0")
            lineno, sep2, text = rest.partition(":")
            if sep and sep2 and lineno.isdigit():
                yield path, int(lineno), text
    try:
        out = served(matches())
        return out, p.wait()
    finally:
        timer.cancel()
        p.kill()                                               # nothing, unless reading it failed
        p.stdout.close()
        p.wait()


_ISO_DATE = re.compile(r"\b(20\d{2}-\d{2}-\d{2})\b")
_URL = re.compile(r"https?://\S+")
_SNIPPET_MAX = 200
_PER_FILE_CAP = 30
_MAX_FILES_CAP = 25
_TIMEOUT = 20


def _grep_matches(base: Path, terms: list[str], timeout: int) -> list[tuple[str, int, str]]:
    grep = shutil.which("grep")
    if grep:
        cmd = [grep, "-r", "-i", "-n", "-I", "-F", "-Z", *per_file(), "--include=*.md"]
        for t in terms:
            cmd += ["-e", t]
        cmd.append(str(base))
        try:
            out, rc = grep_served(cmd, timeout)
            if rc in (0, 1):  # 0 = matches, 1 = none; >1 = error, <0 = out of time → fall back
                return out
        except OSError:
            pass
    return _python_matches(base, terms, timeout)


def _python_matches(base: Path, terms: list[str], timeout: int) -> list[tuple[str, int, str]]:
    lowered = [t.lower() for t in terms]
    out: list[tuple[str, int, str]] = []
    deadline = time.monotonic() + timeout
    for path in base.rglob("*.md"):
        if time.monotonic() > deadline:
            break
        if not path.is_file():
            continue
        try:
            text = read(path)
        except OSError:
            continue
        hits = 0
        for i, line in enumerate(text.splitlines(), 1):
            if any(t in line.lower() for t in lowered):
                out.append((str(path), i, line))
                hits += 1
                if hits >= _PER_FILE_CAP:
                    break
    return out


def _rank(base: Path, terms: list[str], max_files: int, per_file: int) -> list[tuple[str, dict]]:
    lowered = [t.lower() for t in terms]
    by_file: dict[str, dict] = {}
    for path, lineno, text in _grep_matches(base, terms, _TIMEOUT):
        rec = by_file.setdefault(path, {"lines": [], "terms": set(), "count": 0})
        rec["count"] += 1
        low = text.lower()
        for t in lowered:
            if t in low:
                rec["terms"].add(t)
        if len(rec["lines"]) < per_file:
            rec["lines"].append((lineno, text))
    ranked = sorted(by_file.items(), key=lambda kv: (-len(kv[1]["terms"]), -kv[1]["count"], kv[0]))
    return ranked[:max_files]


def _clean_snippet(text: str, lowered: list[str]) -> str:
    """Collapse URLs to [url] — EXCEPT a URL that itself carries a matched term.

    The anchor case that exposed this: the ONLY line joining a trip to MUSTERHOF is a bare
    Google Maps URL (`…/maps/search/Erika-Mustermann-Weg+10+%7C+99998+Musterh%C3%B6he`). Blanket
    `_URL.sub("[url]", …)` destroyed the address before the model ever saw it — the walk failed on a
    formatting bug, not on retrieval. A term-bearing URL is kept and percent-decoded, so
    `Musterh%C3%B6he` renders as `Musterhöhe`. Noise URLs still collapse.
    """
    def _sub(m: re.Match) -> str:
        raw = m.group(0)
        try:
            decoded = unquote(raw)
        except Exception:
            decoded = raw
        return decoded if any(t in decoded.casefold() for t in lowered) else "[url]"

    return _URL.sub(_sub, text)


def search(vault_dir: str, terms: list[str], max_files: int = 6, per_file: int = 3) -> str:
    """Return a markdown block of the top raw-note hits, or "" when nothing matches."""
    terms = [t for t in (terms or []) if t and t.strip()]
    if not terms:
        return ""
    max_files = max(1, min(max_files, _MAX_FILES_CAP))
    per_file = max(1, min(per_file, _PER_FILE_CAP))
    base = Path(vault_dir).resolve()
    if not base.is_dir():
        return ""
    ranked = _rank(base, terms, max_files, per_file)
    if not ranked:
        return ""
    lowered = [t.casefold() for t in terms]
    lines = []
    for path, rec in ranked:
        try:
            rel = str(Path(path).resolve().relative_to(base))
        except (ValueError, OSError):
            rel = path
        dates = sorted({d for _ln, tx in rec["lines"] for d in _ISO_DATE.findall(tx)})
        datestr = f" · latest {dates[-1]}" if dates else ""
        lines.append(f"▸ {rel}{datestr} · matched: {' '.join(sorted(rec['terms']))}")
        for _lineno, text in rec["lines"]:
            snippet = _clean_snippet(text, lowered).strip()
            if len(snippet) > _SNIPPET_MAX:
                snippet = snippet[:_SNIPPET_MAX] + "…"
            lines.append(f"    {snippet}")
    return "\n".join(lines)


_DF_GATE = 5  # a literal in more than this many files is a hub, not a join key

# TYPED extractors. Bare numerics are deliberately excluded: one five-digit number appeared in dozens of files, so an
# untyped numeric turns the bridge into a noise generator. Each pattern targets a string class that
# is naturally rare AND identifying: a street address, a booking/order ref, a long tracking id, an
# email. The DF gate is the backstop — anything common is refused even if a pattern extracts it.
_BRIDGE_PATTERNS = (
    # a street address: a hyphenated or long name followed by a house number ("Erika-Mustermann-Weg 10",
    # "Rue-de-l-Exemple 12"): the shape, in any language
    re.compile(r"\b[^\W\d_]+(?:-[^\W\d_]+)+\.?\s*\d{1,4}[a-z]?\b|\b[^\W\d_]{6,}\.?\s+\d{1,4}[a-z]?\b(?=\s*(?:,|$|\n))"),
    re.compile(r"\b(?=[A-Z0-9]{6,10}\b)(?=[^\s]*[A-Z])[A-Z0-9]{6,10}\b"),  # PNR / order ref
    re.compile(r"\b\d{9,}\b"),                                              # tracking / booking id
    re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b"),                            # email
)


def extract_bridge_literals(text: str, limit: int = 5) -> list[str]:
    """Pull candidate join keys (rare, identifying literals) out of a block of raw notes."""
    seen: list[str] = []
    for pat in _BRIDGE_PATTERNS:
        for m in pat.finditer(text or ""):
            lit = m.group(0).strip()
            if lit and lit.casefold() not in {s.casefold() for s in seen}:
                seen.append(lit)
                if len(seen) >= limit:
                    return seen
    return seen


def _literal_variants(literal: str) -> list[str]:
    """Every surface form a literal plausibly takes across sources.

    Load-bearing and easy to get wrong: the anchor address is written
    `Erika-Mustermann-Weg 10` in an email signature but `Erika-Mustermann-Weg+10` inside a Maps URL
    (query encoding turns spaces into '+', and 'ö' into '%C3%B6'). Searching only the literal form
    collapses a real DF=2 bridge to DF=1 — i.e. silently loses the join. So we search the literal,
    its percent-decoded form, and the '+'/'%20' space encodings, then union the hits.
    """
    forms = [literal]
    try:
        forms.append(unquote(literal))
    except Exception:
        pass
    for base_form in list(forms):
        if " " in base_form:
            forms.append(base_form.replace(" ", "+"))
            forms.append(base_form.replace(" ", "%20"))
    return list(dict.fromkeys(f for f in forms if f.strip()))


def bridge(vault_dir: str, literal: str, df_gate: int = _DF_GATE, per_file: int = 3) -> str:
    """Find the sources joined by a RARE literal — the cross-source bridge.

    The insight this implements: the join key between two threads is NOT a shared entity, a shared
    timestamp, or a curated label. It is a rare string already present verbatim in the raw text that
    per-episode extraction dropped. Document frequency separates bridges from hubs by 3-4 orders of
    magnitude — measured on this vault: DF('Erika-Mustermann-Weg')=2 (and those two files are exactly
    the two sides that need connecting), DF('QZX4PLM7R')=1, versus DF(the owner's first name) in the thousands.

    A literal above `df_gate` is refused: it is a hub and carries no join information.
    Requires no declared projects, no schema, no LLM — and works retroactively over all history.
    """
    literal = (literal or "").strip()
    if not literal:
        return "(bridge: empty literal)"
    base = Path(vault_dir).resolve()
    if not base.is_dir():
        return "(bridge: vault unavailable)"
    terms = _literal_variants(literal)

    by_file: dict[str, list] = {}
    for path, lineno, text in _grep_matches(base, terms, _TIMEOUT):
        by_file.setdefault(path, []).append((lineno, text))
    df = len(by_file)

    if df == 0:
        return f"BRIDGE: '{literal}' appears in no note (DF=0) — not a join key."
    if df > df_gate:
        return (f"BRIDGE: '{literal}' is a HUB (DF={df} files > gate {df_gate}) — carries no join "
                f"information. Use vault_search instead.")

    lowered = [t.casefold() for t in terms]
    out = [f"BRIDGE: {df} source(s) share the rare literal '{literal}' (DF={df}) — they are linked by it:"]
    for path, lines in sorted(by_file.items()):
        try:
            rel = str(Path(path).resolve().relative_to(base))
        except (ValueError, OSError):
            rel = path
        dates = sorted({d for _ln, tx in lines for d in _ISO_DATE.findall(tx)})
        datestr = f" · latest {dates[-1]}" if dates else ""
        out.append(f"▸ {rel}{datestr}")
        for lineno, text in lines[:per_file]:
            snippet = _clean_snippet(text, lowered).strip()
            if len(snippet) > _SNIPPET_MAX:
                snippet = snippet[:_SNIPPET_MAX] + "…"
            out.append(f"    {lineno}: {snippet}")
    return "\n".join(out)


def auto_bridges(vault_dir: str, raw_block: str, max_calls: int = 5) -> str:
    """Extract candidate literals from a raw-notes block and return only the ones that BRIDGE.

    Hubs and misses are dropped silently, so this is additive noise-free: it either surfaces a real
    cross-source link or contributes nothing.
    """
    hits = []
    for lit in extract_bridge_literals(raw_block, limit=max_calls):
        block = bridge(vault_dir, lit)
        if block.startswith("BRIDGE:") and " share the rare literal " in block:
            hits.append(block)
    return "\n\n".join(hits)


def _norm(s: str) -> str:
    """Casefold and keep only alphanumerics (Unicode-aware), so punctuation and
    whitespace differences don't matter: '+49 3011 22-33444' and a signature
    '+49 3011 - 22 33 444' both reduce to the same digit run."""
    return "".join(ch for ch in s.casefold() if ch.isalnum())


def ground_check(vault_dir: str, claims: list[str], timeout: int = 15) -> str:
    """Verify each atomic specific literally exists in a vault note (normalized match).

    Pass the exact specifics the answer will state — a phone, email, street address,
    building/room, appointment date/time, price. Each is normalized (punctuation and
    spacing removed) and checked as a substring of each note's normalized content, so
    formatting differences don't cause false negatives. A claim not found anywhere is
    CONFABULATED and must be dropped. Fails safe: if the scan can't confirm within the
    deadline, the claim is reported UNSUPPORTED (drop it) rather than assumed true.
    """
    claims = [c for c in (claims or []) if c and c.strip()]
    if not claims:
        return "(no claims to check)"
    base = Path(vault_dir).resolve()
    if not base.is_dir():
        return "(vault unavailable — treat all specifics as UNVERIFIED)"
    norm_claims = [(_norm(c), c) for c in claims]
    found: dict[str, str | None] = {orig: None for _n, orig in norm_claims}
    deadline = time.monotonic() + timeout
    for path in base.rglob("*.md"):
        if all(found[o] for _n, o in norm_claims):
            break
        if time.monotonic() > deadline:
            break
        try:
            ncontent = _norm(read(path))
        except OSError:
            continue
        for ncl, orig in norm_claims:
            if found[orig] is None and ncl and ncl in ncontent:
                try:
                    found[orig] = str(path.resolve().relative_to(base))
                except (ValueError, OSError):
                    found[orig] = str(path)
    out = []
    for _n, orig in norm_claims:
        src = found[orig]
        if src:
            out.append(f"✓ SUPPORTED — «{orig}»  (in {src})")
        else:
            out.append(f"✗ UNSUPPORTED — «{orig}»  (no note contains this — DROP it, don't state it)")
    return "\n".join(out)


def vault_dir() -> str:
    return os.environ.get("VAULT_DIR", "/vault")
