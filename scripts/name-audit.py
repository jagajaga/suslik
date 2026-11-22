#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Third-party audit: does the public tree mention anyone this installation knows?

tests/test_no_owner_literals.py knows the owner's values because they are settings. It cannot
know other people. This tool can, on a machine that has the installation's own data: it reads
every name, alias, e-mail address, phone number and numeric id from the people registry, the
roster and the contact files, and looks for them in the tree that would be published (the
tracked files minus config/publish-exclude.txt, or a directory given with --tree).

    scripts/name-audit.py                 scan the public tree of this checkout
    scripts/name-audit.py --tree DIR      scan a directory (an export)
    scripts/name-audit.py --weak          also report single given names / title words
    scripts/name-audit.py --paths         print the public tree's file list (NUL-separated)

Output never contains a matched value: each hit is `file:line: class: X***(n)` (first
character and length). Exit status 1 when a failing hit is found, 0 otherwise, 3 when no
source exists on this machine (nothing to compare with — a clone, CI).

Classes:
  phrase   every word of a name or chat title of two or more words, on one line   strong
  email    an address from the registry or the contacts                           strong
  number   a phone number (compared on its last 10 digits) or a 7+ digit id       strong
  name     one word of a person's name that is not a common given name            review
  given    one word that is also in the given-name lexicon                        weak
  title    one word of a group or chat title                                      weak

Strong hits always fail. `name` hits fail with --strict (scripts/publish-export.sh uses it):
one surname proves nothing, so each is read by a person once and then either removed from the
tree or added to the ignore list below. The test suite (tests/test_no_third_party_names.py)
enforces the strong classes only, so somebody else's installation does not fail on a
contact who shares a surname with a test fixture.

Sources (those that exist are used; NAME_AUDIT_SOURCES=path:path adds more; a .db is read as
a people registry, a .json is walked generically):
  openclaw/people-registry/people.db, graphiti-feeder/roster.json, data/aliases.json,
  data/aliases-tier2.json, data/contacts.json, data/conv-names.json,
  whatsapp-importer/data/google-contacts.json
Words to ignore on this installation (a contact called like a common word) go to
config/rules/name_audit_ignore.json — an untracked instance file: {"ignore": ["word", ...]}
(NAME_AUDIT_IGNORE names another file).
Ordinary words are ignored without it: anything written in lower case somewhere in the Python
standard library's sources counts as vocabulary, not as a name.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "config"))

DEFAULT_SOURCES = (
    "openclaw/people-registry/people.db", "graphiti-feeder/roster.json", "data/aliases.json",
    "data/aliases-tier2.json", "data/contacts.json", "data/conv-names.json",
    "whatsapp-importer/data/google-contacts.json",
)
# JSON keys whose string values are names of people / of chats.
PERSON_KEYS = {"canonical", "aliases", "label", "real_name", "diminutives", "name", "nicknames",
               "other_names", "display_name"}
TITLE_KEYS = {"title", "folder"}
# Files that list names on purpose and are reviewed by hand.
SKIP_FILES = {"openclaw/skills/people-registry/people_names.py",
              "LICENSE"}                 # the GNU AGPL text, which nobody may change
SKIP_PREFIXES = ("LICENSES/",)           # the same and other licence texts, verbatim (REUSE layout)
# The copyright holder is named on purpose in the licence files, and only there: the same
# allowance as tests/test_no_owner_literals.py (which checks that the two agree).
COPYRIGHT_FILES = ("NOTICE", "COMMERCIAL.md", "CLA.md", "REUSE.toml")
HOLDER_LINE = re.compile(r"Copyright \(C\) \d{4}(?:-\d{4})? (?P<holder>[^\W\d_][^.,;<>\n]*?)\s*[.,;]")

# The contact address NOTICE publishes (commercial licences, security reports): allowed exactly
# as NOTICE states it, and only in the files that tell people how to reach the copyright holder.
CONTACT_FILES = ("NOTICE", "COMMERCIAL.md", "SECURITY.md", "docs/SECURITY.md")
CONTACT_LINE = re.compile(r"^Contact: (?P<mail>[^\s@]+@[^\s@]+\.[^\s@()]+)", re.M)
MIN_WORD = 4
MIN_ID_DIGITS = 7
STRONG = ("phrase", "email", "number")
REVIEW = ("name",)

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
NUMBER_RE = re.compile(r"(?<![\w.])\+?\d[\d ()\-]{5,}\d(?![\w])|\d{7,}")
WORD_RE = re.compile(r"[^\W\d_]+(?:['’-][^\W\d_]+)*")
CYR_RE = re.compile(r"[а-яё]")
CYR_ENDINGS = ("", "а", "у", "е", "ы", "и", "я", "ю", "ой", "ей", "ом", "ем", "ым", "ою", "ого", "ому")


def digits(s: str) -> str:
    return re.sub(r"\D", "", s)


def norm(s: str) -> str:
    return " ".join(w.lower() for w in WORD_RE.findall(s))


class Dictionary:
    """What the installation knows, by class. Values stay in memory; nothing here prints them."""

    def __init__(self):
        self.phrases: dict[str, set] = {}     # one word -> the word tuples it belongs to
        self.words: dict[str, str] = {}       # word -> "name" | "title"
        self.emails: set = set()
        self.numbers: set = set()             # exact digit strings
        self.last10: set = set()              # phone numbers by their last ten digits
        self.sources: list = []

    def add_text(self, text, kind="name"):
        if not isinstance(text, str):
            return
        text = text.strip()
        if not text or len(text) > 80:
            return
        for m in EMAIL_RE.finditer(text):
            self.emails.add(m.group(0).lower())
        if "@" in text:
            return
        d = digits(text)
        if d and len(d) >= len(re.sub(r"\s", "", text)) - 4 and not WORD_RE.search(text):
            self.add_number(d)
            return
        n = norm(text)
        words = [w for w in n.split() if len(w) >= MIN_WORD]
        parts = tuple(dict.fromkeys(w for w in n.split() if len(w) >= 2))
        if 2 <= len(parts) <= 5 and len("".join(parts)) >= 6:
            self.phrases.setdefault(min(parts), set()).add(parts)
        for w in words:
            if self.words.get(w) != "name":
                self.words[w] = kind

    def add_number(self, d, phone=False):
        d = digits(str(d))
        if len(d) >= MIN_ID_DIGITS:
            self.numbers.add(d)
        if len(d) >= 10 and (phone or len(d) >= 11):
            self.last10.add(d[-10:])

    def size(self):
        return {"phrases": sum(map(len, self.phrases.values())), "words": len(self.words),
                "emails": len(self.emails), "numbers": len(self.numbers | self.last10)}


def _walk_json(d: Dictionary, node, key=None, group=False):
    if isinstance(node, dict):
        is_group = group or bool(node.get("is_group"))
        for k, v in node.items():
            if isinstance(k, str):
                if "@" in k:
                    d.add_text(k)
                elif digits(k) == k.lstrip("+-") and len(digits(k)) >= MIN_ID_DIGITS:
                    d.add_number(k)
                    if isinstance(v, str):          # digits -> display name
                        d.add_text(v)
            _walk_json(d, v, k, is_group)
    elif isinstance(node, list):
        for v in node:
            _walk_json(d, v, key, group)
    elif isinstance(node, (str, int)) and not isinstance(node, bool):
        if key in PERSON_KEYS:
            d.add_text(str(node), "title" if group else "name")
        elif key in TITLE_KEYS:
            d.add_text(str(node), "title")
        elif key in ("emails", "phones", "group_id", "partner_id"):
            if key == "emails":
                d.add_text(str(node))
            else:
                d.add_number(node, phone=key == "phones")


def _read_registry(d: Dictionary, path: Path):
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        owner = {r[0] for r in con.execute("select id from person where is_owner=1")}
        for pid, name in con.execute("select id, display_name from person"):
            if pid not in owner:
                d.add_text(name)
        for pid, text in con.execute("select person_id, text from alias"):
            if pid not in owner:
                d.add_text(text)
        for kind, value, pid in con.execute("select kind, value, person_id from identifier"):
            if pid in owner:
                continue
            if kind == "email":
                d.add_text(value)
            elif kind in ("phone", "tg"):
                d.add_number(value, phone=kind == "phone")
    finally:
        con.close()


def load_dictionary(root: Path = ROOT, extra=()) -> Dictionary:
    d = Dictionary()
    paths = [root / p for p in DEFAULT_SOURCES] + [Path(p) for p in extra if p]
    paths += [Path(p) for p in os.environ.get("NAME_AUDIT_SOURCES", "").split(":") if p]
    for p in paths:
        if not p.is_file():
            continue
        try:
            if p.suffix == ".db":
                _read_registry(d, p)
            else:
                _walk_json(d, json.loads(p.read_text(encoding="utf-8")))
        except (sqlite3.Error, ValueError, OSError):
            continue
        d.sources.append(str(p))
    return d


def lexicon(root: Path = ROOT) -> set:
    """Every word of the given-name lexicon, lower-cased: a hit on one of these is weak."""
    path = root / "openclaw/skills/people-registry/people_names.py"
    if not path.is_file():
        return set()
    return {w.lower() for w in WORD_RE.findall(path.read_text(encoding="utf-8"))}


def publishable(root: Path = ROOT) -> set:
    """Words and numbers of the invented identities that ship with the code."""
    out = set()
    for rel in ("config/instance.example.env", "tests/fixtures/instance.env"):
        p = root / rel
        if p.is_file():
            text = p.read_text(encoding="utf-8")
            out |= {w.lower() for w in WORD_RE.findall(text)} | set(re.findall(r"\d{7,}", text))
            out |= {m.group(0).lower() for m in EMAIL_RE.finditer(text)}
    return out


def common_words() -> set:
    """A vocabulary of ordinary words: everything written in lower case in the Python standard
    library's sources. A contact saved as "Support" or "Docker" must not flag every file."""
    import sysconfig
    out, rx = set(), re.compile(r"(?<![A-Za-z])[a-z]{%d,}(?![A-Za-z])" % MIN_WORD)
    lib = Path(sysconfig.get_paths()["stdlib"])
    for p in lib.rglob("*.py"):
        if "site-packages" in p.parts or "dist-packages" in p.parts:
            continue
        try:
            out.update(rx.findall(p.read_text(encoding="utf-8", errors="ignore")))
        except OSError:
            continue
    return out


def ignore_list(root: Path = ROOT) -> set:
    p = Path(os.environ.get("NAME_AUDIT_IGNORE") or root / "config" / "rules" / "name_audit_ignore.json")
    if not p.is_file():
        return set()
    return {str(w).lower() for w in json.loads(p.read_text(encoding="utf-8")).get("ignore", [])}


def mask(s: str) -> str:
    return f"{s[:1]}***({len(s)})"


class Scanner:
    def __init__(self, d: Dictionary, given=(), skip=()):
        self.d, self.given, self.skip = d, set(given), set(skip)

    def _word_class(self, w):
        """Class of a single word, trying Russian case endings on Cyrillic words."""
        if w in self.skip:
            return None
        if w in self.given:
            return "given" if w in self.d.words else None
        cands = [w]
        if CYR_RE.search(w) and len(w) >= 5:
            for end in CYR_ENDINGS[1:]:
                if w.endswith(end) and len(w) - len(end) >= 4:
                    stem = w[: len(w) - len(end)]
                    cands += [stem, stem + "а", stem + "я", stem + "й", stem + "ь"]
        if any(c in self.skip for c in cands):      # an inflected form of an ordinary word
            return None
        for c in cands:
            kind = self.d.words.get(c)
            if kind:
                if kind == "title":
                    return "title"
                return "given" if c in self.given else "name"
        return None

    def scan_line(self, line: str) -> list:
        """[(class, matched text)] for one line."""
        hits, d = [], self.d
        for m in EMAIL_RE.finditer(line):
            if m.group(0).lower() in d.emails and m.group(0).lower() not in self.skip:
                hits.append(("email", m.group(0)))
        for m in NUMBER_RE.finditer(line):
            g = digits(m.group(0))
            if g in self.skip:
                continue
            if g in d.numbers or (len(g) >= 10 and g[-10:] in d.last10):
                hits.append(("number", m.group(0)))
        found = [(m.group(0), m.group(0).lower()) for m in WORD_RE.finditer(line)]
        low = [w for _, w in found]
        covered, present = set(), set(low)
        for w in sorted(present):
            for ph in d.phrases.get(w, ()):       # all words of one alias on this line, any order
                if present.issuperset(ph) and not all(x in self.skip or x in self.given for x in ph):
                    hits.append(("phrase", " ".join(ph)))
                    covered.update(i for i, x in enumerate(low) if x in ph)
        for i, (orig, w) in enumerate(found):
            if i in covered or len(w) < MIN_WORD:
                continue
            kind = self._word_class(w)
            if kind:
                hits.append((kind, orig))
        return hits

    def scan_text(self, text: str) -> list:
        return [(n, kind, found) for n, line in enumerate(text.splitlines(), 1)
                for kind, found in self.scan_line(line)]


# ── the public tree ──────────────────────────────────────────────────────────────────────
def keep_paths(rules_text: str, paths) -> list:
    """Apply config/publish-exclude.txt: -PATH leaves out, +PATH keeps after all."""
    rules = [l.strip() for l in rules_text.splitlines() if l.strip() and not l.startswith("#")]
    minus = [r[1:] for r in rules if r.startswith("-")]
    plus = [r[1:] for r in rules if r.startswith("+")]
    hit = lambda path, rule: path == rule or (rule.endswith("/") and path.startswith(rule))
    return [p for p in paths
            if p and (any(hit(p, r) for r in plus) or not any(hit(p, r) for r in minus))]


def public_paths(root: Path = ROOT) -> list:
    r = subprocess.run(["git", "ls-files", "-z"], cwd=root, capture_output=True, text=True, check=True)
    rules = (root / "config" / "publish-exclude.txt").read_text(encoding="utf-8")
    return keep_paths(rules, r.stdout.split("\0"))


def tree_paths(tree: Path) -> list:
    out = []
    for dirpath, dirs, files in os.walk(tree):
        dirs[:] = [x for x in dirs if x != ".git"]
        out += [os.path.relpath(os.path.join(dirpath, f), tree) for f in files]
    return sorted(out)


def copyright_holder(base: Path) -> str:
    p = Path(base) / "NOTICE"
    m = HOLDER_LINE.search(p.read_text(encoding="utf-8")) if p.is_file() else None
    return m.group("holder").strip() if m else ""


def scan_tree(base: Path, paths, scanner: Scanner) -> list:
    """[(path, line, class, matched)] over the given files of `base`."""
    out, holder = [], copyright_holder(base)
    m = CONTACT_LINE.search((Path(base) / "NOTICE").read_text(encoding="utf-8")) if (Path(base) / "NOTICE").is_file() else None
    contact = m.group("mail") if m else ""
    for rel in paths:
        if rel in SKIP_FILES or rel.startswith(SKIP_PREFIXES):
            continue
        p = base / rel
        try:
            text = os.readlink(p) if p.is_symlink() else p.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        if holder and rel in COPYRIGHT_FILES:
            text = text.replace(holder, " " * len(holder))
        if contact and rel in CONTACT_FILES:
            text = text.replace(contact, " " * len(contact))
        out += [(rel, n, kind, found) for n, kind, found in scanner.scan_text(text)]
        out += [(rel, 0, kind, found) for kind, found in scanner.scan_line(rel.replace("/", " / "))]
    return out


def make_scanner(root: Path = ROOT, d: Dictionary | None = None) -> Scanner:
    d = d or load_dictionary(root)
    return Scanner(d, given=lexicon(root), skip=publishable(root) | ignore_list(root) | common_words())


def main(argv) -> int:
    weak, strict = "--weak" in argv, "--strict" in argv
    if "--paths" in argv:
        sys.stdout.write("".join(p + "\0" for p in public_paths(ROOT)))
        return 0
    tree = Path(argv[argv.index("--tree") + 1]) if "--tree" in argv else None
    d = load_dictionary(ROOT)
    if not d.sources:
        print("name-audit: no registry, roster or contact file on this machine — nothing to compare with")
        return 3
    scanner = make_scanner(ROOT, d)
    hits = scan_tree(tree, tree_paths(tree), scanner) if tree else scan_tree(ROOT, public_paths(ROOT), scanner)
    counts: dict = {}
    for _, _, kind, _ in hits:
        counts[kind] = counts.get(kind, 0) + 1
    failing = STRONG + (REVIEW if strict else ())
    for rel, n, kind, found in sorted(hits, key=lambda h: (h[2] not in STRONG, h[0], h[1])):
        if kind in failing or weak or kind in REVIEW:
            print(f"{rel}:{n}: {kind}: {mask(found)}")
    bad = sum(v for k, v in counts.items() if k in failing)
    print(f"name-audit: {len(d.sources)} source(s) {d.size()}; "
          f"failing hits {bad}, by class {dict(sorted(counts.items()))}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
