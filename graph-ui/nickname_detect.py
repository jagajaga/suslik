# SPDX-License-Identifier: AGPL-3.0-only
"""Nickname detection: mine a DM transcript for how the OWNER addresses / refers to one person.

WHY this exists (and why the old comma-vocative pipeline failed): a chat with an (invented) «Kirill Vetrov»
addresses the person as «Кирилл», «Кирыч», «Кирюня», «Кирилл Отчествович» — but the
diminutives appear ONCE each and never in `Name,`-comma position, so a comma-vocative regex never saw
them; meanwhile that regex captured every sentence-opening filler word (нет, хорошо, спасибо…), and
with no context the LLM, handed a bare noisy token list, just echoed the person's own name back.

This module fixes that with three ideas:
  1. HIGH-RECALL candidates from TWO independent sources, both scripts (Cyrillic + Latin):
       (a) address-position capitalized tokens — start-of-message / after .!?… / before a comma,
       (b) morphological variants of the person's NAME ROOT (transliteration-aware), anywhere.
     (a) catches non-root nicknames in address position (Донат → «Донч»); (b) catches root-based
     nicknames mid-sentence that aren't in address position (Кирилл → «Кирыч», «Кирюня»).
  2. CONTEXT for the judge: every candidate is shown to the LLM WITH a real example sentence, so it
     keeps genuine diminutives and rejects place / country / band names (Кирово-Пример, Киргизия,
     Кирпичики), other people's names & patronymics (Иван Кириллович), and filler.
  3. CROSS-SCRIPT self-filter: the owner's own name forms (a diminutive, its Latin spelling, the full name …) are removed in
     any script via transliteration (anyascii), and the person's own exact same-script name is not re-suggested.

No word lists (the owner's rule): filler is what this chat itself writes in lower case
(corpus_common_words), and what the owner calls many people across his chats (`generic`, counted by
app.generic_forms); media placeholders are the lines the chat repeats (placeholder_lines), a greeting
is a position (_CLOSING_NAME_RE), case forms are a length rule (same_word).

Standard library (urllib) plus anyascii for transliteration. The transcript text never leaves the box except the small evidence block (a few
dozen candidate words, each with one short example sentence) sent to the LLM.

CLI (host-testable, no graph needed):
    python3 nickname_detect.py <vault_chat_folder> "<Canonical Name>" [--alias X --alias Y] [--json]
"""
from __future__ import annotations

import glob
import json
import os
import re
import sys
import urllib.request
from collections import Counter

from anyascii import anyascii

# ── one script for comparing names: Unicode transliteration (anyascii), no table of our own ───────
def latin(s: str) -> str:
    """The name in Latin letters, lowercased (Кирилл -> kirill; Latin input stays as it is). Lines up
    name roots and the owner's own name forms across scripts."""
    return anyascii(s or "").lower()


def _skeleton(tok: str) -> str:
    """Script-neutral comparison key: Latin letters only, doubled letters collapsed."""
    t = re.sub(r"[^a-z]", "", latin(tok))
    return re.sub(r"(.)\1+", r"\1", t)


# ── candidate sources ───────────────────────────────────────────────────────────────────────────
_WORD = r"[А-ЯЁ][А-Яа-яёЁ]+|[A-Z][a-z]+"
# High-PRECISION address signals (a broad "any sentence-opener" source floods the pool with thousands
# of openers + other-people mentions and buries rare real nicknames like «Донч», so we DON'T use it):
_VOCATIVE_RE = re.compile(rf"\b({_WORD})\s*[,!?…]")                  # «Донч,» / «Донч!» — direct address
# «привет Донч», «спасибо тебе Кирилл», «hey Kirill!»: a short sentence (one or two words before it) that
# ends in a name-like word: where a call-out goes, whatever the greeting's language
_CLOSING_NAME_RE = re.compile(rf"^(?:[^\W\d_]+\s+){{1,2}}({_WORD})\s*[!?.…)]*$")
_ANYWORD_RE = re.compile(rf"\b({_WORD})\b")
_STRIP_EDGES = re.compile(r"^[^\wА-Яа-яёЁ]+|[^\wА-Яа-яёЁ]+$")        # trim emoji/brackets around a callout
_SCORE_STANDALONE, _SCORE_ADDRESS, _SCORE_ROOT = 3, 2, 1            # signal strength weights
# A capitalized one-word message or sentence-opener is mostly common-word filler (Надо, Можно,
# Готово, Лол…), and frequency can never rank a rare real nickname above it. The clean
# discriminator: a NICKNAME is not a dictionary word, so it almost never appears LOWERCASE mid-sentence,
# while filler does constantly. We drop any candidate whose lowercase corpus count clears this bar.
_LOWERCASE_WORD_MIN = 5
_LOWER_WORD_RE = re.compile(r"\b([а-яё][а-яёa-z-]*|[a-z][a-z-]*)\b")  # tokens that START lowercase


def corpus_common_words(messages: list[tuple[str, str]]) -> set[str]:
    """Lowercased words that occur >= _LOWERCASE_WORD_MIN times in LOWERCASE position across the whole
    chat (both speakers) — i.e. genuine vocabulary. Used to strip filler from the candidate pool."""
    low: Counter = Counter()
    for _, body in messages:
        for w in _LOWER_WORD_RE.findall(body):
            low[w] += 1
    return {w for w, c in low.items() if c >= _LOWERCASE_WORD_MIN}
# Lines the vault writes in place of media («🖼 Photo», «🩷 Sticker _(missing)_»): not the owner's words.
# Known by their shape in the data, not by their wording: a line that recurs this often in one chat
# and does not start with a letter is a placeholder.
_PLACEHOLDER_MIN = 10


def placeholder_lines(messages: list[tuple[str, str]]) -> set[str]:
    """The chat's repeated non-letter-initial lines (media placeholders and the like)."""
    count: Counter = Counter()
    for _, body in messages:
        count.update(ln.strip() for ln in body.splitlines() if ln.strip())
    return {ln for ln, c in count.items() if c >= _PLACEHOLDER_MIN and not ln[:1].isalpha()}


def parse_folder(files: list[str], header_re: re.Pattern) -> list[tuple[str, str]]:
    """(sender, body) tuples from chat markdown. Tracks the current sender from each `**… · SENDER**`
    header; body = the non-empty, non-'#' lines that follow it."""
    msgs: list[tuple[str, str]] = []
    for fp in files:
        try:
            with open(fp, encoding="utf-8", errors="ignore") as f:
                lines = f.read().splitlines()
        except OSError:
            continue
        sender, buf = None, []
        for line in lines:
            s = line.strip()
            h = header_re.match(s)
            if h:
                if sender is not None and buf:
                    msgs.append((sender, "\n".join(buf)))
                sender, buf = h.group(1).strip(), []
                continue
            if sender is None or not s or s.startswith("#"):
                continue
            buf.append(s)
        if sender is not None and buf:
            msgs.append((sender, "\n".join(buf)))
    return msgs


def name_roots(canonical: str, aliases: list[str]) -> set[str]:
    """Lowercase name-root prefixes (>=3 chars) for the person's name tokens, in BOTH scripts, used to
    catch root-based diminutives anywhere (Кирилл→кир→Кирыч/Кирюня). Includes alias tokens too."""
    roots: set[str] = set()
    for name in [canonical, *aliases]:
        for tok in re.findall(r"[А-Яа-яёЁA-Za-z]{3,}", name or ""):
            for form in {tok.lower(), latin(tok)}:
                if len(form) >= 3:
                    roots.add(form[:3])
    return roots


def _matches_root(tok: str, roots: set[str]) -> bool:
    low, lat = tok.lower(), latin(tok)
    return any(low.startswith(r) or lat.startswith(r) for r in roots)


def _example_rank(ex: str, tok: str) -> float:
    """How well an example demonstrates that `tok` is a direct address (higher = better). Vocative
    «Tim,»/«Tim!» ranks top; any multi-word context next; a bare standalone token last. Shorter wins
    ties (negative length), so we keep a tight but informative quote."""
    if not ex:
        return -1.0
    base = 0.0
    if re.search(rf"\b{re.escape(tok)}\s*[,!?…]", ex):
        base = 2.0
    elif " " in ex.strip():
        base = 1.0
    return base - len(ex) / 1000.0


def address_forms(owner_msgs: list[str]) -> set[str]:
    """The lowercased forms the owner calls someone by in these messages: a one-word message, a word
    before a comma or «!», the last word of a short greeting. What gather_candidates looks for, without
    the name roots: used to count in how many chats a form is said (generic_forms in app.py)."""
    out: set[str] = set()
    for body in owner_msgs:
        core = _STRIP_EDGES.sub("", body.strip())
        if re.fullmatch(_WORD, core):
            out.add(core.lower())
        for sent in re.split(r"(?<=[.!?…])\s+|\n+", body):
            out.update(m.group(1).lower() for m in _VOCATIVE_RE.finditer(sent))
            m = _CLOSING_NAME_RE.match(sent.strip())
            if m:
                out.add(m.group(1).lower())
    return out


def gather_candidates(owner_msgs: list[str], roots: set[str], common: set[str],
                      generic=frozenset()) -> dict[str, dict]:
    """form -> {score, count, example}. A token is a candidate via any of: a STANDALONE one-word
    call-out (whole message is a single name-like token — strongest signal in a DM), a comma/«!?»
    VOCATIVE, a GREETING-lead, or a NAME-ROOT match anywhere. `score` weights these so rare real
    nicknames outrank the flood of openers; common dictionary words (`common`) and obvious filler are
    dropped up front. Each form keeps its shortest informative example sentence for the LLM to judge."""
    cand: dict[str, dict] = {}

    def add(tok: str, score: int, sentence: str):
        low = tok.lower()
        if low in common:                               # a real dictionary word, not a name
            return
        spread = generic.get(low, 1) if hasattr(generic, "get") else (2 if low in generic else 1)
        if spread > 1 and not _matches_root(tok, roots):
            score = score / spread                      # said to many people: weaker evidence it is THIS one's
        rec = cand.setdefault(tok, {"score": 0, "count": 0, "addr": "", "ctx": "", "spread": spread})
        rec["score"] += score
        rec["count"] += 1
        ex = sentence.strip()[:160]
        if not ex:
            return
        # Keep TWO diverse examples so the judge sees how the form is really used: `addr` = the best
        # proof of direct address (vocative «Донч,» — shows a name-unlike form truly addresses them);
        # `ctx` = the longest/most-contextful usage (reveals a THIRD party discussed in 3rd person —
        # «пошли это Тимуру», «у Тимура» — which a cherry-picked address example would hide).
        if _example_rank(ex, tok) > _example_rank(rec["addr"], tok):
            rec["addr"] = ex
        if len(ex) > len(rec["ctx"]):
            rec["ctx"] = ex

    for body in owner_msgs:
        core = _STRIP_EDGES.sub("", body.strip())
        if re.fullmatch(_WORD, core):                  # whole message is one name-like word
            add(core, _SCORE_STANDALONE, body)
        sentences = re.split(r"(?<=[.!?…])\s+|\n+", body)
        root_hits = {m.group(1) for m in _ANYWORD_RE.finditer(body) if _matches_root(m.group(1), roots)}
        for sent in sentences:
            for m in _VOCATIVE_RE.finditer(sent):
                add(m.group(1), _SCORE_ADDRESS, sent)
            m = _CLOSING_NAME_RE.match(sent.strip())
            if m:
                add(m.group(1), _SCORE_ADDRESS, sent)
            for tok in root_hits:
                if tok in sent:
                    add(tok, _SCORE_ROOT, sent)
    return cand


def build_evidence(cand: dict[str, dict], roots: set[str], max_forms: int, char_budget: int) -> tuple[str, int]:
    """Evidence block for the LLM: `form — "example"` lines. Take the top forms by address-signal
    SCORE, then UNION in the root-matching forms (so root diminutives like «Кирыч» can't be crowded
    out by high-score vocatives, and high-score callouts like «Донч» can't be crowded out by roots)."""
    items = list(cand.items())
    by_score = sorted(items, key=lambda kv: (-kv[1]["score"], -kv[1]["count"]))
    chosen = list(by_score[:max_forms])
    have = {f for f, _ in chosen}
    roots_forms = sorted((kv for kv in items if _matches_root(kv[0], roots)),
                         key=lambda kv: -kv[1]["count"])
    for kv in roots_forms[:25]:
        if kv[0] not in have:
            chosen.append(kv); have.add(kv[0])
    lines, used = [], 0
    for form, rec in chosen:
        exs = [e for e in (rec.get("addr"), rec.get("ctx")) if e]
        seen_ex, uniq = set(), []
        for e in exs:
            if e not in seen_ex:
                seen_ex.add(e); uniq.append(e)
        quoted = " | ".join(f'"{e}"' for e in uniq)
        line = f"{form} — {quoted}" if quoted else form
        if rec.get("spread", 1) > 1 and not _matches_root(form, roots):
            line = f"{form} [said to {rec['spread']} people] — {quoted}" if quoted else f"{form} [said to {rec['spread']} people]"
        if used + len(line) > char_budget:
            break
        lines.append(line)
        used += len(line)
    return "\n".join(lines), len(lines)


_PROMPT = """A PRIVATE 1:1 Telegram chat between the owner and ONE other person named "{canonical}".
Below are words the OWNER used, each with a real example. Identify which are names the owner uses for
the OTHER PERSON ({first}) themselves — their name, nicknames, diminutives, or playful/affectionate forms.

Crucial: because this is a 1:1 chat, a word the owner uses to DIRECTLY ADDRESS the other person — as a
standalone one-word message, right before a comma («Донч, ...»), or after a greeting — is almost always
a nickname for THEM, EVEN IF it looks nothing like their given name. Playful distortions are common and
expected (e.g. «Донат» → «Дон» / «Донч» / «Дончик»). Include those.

EXCLUDE: place / city / country / street names, band / song / brand names, and ordinary
filler/interjections. ALSO EXCLUDE OTHER PEOPLE the owner merely TALKS ABOUT — a name used mainly in
the THIRD PERSON or in oblique/declined cases (as an object or possessive: «tell Тимур», «Тимур's»,
«with Тимуром», «create a chat with X and Y») is a different person being discussed, NOT the partner —
even if one example looks like address. Judge by the WHOLE evidence for each form, not the rosiest line.
When several entries are inflected forms of the SAME name, return the base (nominative) form once; keep
genuinely distinct nicknames separate.

A form tagged [said to N people] is one the owner also uses in N of his chats with different people:
a generic greeting, interjection or term of address unless the examples show it is a name or nickname
of THIS person (a given name like «Ваня» can be both).

Candidates (form — one or more real examples of how the owner used it):
{evidence}

Respond with ONLY a JSON object: {{"nicknames": ["...", ...]}}  (empty list if none qualify)."""


def ai_extract(evidence: str, canonical: str, *, model: str, url: str, key: str, timeout: int) -> list[str]:
    first = (canonical.split() or [canonical])[0]
    prompt = _PROMPT.format(canonical=canonical, first=first, evidence=evidence)
    payload = json.dumps({
        "model": model, "max_tokens": 400,
        "messages": [{"role": "user", "content": prompt}],
    }).encode("utf-8")
    req = urllib.request.Request(url, data=payload, method="POST", headers={
        "content-type": "application/json", "x-api-key": key, "anthropic-version": "2023-06-01",
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    text = "".join(b.get("text", "") for b in (data.get("content") or []) if b.get("type") == "text")
    m = re.search(r"\{.*\}", text, re.S)
    obj = json.loads(m.group(0)) if m else {}
    out = obj.get("nicknames", []) if isinstance(obj, dict) else []
    return [str(x).strip() for x in out if str(x).strip()]


_VERIFY_PROMPT = """VERIFY proposed nicknames for a person named "{canonical}" in a PRIVATE 1:1 chat.
Each proposed form comes with TAGS and real example(s) of how the owner used it:
  [name-derived] = the form is built from this person's OWN name/surname root.
  [address]      = the owner used it to DIRECTLY address someone (standalone message, or before a comma).

These are SUGGESTIONS the user will pick from, so prefer KEEPING — only drop what you are CONFIDENT is wrong.
Decide KEEP or DROP per form:
- KEEP a [name-derived] form — it is this person's own name/diminutive — EVEN when it appears in a joking
  full name (e.g. «Катя Ивановна Петрова»), a possessive («у Кати»), or any inflected case; the owner is
  just playfully inflecting the partner's OWN name. DROP a [name-derived] form ONLY if it is actually a
  real PLACE / city / country / ETHNONYM / street or a BAND / brand / song that merely starts with the
  same letters (e.g. Киргизского = Kyrgyz, Кирово-Пример = a village, Кирпичики = a band).
- KEEP an [address] form even if it looks NOTHING like the name (playful distortions are normal).
- DROP a form ONLY when confident it is: a DIFFERENT real person (a distinct name the owner discusses in
  the third person, NOT name-derived), a place / brand / ethnonym, a filler word, or a generic term of
  address anyone could be called (the words for dude, bro, friend, darling in any language) rather than
  a name or nickname of THIS person.
- When in doubt, KEEP.

Proposed forms:
{evidence}

Respond with ONLY JSON: {{"keep": ["...", ...]}} — the exact spellings to keep (may be empty)."""


def ai_verify(forms: list[str], cand: dict[str, dict], roots: set[str], canonical: str, *, model: str,
              url: str, key: str, timeout: int) -> list[str]:
    """Adversarial second pass: re-judge each pass-1 form against its evidence + two deterministic flags
    ([name-derived] root match, [address] vocative/standalone). Name-derived forms are kept unless the
    judge recognizes a real place/brand/ethnonym; name-unlike forms need real address evidence. This
    keeps subtle diminutives (Ёжик, Кирыч) while dropping stable false positives (Петров, Киргизского)."""
    if not forms:
        return []
    lines = []
    for f in forms:
        rec = cand.get(f, {})
        exs = list(dict.fromkeys(e for e in (rec.get("addr"), rec.get("ctx")) if e))
        tags = []
        if _matches_root(f, roots):
            tags.append("[name-derived]")
        if any(_example_rank(e, f) >= 2 for e in exs) or any(e.strip() == f for e in exs):
            tags.append("[address]")
        tagstr = (" ".join(tags) + " ") if tags else ""
        quoted = " | ".join(f'"{e}"' for e in exs)
        lines.append(f"{f} {tagstr}— {quoted}" if quoted else f"{f} {tagstr}")
    first = (canonical.split() or [canonical])[0]
    prompt = _VERIFY_PROMPT.format(canonical=canonical, first=first, evidence="\n".join(lines))
    payload = json.dumps({
        "model": model, "max_tokens": 400,
        "messages": [{"role": "user", "content": prompt}],
    }).encode("utf-8")
    req = urllib.request.Request(url, data=payload, method="POST", headers={
        "content-type": "application/json", "x-api-key": key, "anthropic-version": "2023-06-01",
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    text = "".join(b.get("text", "") for b in (data.get("content") or []) if b.get("type") == "text")
    m = re.search(r"\{.*\}", text, re.S)
    obj = json.loads(m.group(0)) if m else {}
    keep = {str(x).strip().lower() for x in obj.get("keep", [])} if isinstance(obj, dict) else set()
    return [f for f in forms if f.strip().lower() in keep]   # preserve pass-1 order/spelling


def _common_prefix(a: str, b: str) -> int:
    n = 0
    for x, y in zip(a, b):
        if x != y:
            break
        n += 1
    return n


def same_word(a: str, b: str) -> bool:
    """Two forms of one word in another grammatical case («Федя», «Феди», «Федю»; «Кирилла», «Кирилл»):
    they differ only in their last letter, or, sharing four letters or more, in their last two. No
    table of endings: the same length rule for every language. «Федя» and «Федор» stay apart."""
    a, b = a.lower(), b.lower()
    if a == b:
        return True
    lcp = _common_prefix(a, b)
    tail = max(len(a), len(b)) - lcp
    return lcp >= 3 and (tail <= 1 or (lcp >= 4 and tail <= 2))


def collapse_inflections(forms: list[str], cand: dict[str, dict]) -> list[str]:
    """Collapse grammatical-case variants of the SAME nickname to one form, so «Федя, Феди, Феде, Федю»
    becomes just «Федя» (same_word). The form kept is the one the owner used most, then the shortest.
    Order by first appearance."""
    groups: list[list[str]] = []
    for f in forms:
        for g in groups:
            if any(same_word(f, x) for x in g):
                g.append(f)
                break
        else:
            groups.append([f])
    out = []
    for g in groups:
        out.append(min(g, key=lambda f: (-cand.get(f, {}).get("count", 0), len(f))))
    return out


def post_filter(raw: list[str], canonical: str, aliases: list[str], self_forms: set[str]) -> list[str]:
    """Drop the owner's own name forms (cross-script via skeleton), the person's exact same-script name
    tokens (don't re-suggest «Kirill» for «Kirill Vetrov» — but DO keep cross-script «Кирилл»), existing
    aliases, and generic address words. Lowercase-dedupe; preserve the model's display casing."""
    self_skeletons = {_skeleton(s) for s in self_forms if s}
    same_script_drop = {canonical.strip().lower()}
    same_script_drop |= {t.lower() for t in re.findall(r"[А-Яа-яёЁA-Za-z]{2,}", canonical)}
    same_script_drop |= {a.strip().lower() for a in aliases}
    same_script_drop.discard("")
    seen, out = set(), []
    for word in raw:
        lo = word.strip().lower()
        if not lo or lo in seen or lo in same_script_drop:
            continue
        if _skeleton(word) in self_skeletons:          # owner's own name in any script
            continue
        seen.add(lo)
        out.append(word.strip())
    return out


def detect(messages: list[tuple[str, str]], canonical: str, aliases: list[str], self_forms: set[str],
           self_name: str, *, model: str, api_url: str, api_key: str, timeout: int = 60,
           max_forms: int = 90, char_budget: int = 9000, generic: set[str] = frozenset()) -> dict:
    """Full pipeline over already-parsed (sender, body) messages. Owner = anyone whose name skeleton is
    a self form / self_name (robust to the partner's display name differing from the canonical)."""
    boiler = placeholder_lines(messages)
    if boiler:
        messages = [(s, "\n".join(ln for ln in b.splitlines() if ln.strip() not in boiler)) for s, b in messages]
    owner_keys = {_skeleton(self_name)} | {_skeleton(s) for s in self_forms}
    owner_msgs = [b for sender, b in messages if _skeleton(sender) in owner_keys]
    if not owner_msgs:                                  # fallback: owner = NOT the person (DM has 2 people)
        person_keys = {_skeleton(canonical)} | {_skeleton(a) for a in aliases}
        owner_msgs = [b for sender, b in messages if _skeleton(sender) not in person_keys]
    roots = name_roots(canonical, aliases)
    common = corpus_common_words(messages)
    cand = gather_candidates(owner_msgs, roots, common, generic)
    if not cand:
        return {"nicknames": [], "scanned": len(owner_msgs), "candidates": 0, "note": "no address forms found"}
    if not api_key:
        return {"nicknames": [], "scanned": len(owner_msgs), "candidates": len(cand),
                "note": "AI key not configured (ANTHROPIC_API_KEY)"}
    evidence, shown = build_evidence(cand, roots, max_forms, char_budget)
    raw = ai_extract(evidence, canonical, model=model, url=api_url, key=api_key, timeout=timeout)
    candidates_nn = post_filter(raw, canonical, aliases, self_forms)
    verified = ai_verify(candidates_nn, cand, roots, canonical, model=model, url=api_url, key=api_key, timeout=timeout)
    nicknames = collapse_inflections(verified, cand)
    return {"nicknames": nicknames, "scanned": len(owner_msgs), "candidates": len(cand), "shown": shown,
            "proposed": candidates_nn, "note": "" if nicknames else "no nicknames found"}


# ── CLI: host-testable without a graph ──────────────────────────────────────────────────────────────
def _load_key() -> str:
    if os.environ.get("ANTHROPIC_API_KEY"):
        return os.environ["ANTHROPIC_API_KEY"]
    here = os.path.dirname(os.path.abspath(__file__))
    for path in (os.path.join(here, "..", "secrets.env"), os.path.join(here, "secrets.env")):
        try:
            with open(path, encoding="utf-8") as f:
                for line in f:
                    if line.strip().startswith("ANTHROPIC_API_KEY="):
                        return line.split("=", 1)[1].strip().strip('"').strip("'")
        except OSError:
            continue
    return ""


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__)
        return 2
    folder, canonical = argv[0], argv[1]
    aliases, want_json = [], False
    i = 2
    while i < len(argv):
        if argv[i] == "--alias" and i + 1 < len(argv):
            aliases.append(argv[i + 1]); i += 2
        elif argv[i] == "--json":
            want_json = True; i += 1
        else:
            i += 1
    header_re = re.compile(r"^\*\*\d{4}-\d{2}-\d{2} \d{2}:\d{2} · (.+?)\*\*\s*$")
    files = sorted(glob.glob(os.path.join(folder, "*.md")))
    messages = parse_folder(files, header_re)
    sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config"))
    import instance_settings as settings  # noqa: E402  (docs/PACKAGING.md)
    self_name = os.environ.get("FEEDER_SELF_NAME") or settings.get("OWNER_NAME")
    self_forms = {f.lower() for f in settings.get_list("OWNER_NICKNAMES")} | {self_name.lower()}
    res = detect(messages, canonical, aliases, self_forms, self_name,
                 model=os.environ.get("INFER_MODEL", "claude-haiku-4-5-20251001"),
                 api_url="https://api.anthropic.com/v1/messages", api_key=_load_key())
    if want_json:
        print(json.dumps(res, ensure_ascii=False))
    else:
        print(f"files={len(files)} messages={len(messages)} owner_scanned={res.get('scanned')} "
              f"candidates={res.get('candidates')} shown={res.get('shown')}")
        print(f"nicknames: {res.get('nicknames')}")
        if res.get("note"):
            print(f"note: {res['note']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
