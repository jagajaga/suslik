# SPDX-License-Identifier: AGPL-3.0-only
"""Cards: one per real thing in the owner's life, worked out from the original messages.

A reader (Claude, on the owner's subscription) is given one subject and two read-only tools over the vault: search
every chat, and read a chat around a moment. It ends by saving cards. Code, not the model, checks that every quoted
message exists where the card says; a card whose quote is not there is sent back. Another reader then looks up what the
card says without seeing why, and what it finds wrong is put right (scripts/memory_check.py).

The machine-made sentences in the graph are not read: they were written one chat-day at a time, and mix up who owns
what. Standard library only.

Here: the vault as a reader sees it, the rules, and one reader's run. scripts/memory_subjects.py works out the subjects
and makes the cards; scripts/memory_cards_daily.py keeps them up to date.
"""
from __future__ import annotations

import bisect
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
from functools import lru_cache
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "graphiti-feeder"))

MODEL, EFFORT = "claude-opus-5-6", "xhigh"
MAX_TURNS = 150
RESULT_MAX = 14_000        # characters of one tool answer
FULL = 650_000             # tokens read, after which the reader is told to finish
TEXT_MAX = 420             # characters of one message in a search answer
ANSWERS = "Answers.md"      # what the owner answered when asked, written like a chat
HEADER = re.compile(r"^\*\*(\d{4}-\d{2}-\d{2})(?: (\d{2}:\d{2}))? · (.+?)\*\*\s*$", re.M)
DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
LINK = re.compile(r"(!?\[[^\]]*\])\([^)]*\)")


def squash(text: str) -> str:
    return " ".join(text.split()).casefold()


class Vault:
    def __init__(self, root, skip=(), machines=(), answers=None):
        self.root = Path(root).resolve()
        self.answers = Path(answers) if answers and Path(answers).exists() else None
        self.machines = {squash(m) for m in machines}      # senders that are programs: what they wrote proves nothing
        self.skip = tuple(skip)          # folders that are not his own words: a machine's notes, what was thrown away

    @lru_cache(maxsize=20)              # a big chat is megabytes, and several readers run at once
    def messages(self, rel: str) -> list[tuple[str, str, str]]:
        """(when, who, text) of one file, oldest first; a note without message headers is its paragraphs."""
        path = (self.root / rel).resolve()
        if self.answers and rel == ANSWERS:
            path = self.answers
        elif self.root not in path.parents or path.suffix != ".md" or rel.split("/")[0] in self.skip:
            raise ValueError(f"no such file: {rel}")
        text = path.read_text("utf-8", "replace")
        heads = list(HEADER.finditer(text))
        if heads:
            ends = [h.start() for h in heads[1:]] + [len(text)]
            out = [(f"{h[1]} {h[2] or ''}".strip(), h[3].strip(), LINK.sub(r"\1", text[h.end():e]).strip())
                   for h, e in zip(heads, ends) if squash(h[3]) not in self.machines]
            return sorted(out, key=lambda m: m[0])
        day = DAY.search(Path(rel).name) or DAY.search(text[:800])
        return [(day[0] if day else "", "(note)", p.strip()) for p in LINK.sub(r"\1", text).split("\n\n") if p.strip()]

    def files(self, pattern: str, folder: str = "") -> list[str]:
        base = (self.root / folder).resolve()
        if base != self.root and self.root not in base.parents or not base.is_dir():
            raise ValueError(f"no such folder: {folder}")
        run = subprocess.run(["grep", "-rliE", "--include=*.md", *(f"--exclude-dir={d}" for d in self.skip),
                              "-e", pattern, str(base)], capture_output=True, text=True, timeout=120,
                             env={**os.environ, "LC_ALL": "C.UTF-8"})
        if run.returncode > 1:
            raise ValueError(run.stderr.strip()[:300])
        own = [ANSWERS] if self.answers and not folder else []       # few, so always looked through
        return own + [str(Path(f).relative_to(self.root)) for f in run.stdout.splitlines()]

    def search(self, pattern: str, folder: str = "", who: str = "", since: str = "", until: str = "",
               order: str = "newest", limit: int = 40, **_) -> str:
        rx = re.compile(pattern, re.I)
        hits, seen, per_file = [], set(), {}
        for rel in self.files(pattern, folder):
            for when, sender, text in self.messages(rel):
                if (since and when < since) or (until and when[:len(until)] > until) \
                        or (who and who.casefold() not in sender.casefold()):
                    continue
                if (m := rx.search(text)) and (when, sender, text) not in seen:
                    seen.add((when, sender, text))
                    per_file[rel] = per_file.get(rel, 0) + 1
                    start = max(0, m.start() - TEXT_MAX // 2)
                    hits.append((when, rel, sender, " ".join(text[start:start + TEXT_MAX].split())))
        if not hits:
            return "No message matches."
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
        return (f"{len(hits)} messages match, {len(shown)} shown ({order}). By year: {years}\n"
                f"Most in: {'; '.join(f'{f} ({n})' for f, n in top)}\n"
                + "\n".join(f"[{w}] {f} | {s}: {t}" for w, f, s, t in shown))[:RESULT_MAX]

    def read(self, file: str, when: str, before: int = 15, after: int = 25, **_) -> str:
        msgs = self.messages(file)
        at = bisect.bisect_left([m[0] for m in msgs], when)
        part = msgs[max(0, at - min(int(before), 100)):at + min(int(after), 150)]
        return "\n".join(f"[{w}] {s}: {t[:1500]}" for w, s, t in part)[:RESULT_MAX] or "Nothing there."

    def has(self, ev: dict) -> bool:
        """The quoted words are in that file, said by that person on that day."""
        try:
            msgs = self.messages(ev["file"])
        except (ValueError, OSError):
            return False
        quote = squash(ev["quote"])
        return len(quote) > 2 and any(
            quote in squash(t) and w[:10] == ev["when"][:10] and squash(ev["who"]) == squash(s) for w, s, t in msgs)


TEXT = {"type": "string"}


def obj(props: dict, optional=()) -> dict:
    return {"type": "object", "properties": props, "required": [p for p in props if p not in optional],
            "additionalProperties": False}


EVIDENCE = {"type": "array", "items": obj({
    "file": TEXT, "when": {**TEXT, "description": "as shown in the message, YYYY-MM-DD HH:MM"},
    "who": {**TEXT, "description": "the sender as shown"},
    "quote": {**TEXT, "description": "exact words copied from that one message, no dots for left-out parts"}})}
TOOLS = [
    {"name": "search", "description": (
        "Search every original message and note: chats, mail, calendar, diary, meeting transcripts. `pattern` is a "
        "case-insensitive extended regular expression matched inside one message, so give word stems and alternatives "
        "in every language and spelling the owner's circle uses. Says how many match, in which years and which files. "
        "Two words that must both appear need both orders: a.*b|b.*a."),
     "input_schema": obj({"pattern": TEXT, "folder": {**TEXT, "description": "e.g. Telegram, WhatsApp, Gmail"},
                          "who": {**TEXT, "description": "only messages by this sender"},
                          "since": {**TEXT, "description": "YYYY-MM-DD"}, "until": {**TEXT, "description": "YYYY-MM-DD"},
                          "order": {"type": "string", "enum": ["newest", "oldest", "spread"]},
                          "limit": {"type": "integer"}},
                         ("folder", "who", "since", "until", "order", "limit"))},
    {"name": "read", "description": "Read one file around a moment, to see who said what and what was answered.",
     "input_schema": obj({"file": TEXT, "when": {**TEXT, "description": "YYYY-MM-DD or YYYY-MM-DD HH:MM"},
                          "before": {"type": "integer"}, "after": {"type": "integer"}}, ("before", "after"))},
    {"name": "save_cards", "description": (
        "Save the finished cards. Every quote is checked against the file; if one is not found nothing is saved and "
        "you are told which."),
     "input_schema": obj({
         "cards": {"type": "array", "items": obj({
             "name": {**TEXT, "description": "what it plainly is"},
             "also_called": {"type": "array", "items": TEXT},
             "status": {"type": "string", "enum": ["now", "ended"]},
             "is": {**TEXT, "description": "one or two short sentences: what it is and how things stand"},
             "since": TEXT, "until": {**TEXT, "description": "empty while it holds"},
             "sure": {"type": "string", "enum": ["certain", "likely", "unsure"]},
             "why": {**TEXT, "description": "how the messages show this, and what speaks against it"},
             "evidence": EVIDENCE})},
         "not_his": {"type": "array", "items": obj({"name": TEXT, "why": TEXT, "evidence": EVIDENCE})},
         "ask_him": {"type": "array", "items": TEXT}})},
]

SUBJECT = obj({"id": {**TEXT, "description": "short, lower-case Latin letters, digits and dashes"},
               "title": {**TEXT, "description": "a few plain words, as he would call it"},
               "about": {**TEXT, "description": "one sentence: what belongs here"}})

RULES = """You work out what is true about {owner}'s life from his original messages. Today is {today}. The subject: {about}.

Make one card for each real thing. He will read the cards, and his assistant will answer from them, so a wrong card is worse than a missing one.

How to work
- Search widely first: the thing's words in each language his chats use, the papers and money around it, the people involved. Then follow each thing through all the years and all the chats, from its first mention to its latest.
- A thing goes by many names: a make, a model, slang, a nickname. For every name, find the messages that say what it refers to. Two names are one thing only when messages show it; one name can also be used for two things. A name you have not tied to a real thing is not finished.
- Look at who is speaking. "Mine" is the sender's. Before you call something his, read the messages around it and see whose it is; people talk about their own things in his chats, and one chat's neighbours can be about different things.
- He keeps what he has until something shows it ended. Silence is not an end. So for every thing, look for the end on purpose: sold, given, returned, closed, moved, broken, replaced, the money received for it. And look for the latest sign that it is still his.
- Wanting, looking at, advertising, renting, borrowing and joking are not having. A thing put up for sale is still his until it is sold.
- Say where the words come from when they weigh less: what an AI assistant or bot wrote in a chat proves nothing, and a guess by a friend proves little.
- Things change hands. A friend's in one year and "mine" in another is usually one thing that passed to him, not a contradiction: look at the order of the dates.
- When two messages disagree, find a third.
- What he answered when asked is in the file Answers.md. It is his own word and settles what it is about.

Finish with save_cards: every thing he has or had, in "cards"; things that look his but are not, in "not_his". Quote the few messages that settle it: what it is, that it is his, how it stands now or how it ended. "sure" is "certain" only when messages settle both what it is and how it stands. "ask_him" is for what the messages cannot settle: few, short, one thing each. Write in plain English; quotes stay as written. Leave out number plates, document and account numbers, passwords and street addresses."""

def merged(old: dict, change: dict) -> dict:
    """The cards after an update: what it saved takes the place of the entry with that name, in either list. `drop`
    names the ones that turned out to be another card here."""
    names = {squash(c["name"]) for kind in ("cards", "not_his") for c in change[kind]}
    names |= {squash(d["name"]) for d in change.get("drop") or []}
    return {**old, **{kind: [c for c in old[kind] if squash(c["name"]) not in names] + change[kind]
                      for kind in ("cards", "not_his")}, "ask_him": change["ask_him"]}


def write(path: Path, data) -> None:
    """The whole file or the old one, never half: the assistant reads these while they change."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".new")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), "utf-8")
    tmp.replace(path)


def bad_subjects(new: list[dict], known=()) -> list[str]:
    ids = [s["id"] for s in new]
    return ([f"not an id: {i}" for i in ids if not re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", i)]
            + [f"{i}: that id is taken" for n, i in enumerate(ids) if i in known or i in ids[:n]])


def problems(vault: Vault, result: dict, known=()) -> list[str]:
    """What is wrong with the quotes. known: the cards that have evidence already, by squashed name."""
    out = []
    for kind in ("cards", "not_his"):
        for item in result.get(kind) or []:
            if kind == "cards" and not item.get("evidence") and squash(item["name"]) not in known:
                out.append(f"{item.get('name')}: no evidence")
            for ev in item.get("evidence") or []:
                if not vault.has(ev):
                    out.append(f"{item.get('name')}: not found in {ev['file']} on {ev['when']} by {ev['who']}: {ev['quote'][:120]}")
    return out


def run(vault: Vault, system: str, task: str, send, log, kept: Path, max_turns: int = MAX_TURNS,
        tools=None, check=None, known=()) -> dict:
    """One reader, from its task to what it saved. `kept` holds the conversation, so a stopped run goes on. check(saved)
    -> what is wrong with it besides quotes that are not there; it is sent back until nothing is."""
    messages = json.loads(kept.read_text("utf-8")) if kept.exists() else [{"role": "user", "content": task}]
    for turn in range(len(messages) // 2, max_turns):
        answer = send({"model": MODEL, "max_tokens": 64_000, "output_config": {"effort": EFFORT}, "system": system,
                       "tools": tools or TOOLS, "cache_control": {"type": "ephemeral"}, "messages": messages})
        log(turn, answer)
        stop = answer.get("stop_reason")
        if stop not in ("tool_use", "end_turn"):
            raise RuntimeError(f"the reader stopped: {stop}")
        messages.append({"role": "assistant", "content": answer["content"]})
        results, saved = [], None
        for block in answer["content"]:
            if block.get("type") != "tool_use":
                continue
            given, wrong = block["input"], False
            try:
                if block["name"].startswith("save_"):
                    bad = problems(vault, given, known) + (check(given) if check else [])
                    wrong = bool(bad)
                    text = "Not saved. Put these right:\n" + "\n".join(bad) if bad else "Saved."
                    saved = None if bad else given
                else:
                    text = {"search": vault.search, "read": vault.read}[block["name"]](**given)
            except (ValueError, KeyError, TypeError, OSError, re.error, subprocess.TimeoutExpired) as exc:
                text, wrong = f"{type(exc).__name__}: {exc}"[:400], True
            results.append({"type": "tool_result", "tool_use_id": block["id"], "content": text, "is_error": wrong})
        if saved is not None:
            return saved
        used = answer.get("usage") or {}
        if sum(used.get(k) or 0 for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")) > FULL:
            results.append({"type": "text", "text": "You have read nearly all you can hold. Save now."})
        messages.append({"role": "user", "content": results or "Finish by saving."})
        kept.parent.mkdir(parents=True, exist_ok=True)
        kept.write_text(json.dumps(messages, ensure_ascii=False), "utf-8")
    raise RuntimeError(f"nothing saved after {max_turns} turns")


def sender(state_root, stop_at: float):
    import subscription_cap
    import subscription_llm
    env = subscription_llm.host_env(state_root)

    def send(body: dict) -> dict:
        used = subscription_cap.read_state(env["SUBSCRIPTION_CAP_STATE"]).get("last_util") or 0
        if used >= stop_at:
            raise RuntimeError(f"stopped: {used:.0%} of the week's subscription is used")
        for wait in (20, 60, 180, None):
            try:
                return subscription_llm.messages_sync(body, env, timeout=1500)
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", "replace")[:500]
                if exc.code < 500 or wait is None:
                    raise RuntimeError(f"HTTP {exc.code}: {detail}") from exc
            except (urllib.error.URLError, TimeoutError, ConnectionError):
                if wait is None:
                    raise
            time.sleep(wait)
    return send


def logger(stage: str):
    """A line for each step on stderr: how long, how much was read, and what was looked for."""
    began = time.time()

    def log(turn, answer):
        u = answer.get("usage") or {}
        calls = [f"{b['name']} {json.dumps(b['input'], ensure_ascii=False)[:160]}"
                 for b in answer["content"] if b.get("type") == "tool_use"]
        print(f"{stage} {turn} {time.time() - began:.0f}s in={u.get('input_tokens')} "
              f"cached={u.get('cache_read_input_tokens')} out={u.get('output_tokens')} | " + " | ".join(calls),
              file=sys.stderr, flush=True)
    return log
