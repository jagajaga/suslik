#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Keep the assistant's bootstrap files under OpenClaw's injection limits. Nightly (bootstrap-budget.timer).

    bootstrap_budget.py run [--dry-run] [--wait MIN] [--no-llm]   split what is over budget
    bootstrap_budget.py sizes                                      print sizes, budgets and limits

OpenClaw injects AGENTS.md, USER.md and MEMORY.md into every turn and silently cuts each one at its
limit (agents.defaults.bootstrapMaxChars; USER.md has its own 4,000), so whatever the assistant learns
last, at the end of AGENTS.md, is the first thing it stops seeing.

When a file is over its budget (80 % of its limit for AGENTS.md and MEMORY.md, 90 % for USER.md), the
longest sections move out, verbatim, until it is 1/16 under budget (30,000). What stays: the text before
the first heading, top-level ("# ") parts, sections marked <!-- budget:keep -->, and sections the subscription
Claude judges always-on (identity, safety, who may instruct it, ...; asked once per heading; no answer = stays):
  * AGENTS.md -> a workspace skill (<workspace>/skills/<name>/SKILL.md): an existing one when the section
    was moved there before or its heading names it, else the subscription Claude picks one of the
    workspace skills or names a new one (it only chooses the place; the text is never rewritten);
  * MEMORY.md, USER.md -> memory/overflow/<FILE>-<slug>.md (private files must not become skills, which
    every session sees).
The section keeps its heading in place with one line pointing at the new file.

Safety: never while a live call is going on (suslik-admin live status; waits up to --wait minutes, then
leaves it for the next night); every touched file is backed up first; after writing, every moved
section must be in its destination byte for byte, putting the sections back must give each source exactly,
every paragraph of every file before must still exist somewhere after, existing destination files must
only have grown, and the gateway must list every workspace skill as eligible. Any failure restores the backups and alerts. A run that moved
something sends the owner one Suslik notification; a run that moved nothing says nothing.
Status: ~/.local/state/suslik/bootstrap-budget.json (read by the health monitor). Stdlib only.
"""
from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field

sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config"))
import instance_settings as settings  # noqa: E402  (docs/PACKAGING.md)

HOME = os.path.expanduser("~")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIVE = settings.get("PROJECT_ROOT") or ROOT
OPENCLAW_DIR = settings.openclaw_home(LIVE)
WORKSPACE = os.path.join(OPENCLAW_DIR, "workspace")
OPENCLAW_JSON = os.path.join(OPENCLAW_DIR, "openclaw.json")
TOKEN_DB = os.path.join(OPENCLAW_DIR, "state", "openclaw.sqlite")
AGENT_WORKSPACE = "/home/node/.openclaw/workspace"       # the same folder as the assistant sees it
PROJECT = settings.get("COMPOSE_PROJECT_NAME", "suslik")
OPENCLAW_CONTAINER = f"{PROJECT}-openclaw-gateway-1"
SUSLIK_CONTAINER = settings.get("SUSLIK_GATEWAY_CONTAINER", "suslik-gateway")
STATE_DIR = os.environ.get("MYBOT_STATE_DIR") or f"{HOME}/.local/state/suslik"
STATUS_FILE = os.path.join(STATE_DIR, "bootstrap-budget.json")
LOCK_FILE = os.path.join(STATE_DIR, "bootstrap-budget.lock")
BACKUP_STATUS = os.path.join(STATE_DIR, "backup-status.json")
BACKUP_ROOT = os.path.join(WORKSPACE, "backups", "bootstrap-budget")
NOTIFY_TELEGRAM = os.path.join(LIVE, "scripts", "notify-telegram.sh")
MODEL = settings.get("BOOTSTRAP_BUDGET_MODEL", "claude-sonnet-5")

DEFAULT_MAX_CHARS, DEFAULT_TOTAL_MAX_CHARS, USER_MD_MAX_CHARS = 20_000, 60_000, 4_000
HEADROOM = 16               # a split goes 1/16 under the budget (2,000 of 32,000), so it is not redone every night
MIN_MOVE = 300              # smaller sections stay: a pointer would save almost nothing
ALERT_SHARE = 0.95          # the health monitor alerts above this share of a file's limit

# A section stays where it is when it says so (this line in it), when it is a top-level ("# ") part, or when the
# subscription Claude judges it an always-on rule (asked once per heading, remembered in the status file; no answer
# = it stays: what cannot be judged is not moved).
KEEP_MARK = "<!-- budget:keep -->"
POINTER_PREFIX = "→ Moved verbatim to `"
HEADING = re.compile(r"^#{1,2} \S")
FENCE = re.compile(r"^\s*(```|~~~)")
SKILL_NAME = re.compile(r"^[a-z][a-z0-9-]{2,47}$")


# ----------------------------------------------------------------------------- pure logic

@dataclass
class Section:
    start: int              # offset of the section in the file's text
    text: str               # heading line included; the sections of a file concatenate to the file
    heading: str | None     # the heading line without its newline; None for the text before the first one

    @property
    def body(self) -> str:
        """The section without its trailing blank lines: what moves."""
        return self.text.rstrip("\n")


@dataclass
class Spec:
    name: str               # AGENTS.md, MEMORY.md, USER.md
    limit: int
    budget: int
    to_skills: bool         # AGENTS.md: into skills; the private files: into memory/overflow/

    @property
    def target(self) -> int:
        return self.budget - self.budget // HEADROOM


@dataclass
class Move:
    source: str             # file name (AGENTS.md)
    section: Section
    dest: str               # path relative to the workspace (skills/x/SKILL.md)
    skill: str | None = None
    new: bool = False
    description: str = ""


@dataclass
class Plan:
    moves: list[Move] = field(default_factory=list)
    after: dict[str, str] = field(default_factory=dict)      # relative path -> new text


def split_sections(text: str) -> list[Section]:
    """Sections at '# ' and '## ' headings outside fenced code; joined, they are `text` exactly."""
    out: list[Section] = []
    start, heading, fenced, pos = 0, None, False, 0
    for line in text.splitlines(keepends=True):
        if FENCE.match(line):
            fenced = not fenced
        elif not fenced and HEADING.match(line):
            if pos > start or heading is not None:
                out.append(Section(start, text[start:pos], heading))
            start, heading = pos, line.rstrip("\n")
        pos += len(line)
    if pos > start or heading is not None:
        out.append(Section(start, text[start:pos], heading))
    return out


def is_pointer(s: Section) -> bool:
    return any(line.startswith(POINTER_PREFIX) for line in s.text.splitlines())


def is_pinned(s: Section) -> bool:
    return s.heading is None or s.heading.startswith("# ") or KEEP_MARK in s.text


def over_budget(text: str, spec: Spec) -> bool:
    return len(text) > spec.budget


def choose_sections(text: str, spec: Spec, keep=lambda s: False) -> list[Section]:
    """The sections to move: none when the file is within budget; else the longest movable ones (the newer
    one first on a tie: the assistant appends) until the file would be at or under the target. `keep(section)`
    is asked only for the candidates actually needed, longest first."""
    if not over_budget(text, spec):
        return []
    movable = [s for s in split_sections(text)
               if not is_pinned(s) and not is_pointer(s) and len(s.body) >= MIN_MOVE]
    movable.sort(key=lambda s: (-len(s.body), -s.start))
    size, out = len(text), []
    for s in movable:
        if size <= spec.target:
            break
        if keep(s):
            continue
        out.append(s)
        size -= len(s.text) - len(pointer_section(s, "x" * 60, "2000-01-01", "x" * 200))
    return sorted(out, key=lambda s: s.start)


def pointer_line(dest_abs: str, date: str, about: str = "") -> str:
    about = one_line(about, 200).rstrip(".")
    return f"{POINTER_PREFIX}{dest_abs}` ({date}){': ' + about if about else ''}. Read it before acting on this."


def pointer_section(s: Section, dest_abs: str, date: str, about: str = "") -> str:
    trail = s.text[len(s.body):]
    return f"{s.heading}\n{pointer_line(dest_abs, date, about)}" + (trail or "\n")


def apply_pointers(text: str, moves: list[Move], date: str) -> str:
    """`text` with each moved section replaced by its heading and one pointer line."""
    out, pos = [], 0
    for m in sorted(moves, key=lambda m: m.section.start):
        s = m.section
        assert text[s.start:s.start + len(s.text)] == s.text, "section no longer where it was"
        out.append(text[pos:s.start])
        out.append(pointer_section(s, f"{AGENT_WORKSPACE}/{m.dest}", date, m.description))
        pos = s.start + len(s.text)
    out.append(text[pos:])
    return "".join(out)


def slug(heading: str) -> str:
    words = re.sub(r"\([^)]*\)", " ", heading.lstrip("#").lower())
    words = re.sub(r"[^a-z0-9]+", "-", words).strip("-")
    words = "-".join(words.split("-")[:5]).strip("-")
    return words if len(words) >= 3 else "rules"


def title_of(heading: str) -> str:
    return heading.lstrip("#").strip()


def one_line(text: str, limit: int = 300) -> str:
    text = re.sub(r"\s+", " ", text).strip().replace('"', "'")
    return text[:limit].rstrip()


def new_skill_doc(name: str, description: str, title: str, source: str, date: str, body: str) -> str:
    return (f"---\nname: {name}\ndescription: \"{one_line(description)}\"\n---\n\n# {title}\n\n"
            f"Moved verbatim from {source} on {date} by the nightly budget job (scripts/bootstrap_budget.py); "
            f"{source} keeps the heading and a pointer here.\n\n{body}\n")


def new_overflow_doc(title: str, source: str, date: str, body: str) -> str:
    return (f"# {title}\n\nMoved verbatim from {source} on {date} by the nightly budget job; "
            f"{source} keeps the heading and a pointer here.\n\n{body}\n")


def appended(existing: str, source: str, date: str, body: str) -> str:
    return existing.rstrip("\n") + f"\n\n<!-- moved from {source} on {date} -->\n{body}\n"


def paragraphs(text: str) -> list[str]:
    """The non-empty blocks between blank lines, never across a heading (a section moves alone)."""
    return [p.strip() for s in split_sections(text) for p in re.split(r"\n[ \t]*\n", s.text) if p.strip()]


def verify(before: dict[str, str | None], after: dict[str, str], moves: list[Move]) -> list[str]:
    """Why the split lost something; [] when it lost nothing.

    before/after: relative path -> text for every file the run touched (None before = did not exist)."""
    errors = []
    for m in moves:
        if m.section.body not in after.get(m.dest, ""):
            errors.append(f"{m.source}: section {m.section.heading!r} is not in {m.dest} byte for byte")
        if f"{POINTER_PREFIX}{AGENT_WORKSPACE}/{m.dest}`" not in after.get(m.source, ""):
            errors.append(f"{m.source}: no pointer to {m.dest}")
    sources = {m.source for m in moves}
    for path, old in before.items():
        if old is None:
            continue
        new = after.get(path)
        if new is None:
            errors.append(f"{path} is gone")
        elif path in sources and len(new) >= len(old):
            errors.append(f"{path} did not shrink")
        elif path not in sources and not new.startswith(old.rstrip("\n")):
            errors.append(f"{path}: existing text changed (destinations may only grow)")
    for src in sources:                    # putting the moved sections back must give the file exactly
        if src in after and undo_pointers(after[src], [m for m in moves if m.source == src]) != before.get(src):
            errors.append(f"{src}: putting the moved sections back does not give the file as it was")
    whole = "\n\n".join(after.values())
    for path, old in before.items():
        for p in paragraphs(old or ""):
            if p not in whole:
                errors.append(f"{path}: a paragraph is missing afterwards: {p[:80]!r}")
                break
    return errors


def undo_pointers(text: str, moves: list[Move]) -> str:
    """`text` with each of this run's pointer sections replaced by the section it stands for."""
    out = []
    for s in split_sections(text):
        m = next((m for m in moves if s.heading == m.section.heading and is_pointer(s)
                  and f"{POINTER_PREFIX}{AGENT_WORKSPACE}/{m.dest}`" in s.text), None)
        out.append(m.section.text if m else s.text)
    return "".join(out)


def limits_from_config(cfg: dict) -> tuple[int, int]:
    d = (cfg.get("agents") or {}).get("defaults") or {}
    return int(d.get("bootstrapMaxChars") or DEFAULT_MAX_CHARS), int(d.get("bootstrapTotalMaxChars") or DEFAULT_TOTAL_MAX_CHARS)


def specs(max_chars: int) -> list[Spec]:
    user = min(USER_MD_MAX_CHARS, max_chars)
    return [Spec("AGENTS.md", max_chars, int(max_chars * 0.8), True),
            Spec("MEMORY.md", max_chars, int(max_chars * 0.8), False),
            Spec("USER.md", user, int(user * 0.9), False)]


def discovery_errors(seen: dict[str, dict] | None, names: set[str]) -> list[str]:
    """Every skill in `names` must be listed by the gateway as eligible and visible to the model."""
    if seen is None:
        return ["the OpenClaw gateway did not list its skills after the split"]
    return [f"the gateway does not list skill {n} as eligible and visible" for n in sorted(names)
            if not (seen.get(n, {}).get("eligible") and seen[n].get("modelVisible"))]


def parse_keep(answer: str) -> bool | None:
    m = re.search(r"\{.*\}", answer or "", re.S)
    try:
        v = json.loads(m.group(0)).get("always_on") if m else None
    except (ValueError, AttributeError):
        return None
    return v if isinstance(v, bool) else None


def parse_choice(answer: str, existing: set[str], taken: set[str]) -> tuple[str, bool, str] | None:
    """The model's answer -> (skill name, is new, description), or None when it is unusable."""
    m = re.search(r"\{.*\}", answer or "", re.S)
    try:
        data = json.loads(m.group(0)) if m else None
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    if isinstance(data.get("skill"), str) and data["skill"] in existing:
        return data["skill"], False, ""
    name, desc = data.get("new"), data.get("description")
    if isinstance(name, str) and SKILL_NAME.match(name) and name not in taken and isinstance(desc, str) and desc.strip():
        return name, True, one_line(desc)
    return None


# ----------------------------------------------------------------------------- I/O

def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def read(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except FileNotFoundError:
        return None


def write_atomic(path: str, text: str, like: str | None = None) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.budget-tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    ref = like if like and os.path.exists(like) else (path if os.path.exists(path) else None)
    if ref:
        shutil.copymode(ref, tmp)
    os.replace(tmp, path)


def load_json(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_status(st: dict) -> None:
    os.makedirs(STATE_DIR, exist_ok=True)
    write_atomic(STATUS_FILE, json.dumps(st, indent=1, ensure_ascii=False, sort_keys=True))


def sh(argv: list[str], timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)


def live_calls() -> int | None:
    """Open live calls per the Suslik gateway (None: it could not tell). No gateway container: 0."""
    ps = sh(["docker", "ps", "--filter", f"name=^{SUSLIK_CONTAINER}$", "--format", "{{.Names}}"])
    if ps.returncode == 0 and not ps.stdout.strip():
        return 0
    r = sh(["docker", "exec", SUSLIK_CONTAINER, "suslik-admin", "live", "status"])
    try:
        return int(json.loads(r.stdout)["active"])
    except (ValueError, KeyError, TypeError):
        return None


def backup_running() -> bool:
    since = load_json(BACKUP_STATUS).get("running_since")
    return bool(since and time.time() - since < 8 * 3600)


def wait_until_clear(minutes: int, log=print) -> str | None:
    """None when it may run; else why not (after waiting up to `minutes`)."""
    deadline = time.time() + minutes * 60
    while True:
        n = live_calls()
        why = ("cannot tell whether a live call is going on" if n is None else
               f"a live call is going on ({n})" if n else
               "the nightly backup is running" if backup_running() else None)
        if why is None:
            return None
        if time.time() >= deadline:
            return why
        log(f"bootstrap-budget: {why}; waiting")
        time.sleep(60)


def gateway_skills() -> dict[str, dict] | None:
    """name -> status entry, as the running gateway sees the main agent's skills; None if it did not answer.

    `refresh`: the gateway rescans the skill folders first. Without it, skills.status answers from the gateway's last
    scan (OpenClaw 2026.11 rescans on its own only about once a minute), so a skill the split had just written was
    never listed, and every nightly split since 4 Dec 2026 failed and rolled back."""
    r = sh(["docker", "exec", OPENCLAW_CONTAINER, "node", "dist/index.js", "gateway", "call", "skills.status",
            "--params", json.dumps({"agentId": "main", "refresh": True}), "--json"], timeout=120)
    try:
        data = json.loads(r.stdout[r.stdout.index("{"):])
        return {s["name"]: s for s in data["skills"]}
    except (ValueError, KeyError, TypeError):
        return None


def subscription_token() -> str | None:
    """The owner's Claude subscription token from OpenClaw's state (the one the bot uses), never the API key."""
    try:
        con = sqlite3.connect(f"file:{TOKEN_DB}?mode=ro", uri=True, timeout=5)
        try:
            row = con.execute("SELECT value_json FROM config_machine_state WHERE state_key = ?",
                              ("authProfiles.store",)).fetchone()
        finally:
            con.close()
        p = json.loads(row[0])["profiles"]["anthropic:manual"] if row else None
    except (sqlite3.Error, ValueError, KeyError, TypeError):
        return None
    tok, exp = (p or {}).get("token"), (p or {}).get("expires")
    if not isinstance(tok, str) or not tok.strip():
        return None
    if isinstance(exp, (int, float)) and exp and exp / 1000 <= time.time():
        return None
    return tok.strip()


CHOOSER = """You file one section of an AI assistant's instruction file (AGENTS.md) into a skill, because \
AGENTS.md is over its size budget. The section moves verbatim; you only choose WHERE it goes.

Existing workspace skills (name: description):
{skills}

Answer with JSON only:
  {{"skill": "<name>"}}  when one workspace skill ABOVE is clearly about the same topic, or
  {{"new": "<name>", "description": "<one sentence: what the skill covers and when to read it>"}}
Only the workspace skills listed above can receive the section. These names belong to other skills that cannot be
edited, so never answer {{"skill": ...}} with one of them, and a new name must not be one of them either: {taken}."""


KEEPER = """You help keep an AI assistant's always-loaded instruction file ({source}) under its size limit. A section \
that only matters while doing one specific task moves verbatim to a file the assistant reads on demand, leaving its \
heading and a one-line pointer.

Decide whether the section below must stay always loaded. Read its heading and every line. It must stay
({{"always_on": true}}) if ANY part of it, the heading included:
- applies to every turn, every reply or every message, or to every reply in a kind of chat (for example every app
  chat answer), or tells the assistant to do something on its own initiative without being asked;
- is a hard rule or a check to make before finishing a reply;
- is about its identity, safety, privacy, secrets, who may instruct it, what it must never do, or which model to use;
- is something the assistant could not know to look up in time.
Only when the WHOLE section is needed just while doing one specific task, with one tool, in one chat or for one
service, which the assistant would recognise from the heading alone, is it situational ({{"always_on": false}}).

When unsure, it stays. Quote the words that decide it, then answer, as JSON only:
{{"evidence": "<the deciding words from the section>", "always_on": true or false}}"""


def claude(system: str, messages: list[dict]) -> str | None:
    """One Messages call on the owner's Claude subscription (never the API key); None when it cannot be made."""
    if settings.get("GLOBAL_AI_MODE"):
        sys.path.insert(0, os.path.join(ROOT, "graphiti-feeder"))
        import ai_route
        try:
            return ai_route.complete(os.path.dirname(TOKEN_DB), system, json.dumps(messages),
                                     {"type": "object"})["text"]
        except (OSError, RuntimeError, ValueError):
            return None
    token = subscription_token()
    if not token:
        print("bootstrap-budget: no subscription token in OpenClaw's state")
        return None
    body = {"model": MODEL, "max_tokens": 1500,
            "system": [{"type": "text", "text": "You are Claude Code, Anthropic's official CLI for Claude."},
                       {"type": "text", "text": system}],
            "messages": messages}
    req = urllib.request.Request("https://api.anthropic.com/v1/messages", data=json.dumps(body).encode(),
                                 headers={"Authorization": f"Bearer {token}", "anthropic-version": "2023-06-01",
                                          "anthropic-beta": "oauth-2025-04-20", "content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            data = json.load(r)
        return "".join(b.get("text", "") for b in data.get("content", []))
    except (urllib.error.URLError, OSError, ValueError) as e:
        print(f"bootstrap-budget: Claude did not answer ({type(e).__name__})")
        return None


def ask_claude(section: Section, skills: dict[str, str], taken: set[str], retry: str = "") -> str | None:
    listing = "\n".join(f"- {n}: {d}" for n, d in sorted(skills.items())) or "(none yet)"
    messages = [{"role": "user", "content": section.body[:6000]}]
    if retry:
        messages += [{"role": "assistant", "content": retry},
                     {"role": "user", "content": "That answer is not usable: \"skill\" must be one of the existing "
                      "workspace skills listed, and a new name must not be taken. Answer again, JSON only."}]
    return claude(CHOOSER.format(skills=listing, taken=", ".join(sorted(taken))[:4000]), messages)


def ask_claude_keep(section: Section, source: str) -> str | None:
    return claude(KEEPER.format(source=source), [{"role": "user", "content": section.body[:6000]}])


def workspace_skills() -> dict[str, str]:
    """name -> description of the skills under <workspace>/skills (one level: <name>/SKILL.md)."""
    out = {}
    root = os.path.join(WORKSPACE, "skills")
    for name in sorted(os.listdir(root)) if os.path.isdir(root) else []:
        text = read(os.path.join(root, name, "SKILL.md"))
        if text is None:
            continue
        m = re.search(r"^description:\s*\"?(.*?)\"?\s*$", text, re.M)
        out[name] = m.group(1) if m else ""
    return out


def destination(section: Section, history: dict[str, str], skills: dict[str, str], known: set[str],
                planned: dict[str, str], use_llm: bool) -> tuple[str, bool, str, str]:
    """(skill name, new?, description, how chosen) for one AGENTS.md section."""
    key = title_of(section.heading or "")
    existing = set(skills) | set(planned)
    described = {**skills, **planned}
    if history.get(key) in existing:
        return history[key], False, described[history[key]], "moved there before"
    if slug(key) in existing:
        return slug(key), False, described[slug(key)], "heading names it"
    taken = known | existing
    if use_llm:
        answer = ask_claude(section, described, taken) or ""
        choice = parse_choice(answer, existing, taken)
        if answer and not choice:
            again = ask_claude(section, described, taken, retry=answer) or ""
            choice = parse_choice(again, existing, taken)
            if not choice:
                print(f"bootstrap-budget: Claude's choice for «{key}» was not usable: {one_line(answer, 160)} / "
                      f"{one_line(again, 160)}")
        if choice:
            name, new, desc = choice
            return name, new, desc if new else described[name], "chosen by Claude"
    name = slug(key)
    while name in taken:
        name = f"{name}-rules" if not name.endswith("-rules") else f"{name}-2"
    return name, True, f"Rules moved from AGENTS.md: {key}. Read before acting on this topic.", "named after the heading"


def always_on(s: Section, source: str, cache: dict[str, bool], use_llm: bool) -> bool:
    """Whether a section must stay in the file: the cached verdict, else Claude's; unknown -> it stays."""
    key = f"{source}: {title_of(s.heading or '')}"
    if key not in cache:
        if not use_llm:
            return False
        verdict = parse_keep(ask_claude_keep(s, source) or "")
        if verdict is None:
            return True                                   # not remembered: asked again next night
        cache[key] = verdict
    return cache[key]


def plan_file(spec: Spec, text: str, ctx: dict, date: str, use_llm: bool) -> list[Move]:
    moves = []
    for s in choose_sections(text, spec, lambda s: always_on(s, spec.name, ctx["keep"], use_llm)):
        if spec.to_skills:
            name, new, desc, how = destination(s, ctx["history"], ctx["skills"], ctx["known"], ctx["planned"], use_llm)
            if new:
                ctx["planned"][name] = desc
            moves.append(Move(spec.name, s, f"skills/{name}/SKILL.md", name, new, desc))
            ctx["how"][(spec.name, s.start)] = how
        else:
            dest = f"memory/overflow/{spec.name[:-3]}-{slug(s.heading or '')}.md"
            moves.append(Move(spec.name, s, dest, None, not os.path.exists(os.path.join(WORKSPACE, dest))))
    return moves


def build(moves: list[Move], texts: dict[str, str], date: str) -> tuple[dict[str, str | None], dict[str, str]]:
    """(before, after) for every file the moves touch, relative to the workspace."""
    before: dict[str, str | None] = {}
    after: dict[str, str] = {}
    for src in {m.source for m in moves}:
        before[src] = texts[src]
        after[src] = apply_pointers(texts[src], [m for m in moves if m.source == src], date)
    for m in moves:
        if m.dest not in before:
            before[m.dest] = read(os.path.join(WORKSPACE, m.dest))
        cur = after.get(m.dest, before[m.dest])
        title = title_of(m.section.heading or "")
        if cur is None:
            cur = (new_skill_doc(m.skill, m.description, title, m.source, date, m.section.body) if m.skill
                   else new_overflow_doc(title, m.source, date, m.section.body))
        else:
            cur = appended(cur, m.source, date, m.section.body)
        after[m.dest] = cur
    return before, after


def backup(before: dict[str, str | None], stamp: str) -> str:
    d = os.path.join(BACKUP_ROOT, stamp)
    for rel, text in before.items():
        if text is not None:
            os.makedirs(os.path.dirname(os.path.join(d, rel)), exist_ok=True)
            shutil.copy2(os.path.join(WORKSPACE, rel), os.path.join(d, rel))
    with open(os.path.join(d, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump({"created": [r for r, t in before.items() if t is None],
                   "backed_up": [r for r, t in before.items() if t is not None]}, f, indent=1)
    for name in ("AGENTS.md",):                       # the owner's habit: a dated copy beside the file
        if name in before and before[name] is not None:
            shutil.copy2(os.path.join(WORKSPACE, name), os.path.join(WORKSPACE, f"{name}.bak-{stamp[:8]}-budget"))
    return d


def restore(before: dict[str, str | None], bdir: str) -> None:
    for rel, text in before.items():
        path = os.path.join(WORKSPACE, rel)
        if text is None:
            if os.path.exists(path):
                os.remove(path)
                try:
                    os.rmdir(os.path.dirname(path))
                except OSError:
                    pass
        else:
            shutil.copy2(os.path.join(bdir, rel), path)


def notify_owner(title: str, body: str) -> bool:
    r = sh(["docker", "exec", OPENCLAW_CONTAINER, "python3", "/home/node/.openclaw/skills/suslik-notify/notify.py",
            "--title", title, "--body", body, "--kind", "info", "--dedupe", f"bootstrap-budget-{now_iso()[:10]}"])
    return r.returncode == 0 and "✅" in r.stdout


def alert(msg: str) -> None:
    try:
        subprocess.run([NOTIFY_TELEGRAM, msg], timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired):
        pass


def num(n: int) -> str:
    return f"{n:,}".replace(",", "\u202f")


def summary(moves: list[Move], before: dict, after: dict) -> str:
    lines = []
    for src in sorted({m.source for m in moves}):
        lines.append(f"{src}: {num(len(before[src]))} → {num(len(after[src]))} chars")
        for m in (m for m in moves if m.source == src):
            lines.append(f"• «{title_of(m.section.heading or '')}» ({num(len(m.section.body))} chars) → {m.dest}"
                         + (" (new)" if m.new else ""))
    return "\n".join(lines)


def run(args) -> int:
    os.makedirs(STATE_DIR, exist_ok=True)
    lock = open(LOCK_FILE, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("bootstrap-budget: another run holds the lock")
        return 0
    status = load_json(STATUS_FILE)
    history = status.get("history", {})
    keep = status.get("keep", {})                       # "<file>: <heading>" -> always on (Claude's verdict)
    max_chars, total_max = limits_from_config(load_json(OPENCLAW_JSON))
    texts = {s.name: read(os.path.join(WORKSPACE, s.name)) for s in specs(max_chars)}
    sizes = {n: len(t) for n, t in texts.items() if t is not None}
    base = {"last_run": now_iso(), "sizes": sizes, "limits": {s.name: s.limit for s in specs(max_chars)},
            "budgets": {s.name: s.budget for s in specs(max_chars)}, "total_limit": total_max, "history": history,
            "keep": keep}
    todo = [s for s in specs(max_chars) if texts[s.name] is not None and over_budget(texts[s.name], s)]
    if not todo:
        print("bootstrap-budget: every file is within budget", sizes)
        if not args.dry_run:
            save_status({**base, "result": "ok", "moved": []})
        return 0
    if not args.dry_run:
        why = wait_until_clear(args.wait)
        if why:
            print(f"bootstrap-budget: deferred: {why}")
            save_status({**base, "result": "deferred", "reason": why, "moved": []})
            return 0
    known = gateway_skills()
    if known is None:
        save_status({**base, "result": "deferred", "reason": "the OpenClaw gateway did not list its skills", "moved": []})
        print("bootstrap-budget: deferred: the OpenClaw gateway did not list its skills")
        return 0
    date = dt.date.today().isoformat()
    ctx = {"history": history, "keep": keep, "skills": workspace_skills(), "known": set(known), "planned": {}, "how": {}}
    moves: list[Move] = []
    for spec in todo:
        moves += plan_file(spec, texts[spec.name], ctx, date, use_llm=not args.no_llm)
    if not moves:
        msg = f"bootstrap-budget: over budget but nothing movable: {sizes}"
        print(msg)
        save_status({**base, "result": "stuck", "reason": "over budget, only pinned sections left", "moved": []})
        return 0
    before, after = build(moves, texts, date)
    errors = verify(before, after, moves)
    report = summary(moves, before, after)
    for m in moves:
        print(f"  {m.source} «{title_of(m.section.heading or '')}» → {m.dest} "
              f"({ctx['how'].get((m.source, m.section.start), 'private file')})")
    if errors:
        print("bootstrap-budget: the plan would lose text; nothing written:", *errors, sep="\n  ")
        if not args.dry_run:
            save_status({**base, "result": "failed", "reason": "; ".join(errors)[:500], "moved": []})
            alert("⚠️ bootstrap-budget: the split of AGENTS.md was refused (it would lose text); nothing changed.\n"
                  + "\n".join(errors[:5]))
        return 1
    if args.dry_run:
        print(report)
        return 0
    for src in {m.source for m in moves}:                       # the assistant may have written meanwhile
        if read(os.path.join(WORKSPACE, src)) != texts[src]:
            save_status({**base, "result": "deferred", "reason": f"{src} changed during the run", "moved": []})
            print(f"bootstrap-budget: deferred: {src} changed during the run")
            return 0
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    bdir = backup(before, stamp)
    try:
        for rel, text in after.items():
            write_atomic(os.path.join(WORKSPACE, rel), text, like=os.path.join(WORKSPACE, "AGENTS.md"))
        on_disk = {rel: read(os.path.join(WORKSPACE, rel)) or "" for rel in after}
        errors = verify(before, on_disk, moves)
        if not errors:
            errors = discovery_errors(gateway_skills(), set(ctx["skills"]) | {m.skill for m in moves if m.skill})
    except Exception as e:  # noqa: BLE001 — whatever went wrong, put the files back
        errors = [f"{type(e).__name__}: {e}"]
    if errors:
        restore(before, bdir)
        save_status({**base, "result": "failed", "reason": "; ".join(errors)[:500], "backup": bdir, "moved": []})
        alert("⚠️ bootstrap-budget: the nightly split failed and was rolled back (files restored).\n"
              + "\n".join(errors[:5]))
        print("bootstrap-budget: failed, restored:", *errors, sep="\n  ")
        return 1
    for m in moves:
        if m.skill:
            history[title_of(m.section.heading or "")] = m.skill
    moved = [{"from": m.source, "section": title_of(m.section.heading or ""), "chars": len(m.section.body),
              "to": m.dest, "new": m.new, "how": ctx["how"].get((m.source, m.section.start), "private file")}
             for m in moves]
    new_sizes = {n: len(read(os.path.join(WORKSPACE, n)) or "") for n in sizes}
    save_status({**base, "result": "changed", "moved": moved, "sizes_before": sizes, "sizes": new_sizes,
                 "backup": bdir, "history": history})
    notified = notify_owner("Assistant instructions trimmed", report)
    print(report, f"\nnotified: {notified}")
    return 0


def print_sizes() -> int:
    max_chars, total_max = limits_from_config(load_json(OPENCLAW_JSON))
    for s in specs(max_chars):
        t = read(os.path.join(WORKSPACE, s.name))
        print(f"{s.name:10} {len(t) if t is not None else '-':>7} budget {s.budget:>6} limit {s.limit:>6}")
    print(f"total limit {total_max}")
    return 0


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="bootstrap_budget.py")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--dry-run", action="store_true", help="print the plan, write nothing")
    r.add_argument("--wait", type=int, default=180, help="minutes to wait for a live call to end")
    r.add_argument("--no-llm", action="store_true", help="name new skills after the heading")
    sub.add_parser("sizes")
    a = p.parse_args(argv)
    return run(a) if a.cmd == "run" else print_sizes()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
