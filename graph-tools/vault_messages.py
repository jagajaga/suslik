# SPDX-License-Identifier: AGPL-3.0-only
"""The vault message by message: search every chat, mail, note and transcript by what was said, who said it and when, and
read one around a moment. The readers that write and check the cards (scripts/memory_cards.py) work with these two, and so
does the assistant (server.py: search_messages, read_messages). Read-only. Standard library only.
"""
from __future__ import annotations

import bisect
import os
import re
import subprocess
from functools import lru_cache
from pathlib import Path

RESULT_MAX = 14_000        # characters of one answer
TEXT_MAX = 420             # characters of one message in a search answer
FROM_HIS_APP = "📱 "        # suslik/src/telegram-mirror.js: the bot's copy of what he wrote to it in his own app
ANSWERS = "Answers.md"      # what the owner answered when asked, written like a chat
HEADER = re.compile(r"^\*\*(\d{4}-\d{2}-\d{2})(?: (\d{2}:\d{2}))? · (.+?)\*\*\s*$", re.M)
HEADER_DAY = re.compile(r"^\*\*(\d{4}-\d{2}-\d{2})", re.M)
DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
LINK = re.compile(r"(!?\[[^\]]*\])\([^)]*\)")


def squash(text: str) -> str:
    return " ".join(text.split()).casefold()


class Vault:
    def __init__(self, root, skip=(), machines=(), answers=None, only_asked=(), owner=""):
        self.root = Path(root).resolve()
        self.answers = Path(answers) if answers and Path(answers).exists() else None
        self.machines = {squash(m) for m in machines}      # senders that are programs: what they wrote proves nothing
        self.owner = owner               # his name: what he wrote in the app stands in the bot's chat under the bot's
        self.skip = tuple(skip)          # folders that are not his own words: a machine's notes, what was thrown away
        self.only_asked = tuple(d.strip("/") + "/" for d in only_asked)      # folders searched when named, and only then

    def _path(self, rel: str) -> Path:
        path = (self.root / rel).resolve()
        if self.answers and rel == ANSWERS:
            return self.answers
        if self.root not in path.parents or path.suffix != ".md" or rel.split("/")[0] in self.skip:
            raise ValueError(f"no such file: {rel}")
        return path

    @lru_cache(maxsize=20)              # a big chat is megabytes, and several readers run at once
    def _parsed(self, rel: str, stamp: int) -> list[tuple[str, str, str]]:
        """`stamp`: when the file last changed, so that a server that runs for weeks reads it again."""
        text = self._path(rel).read_text("utf-8", "replace")
        heads = list(HEADER.finditer(text))
        if heads:
            ends = [h.start() for h in heads[1:]] + [len(text)]
            out = [(f"{h[1]} {h[2] or ''}".strip(), h[3].strip(), LINK.sub(r"\1", text[h.end():e]).strip())
                   for h, e in zip(heads, ends)]
            return sorted(out, key=lambda m: m[0])
        day = DAY.search(Path(rel).name) or DAY.search(text[:800])
        return [(day[0] if day else "", "(note)", p.strip()) for p in LINK.sub(r"\1", text).split("\n\n") if p.strip()]

    @lru_cache(maxsize=50_000)          # two dates a file
    def _span(self, rel: str, stamp: int) -> tuple[str, str]:
        """The first and the last day of a file: most files are outside the days asked for, and this is quicker to
        find than every message."""
        text = self._path(rel).read_text("utf-8", "replace")
        days = HEADER_DAY.findall(text) or [d[0] for d in (DAY.search(Path(rel).name) or DAY.search(text[:800]),) if d]
        return (min(days), max(days)) if days else ("", "")

    def everything(self, rel: str) -> list[tuple[str, str, str]]:
        """(when, who, text) of one file, oldest first; a note without message headers is its paragraphs."""
        msgs = self._parsed(rel, self._path(rel).stat().st_mtime_ns)
        if not self.owner or not any(self.program(m[1]) for m in msgs):
            return msgs
        return [(w, self.owner, t[len(FROM_HIS_APP):]) if t.startswith(FROM_HIS_APP) and self.program(s) else (w, s, t)
                for w, s, t in msgs]

    def program(self, who: str) -> bool:
        return squash(who) in self.machines

    def messages(self, rel: str) -> list[tuple[str, str, str]]:
        """`everything` without what programs wrote."""
        return [m for m in self.everything(rel) if not self.program(m[1])] if self.machines else self.everything(rel)

    def files(self, pattern: str, folder: str = "") -> list[str]:
        base = (self.root / folder).resolve()
        if base != self.root and self.root not in base.parents or not base.is_dir():
            raise ValueError(f"no such folder: {folder}")
        run = subprocess.run(["grep", "-rliEZ", "--include=*.md", *(f"--exclude-dir={d}" for d in self.skip),
                              "-e", pattern, str(base)], capture_output=True, text=True, timeout=120,
                             env={**os.environ, "LC_ALL": "C.UTF-8"})
        if run.returncode > 1:
            raise ValueError(run.stderr.strip()[:300])
        own = [ANSWERS] if self.answers and not folder else []       # few, so always looked through
        return own + [str(Path(f).relative_to(self.root)) for f in run.stdout.split("\0") if f]     # a name can break lines

    def search(self, pattern: str, folder: str = "", who: str = "", since: str = "", until: str = "",
               order: str = "newest", limit: int = 40, **_) -> str:
        rx = re.compile(pattern, re.I)
        hits, seen, per_file, programs, asked = [], set(), {}, set(), {}
        for rel in self.files(pattern, folder):
            if since or until:
                first, last = self._span(rel, self._path(rel).stat().st_mtime_ns)
                if (since and last < since[:10]) or (until and first[:len(until)] > until):
                    continue
            for when, sender, text in self.everything(rel):
                if (since and when < since) or (until and when[:len(until)] > until) \
                        or (who and who.casefold() not in sender.casefold()):
                    continue
                if not folder and (own := next((d for d in self.only_asked if rel.startswith(d)), None)):
                    if rx.search(text):
                        asked[own] = asked.get(own, 0) + 1
                    continue
                if not who and self.program(sender):
                    if rx.search(text):
                        programs.add((when, text))
                    continue
                if (m := rx.search(text)) and (when, sender, text) not in seen:
                    seen.add((when, sender, text))
                    per_file[rel] = per_file.get(rel, 0) + 1
                    start = max(0, m.start() - TEXT_MAX // 2)
                    hits.append((when, rel, sender, " ".join(text[start:start + TEXT_MAX].split())))
        also = f"{len(programs)} more were written by programs: name one as `who` to see them.\n" if programs else ""
        also += "".join(f"{n} more in your own chat with him: what you did for him and what he told you ({FROM_HIS_APP.strip()}). To "
                        f"see them: folder \"{d.rstrip('/')}\".\n" for d, n in asked.items())
        if not hits:
            return "No message matches.\n" + also if also else "No message matches."
        hits.sort()
        limit = max(1, min(int(limit), 120))
        if order == "newest":
            shown = hits[::-1][:limit]
        elif order == "spread" and len(hits) > limit:
            shown = [hits[i * len(hits) // limit] for i in range(limit)]
        else:
            shown = hits[:limit]
        years: dict[str, int] = {}
        for h in hits:
            years[h[0][:4]] = years.get(h[0][:4], 0) + 1
        top = sorted(per_file.items(), key=lambda x: -x[1])[:12]
        return (f"{len(hits)} messages match, {len(shown)} shown ({order}). By year: {years}\n{also}"
                f"Most in: {'; '.join(f'{f} ({n})' for f, n in top)}\n"
                + "\n".join(f"[{w}] {f} | {s}: {t}" for w, f, s, t in shown))[:RESULT_MAX]

    def read(self, file: str, when: str, before: int = 15, after: int = 25, around: str = "", **_) -> str:
        """The messages of a file around `when`; in a note or a recording, where all have one date, around the first
        one from then on that says `around`. What a program wrote is shown too, as such: "yes, do it" says nothing
        without what it answers."""
        msgs = self.everything(file)
        at = bisect.bisect_left([m[0] for m in msgs], when)
        if said := squash(around):
            at = next((i for i in range(at, len(msgs)) if said in squash(msgs[i][2])), at)
        part = msgs[max(0, at - min(int(before), 100)):at + min(int(after), 150)]
        return "\n".join(f"[{w}] {s}{' (a program)' if self.program(s) else ''}: {t[:1500]}"
                         for w, s, t in part)[:RESULT_MAX] or "Nothing there."

    def has(self, ev: dict) -> bool:
        """The quoted words are in that file, said by that person on that day."""
        try:
            msgs = self.messages(ev["file"])
        except (ValueError, OSError):
            return False
        quote = squash(ev["quote"])
        return len(quote) > 2 and any(
            quote in squash(t) and w[:10] == ev["when"][:10] and squash(ev["who"]) == squash(s) for w, s, t in msgs)
