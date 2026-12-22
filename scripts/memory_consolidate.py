#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Memory consolidation: the owner's life timeline and profiles of the people he deals with most, written from his
records, every line with its sources (docs/MEMORY.md "Timeline and profiles").

memory-consolidate.sh runs it daily. One unit is one subject in one year ("owner/2022", "person:p_12/2019"). The
evidence for a unit (graph-tools/memory_evidence.py, no AI) is the graph's facts on that subject in that year, each
with its episodes, and the raw records of that year they came from. The graph's model (GRAPH_LLM_*) turns it into
dated statements, each citing the facts and records it rests on. What the model writes is checked here, not
trusted: a statement with no source, with a source that was not in its evidence, or dated outside its year is
dropped. A statement is kept with each record it cites (vault path and day), so every line of the notes links to
the records.

Notes (the vault's MEMORY_SUMMARY_DIR, default "Memory Summaries"; docs/VAULT_FORMAT.md):
    <dir>/Timeline.md                the owner, one section per year, newest first
    <dir>/People/<Name>.md           one person, the same
Each has `derived: true` in its frontmatter. They are rebuilt from the state, but only a note this job wrote and
nobody changed since is replaced (scripts/owned_notes.py): a note the owner edited stays as he left it, and is
rebuilt again once he deletes it. The raw index and `ask` show them as summaries, never as records, and they are never evidence here.

Resumable and capped:
  * state ($MYBOT_STATE_DIR/memory-consolidate/state.json, private): per unit the facts hash it was written from and
    its statements. A unit is asked again only when its facts change (new episodes) or it is older than
    MEMORY_CONSOLIDATE_REFRESH_DAYS (90). A unit is saved as soon as it is written, so a stopped run loses nothing.
  * at most MEMORY_CONSOLIDATE_PASS_UNITS units per run (8);
  * with GRAPH_LLM_PROVIDER=claude-subscription every call goes through the feeders' client and cap
    (graphiti-feeder/subscription_llm.py): it counts toward their weekly share (SUBSCRIPTION_FEEDER_SHARE_7D) and the
    run stops, saving what it wrote, the moment the cap pauses the feeders. The next run goes on from there.
  * MEMORY_CONSOLIDATE=0 turns it off.

    memory_consolidate.py request                 the request for memory_evidence.py (stdin there), on stdout
    memory_consolidate.py write --evidence FILE   ask the model for the units in FILE, save them, rewrite the notes
    memory_consolidate.py render                  rewrite the notes from the state alone (no AI)
Last line: `RESULT <n> unit` (scripts/action_outcome.py) when units were written.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or os.path.join(ROOT, "config"))
import instance_settings as settings  # noqa: E402  (docs/PACKAGING.md)

SUBSCRIPTION = "claude-subscription"
OWNER = "owner"
# 2: version 1 saved a unit whose answer was cut off by the output limit as written, with no statements; such
# units are asked again
STATE_VERSION = 2
DATE_RE = re.compile(r"^(\d{4})(?:-(\d{2})(?:-(\d{2}))?)?$")
SOURCE_RE = re.compile(r"^[fp]\d{1,4}$")
MAX_STATEMENTS = 60          # per unit
MAX_TEXT = 400               # chars of one statement
MAX_TOKENS = 16000           # room for MAX_STATEMENTS statements of MAX_TEXT chars in any script, with sources


def _get(name: str, default: str = "") -> str:
    return os.environ.get(name) or settings.get(name, default) or default


def state_path(env=None) -> Path:
    env = env if env is not None else os.environ
    if env.get("MEMORY_CONSOLIDATE_STATE"):
        return Path(env["MEMORY_CONSOLIDATE_STATE"])
    base = env.get("MYBOT_STATE_DIR") or os.path.join(env.get("HOME") or "~", ".local", "state", "suslik")
    return Path(os.path.expanduser(base)) / "memory-consolidate" / "state.json"


def summary_dir() -> str:
    return (_get("MEMORY_SUMMARY_DIR") or "Memory Summaries").strip("/ ")


# ── state ────────────────────────────────────────────────────────────────────────────────────────
def load_state(path: Path) -> dict:
    try:
        st = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        st = {}
    if not isinstance(st, dict) or st.get("version") != STATE_VERSION:
        st = {"version": STATE_VERSION, "units": {}, "titles": {}}
    st.setdefault("units", {})
    st.setdefault("titles", {})
    return st


def save_state(path: Path, st: dict) -> None:
    """Atomically, readable by its owner only: the statements are private data."""
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".state.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False, sort_keys=True)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def request(st: dict, want: int, refresh_days: float, now: float) -> dict:
    """What memory_evidence.py should build: units whose facts changed, and those written too long ago."""
    old = now - refresh_days * 86400
    return {"known": {u: v.get("facts_hash") for u, v in st["units"].items()},
            "want": int(want),
            "refresh": sorted(u for u, v in st["units"].items() if refresh_days > 0 and v.get("at", 0) < old)}


def read_evidence(path) -> tuple[list[dict], list[dict]]:
    """(manifest, units) from memory_evidence.py's output."""
    manifest, units = [], []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            (units if "facts" in row else manifest).append(row)
    return manifest, units


# ── the model ────────────────────────────────────────────────────────────────────────────────────
SYSTEM = (
    "You write one section of a personal memory: what the records say about {who} in {year}. You get numbered "
    "evidence: facts (f1, f2, ...) extracted from the owner's records, each with the date it became true, and "
    "passages (p1, p2, ...) from the records themselves (chats, email, diary, notes, meetings), each with its date.\n"
    "Write short, dated statements of what happened or held true that year: {focus}. Use only what "
    "the evidence states; never guess, never add outside knowledge. Every statement cites the evidence ids it rests "
    "on, preferring passages (the records) over facts. When two sources disagree, write each version as its own "
    "statement with its own sources and say that they disagree. Leave out small talk, logistics of no lasting "
    "consequence and anything the evidence does not support.\n"
    "Dates: YYYY-MM-DD when the evidence gives the day, YYYY-MM for the month, else YYYY; always within {year}.\n"
    "Write in {language}. Reply with JSON only: "
    "{{\"statements\": [{{\"date\": \"{year}-05\", \"text\": \"...\", \"sources\": [\"p3\", \"f7\"]}}]}}"
)


FOCUS_OWNER = ("where the owner lived and worked, moves, trips, studies, health, money and official matters, "
               "relationships, decisions, plans and events")
FOCUS_PERSON = ("who this person is to the owner, where they lived and worked, what they and the owner did together "
                "or agreed, and events in their life")


def prompt(unit: dict, language: str) -> tuple[str, str]:
    owner = unit["subject"] == OWNER
    who = "the owner" if owner else f"{unit.get('title') or 'a person the owner knows'}"
    system = SYSTEM.format(who=who, focus=FOCUS_OWNER if owner else FOCUS_PERSON, year=unit["year"],
                           language=language)
    lines = [f"Subject: {unit.get('title') or unit['subject']} ({'the owner' if unit['subject'] == OWNER else 'a person the owner knows'})",
             f"Year: {unit['year']}", "", "Facts:"]
    for f in unit.get("facts") or []:
        until = f" (until {f['until']})" if f.get("until") else ""
        lines.append(f"[{f['id']}] {f['day']}{until}: {f['text']}")
    lines += ["", "Passages:"]
    for p in unit.get("passages") or []:
        lines.append(f"[{p['id']}] {p.get('day') or 'undated'} · {p['path']}\n{p['text']}")
    return system, "\n".join(lines)


def llm_config(env=None) -> dict:
    """The graph pipeline's model, as the feeders use it (the subscription, an OpenAI-compatible endpoint, or
    Anthropic with a key)."""
    env = env if env is not None else os.environ
    provider = (env.get("GRAPH_LLM_PROVIDER") or settings.get("GRAPH_LLM_PROVIDER") or "openai").lower()
    model = env.get("MEMORY_CONSOLIDATE_MODEL") or settings.get("MEMORY_CONSOLIDATE_MODEL") or \
        env.get("GRAPH_LLM_MODEL") or settings.get("GRAPH_LLM_MODEL") or ""
    base = env.get("GRAPH_LLM_BASE_URL") if "GRAPH_LLM_BASE_URL" in env else settings.get("GRAPH_LLM_BASE_URL", "")
    if provider == "gateway":
        return {"provider": provider, "model": model, "key": "", "root": settings.get("PROJECT_ROOT") or
                os.path.dirname(os.path.dirname(os.path.abspath(__file__)))}
    if provider == SUBSCRIPTION:
        return {"provider": SUBSCRIPTION, "model": model, "root": env.get("BOT_ROOT") or ROOT,
                "openclaw_dir": settings.get("OPENCLAW_CONFIG_DIR", "")}
    secret = _secret_reader(env)
    if provider == "anthropic":
        return {"provider": "anthropic", "model": model, "key": secret("ANTHROPIC_API_KEY"),
                "url": "https://api.anthropic.com/v1/messages"}
    key = (secret("DEEPSEEK_API_KEY") if base else "") or secret("OPENAI_API_KEY")
    return {"provider": "openai", "model": model, "key": key,
            "url": (base.rstrip("/") if base else "https://api.openai.com/v1") + "/chat/completions"}


def _secret_reader(env):
    def secret(name: str) -> str:
        if env.get(name):
            return env[name]
        try:
            with open(os.path.join(env.get("BOT_ROOT") or ROOT, "secrets.env"), encoding="utf-8") as f:
                for line in f:
                    if line.startswith(name + "="):
                        return line.split("=", 1)[1].strip().strip('"').strip("'")
        except OSError:
            pass
        return ""
    return secret


class Paused(Exception):
    """The subscription cap pauses the feeders: stop, keep what was written."""


class Unreadable(ValueError):
    """The answer has no statements list (cut off by the output limit, or not JSON): the unit is asked again."""


def complete(cfg: dict, system: str, user: str, max_tokens: int = 4000) -> str:
    """One answer from the configured model. Raises Paused while the feeders' cap holds."""
    if cfg["provider"] == "gateway":
        sys.path.insert(0, os.path.join(cfg["root"], "graphiti-feeder"))
        import ai_route
        state = os.path.join(settings.openclaw_home(cfg["root"]), "state")
        return ai_route.complete(state, system, user, {"type": "object"})["text"]
    if cfg["provider"] == SUBSCRIPTION:
        d = os.path.join(cfg["root"], "graphiti-feeder")
        if d not in sys.path:
            sys.path.insert(0, d)
        import subscription_cap
        import subscription_llm as sl
        try:
            return sl.text_of(sl.messages_sync(
                {"model": cfg["model"], "max_tokens": max_tokens, "system": system,
                 "messages": [{"role": "user", "content": user}]},
                sl.host_env(cfg["root"], openclaw_dir=cfg.get("openclaw_dir") or None)))
        except subscription_cap.CapPaused as exc:
            raise Paused(str(exc)) from exc
    if not cfg.get("model") or not cfg.get("key"):
        raise RuntimeError("no model or key configured for GRAPH_LLM_PROVIDER")
    if cfg["provider"] == "anthropic":
        body = {"model": cfg["model"], "max_tokens": max_tokens, "system": system,
                "messages": [{"role": "user", "content": user}]}
        headers = {"x-api-key": cfg["key"], "anthropic-version": "2023-06-01", "content-type": "application/json"}
    else:
        body = {"model": cfg["model"], "response_format": {"type": "json_object"},
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
        headers = {"Authorization": "Bearer " + cfg["key"], "Content-Type": "application/json"}
    req = urllib.request.Request(cfg["url"], json.dumps(body).encode(), headers)
    with urllib.request.urlopen(req, timeout=300) as r:
        data = json.load(r)
    return data["content"][0]["text"] if cfg["provider"] == "anthropic" else data["choices"][0]["message"]["content"]


# ── checking what the model wrote ────────────────────────────────────────────────────────────────
def citation(sid: str, unit: dict) -> dict | None:
    """Where one evidence id points: a record {path, day}, or a fact {fact, day, episodes}."""
    for p in unit.get("passages") or []:
        if p["id"] == sid:
            return {"path": p["path"], "day": p.get("day") or ""}
    for f in unit.get("facts") or []:
        if f["id"] == sid:
            return {"fact": f.get("uuid") or "", "day": f.get("day") or "",
                    "episodes": [{"name": e.get("name") or "", "day": e.get("day") or ""} for e in f.get("episodes") or []]}
    return None


def records_of(cite: dict, unit: dict, fid: str) -> list[dict]:
    """The records behind one cited fact: the passages found for it (memory_evidence ties them by fact id)."""
    return [{"path": p["path"], "day": p.get("day") or ""} for p in unit.get("passages") or [] if fid in (p.get("facts") or [])]


def check(answer: str, unit: dict) -> tuple[list[dict], int]:
    """(statements kept, statements dropped); Unreadable when there is no statements list at all. Kept: a date
    within the unit's year, text, and at least one source, every source one of the unit's own evidence ids. Each kept statement carries its resolved sources."""
    text = answer or ""
    a, b = text.find("{"), text.rfind("}")
    try:
        data = json.loads(text[a:b + 1]) if a >= 0 and b > a else {}
    except ValueError:
        data = {}
    raw = data.get("statements") if isinstance(data, dict) else None
    if not isinstance(raw, list):
        raise Unreadable(f"no statements in an answer of {len(text)} chars (cut off, or not JSON)")
    kept, dropped = [], 0
    for s in raw[:MAX_STATEMENTS * 2]:
        if not isinstance(s, dict):
            dropped += 1
            continue
        body = " ".join(str(s.get("text") or "").split())[:MAX_TEXT]
        date = str(s.get("date") or "").strip()
        m = DATE_RE.match(date)
        ids = [str(x).strip() for x in (s.get("sources") or []) if isinstance(x, (str, int))]
        if not body or not m or int(m.group(1)) != int(unit["year"]) or not ids or \
                any(not SOURCE_RE.match(i) for i in ids):
            dropped += 1
            continue
        cites = [citation(i, unit) for i in ids]
        if any(c is None for c in cites):
            dropped += 1
            continue
        records, facts = [], []
        for i, c in zip(ids, cites):
            if "path" in c:
                records.append(c)
            else:
                facts.append(c)
                records += records_of(c, unit, i)
        uniq = list({(r["path"], r["day"]): r for r in records}.values())
        kept.append({"date": date, "text": body, "records": uniq, "facts": facts})
        if len(kept) >= MAX_STATEMENTS:
            break
    kept.sort(key=lambda s: s["date"])
    return kept, dropped


# ── the notes ────────────────────────────────────────────────────────────────────────────────────
UNSAFE = re.compile(r'[\\/:*?"<>|#^\[\]\x00-\x1f]')


def safe_name(name: str) -> str:
    return (UNSAFE.sub(" ", name).strip(" .") or "Unnamed")[:100]


def note_path(subject: str, title: str) -> str:
    d = summary_dir()
    return f"{d}/Timeline.md" if subject == OWNER else f"{d}/People/{safe_name(title)}.md"


def _link(r: dict) -> str:
    path = r["path"][:-3] if r["path"].endswith(".md") else r["path"]
    label = r["day"] or Path(path).name
    return f"[[{path}|{label}]]"


def _fact_ref(f: dict) -> str:
    ep = next((e for e in f.get("episodes") or [] if e.get("name")), None)
    where = f"{ep['name']}" if ep else "memory graph"
    return f"memory: {where}{', ' + f['day'] if f.get('day') else ''}".replace("[", "(").replace("]", ")")


def render(subject: str, title: str, units: dict, generated: str) -> str:
    """The note for one subject from its units' statements: newest year first, each line with its sources."""
    years = sorted(((int(k.rsplit("/", 1)[1]), v) for k, v in units.items()), key=lambda kv: -kv[0])
    n = sum(len(v.get("statements") or []) for _, v in years)
    head = "Timeline" if subject == OWNER else title
    out = ["---", "derived: true", f"subject: {subject}", f"generated: {generated}", f"statements: {n}", "---",
           f"# {head}", "",
           "_Written by Suslik from your records; every line links to the records it comes from. Rebuilt when "
           "new records arrive; once you edit this page it is left as you made it, until you delete it._", ""]
    for year, v in years:
        st = v.get("statements") or []
        if not st:
            continue
        out.append(f"## {year}")
        for s in st:
            refs = [_link(r) for r in s.get("records") or []]
            refs += [_fact_ref(f) for f in s.get("facts") or [] if not s.get("records")]
            out.append(f"- **{s['date']}** {s['text']} ({'; '.join(refs)})")
        out.append("")
    return "\n".join(out).rstrip() + "\n"


def owned(vault: Path, state: Path):
    """The notes this job may change: only those it can prove it wrote (scripts/owned_notes.py, a ledger of their
    hashes beside the state). A note the owner edited, or his own file at that path, is left as it is."""
    import owned_notes
    return owned_notes.OwnedNotes(str(vault / summary_dir()), str(state.parent / "owned-notes.json"))


def render_all(st: dict, vault: Path, generated: str, manifest: list[dict] | None = None,
               state: Path | None = None) -> int:
    """Rewrites every subject's note from the state; a unit the graph no longer has (manifest) is dropped first.
    Only notes this job wrote and nobody edited since are replaced. Returns how many notes changed."""
    if manifest:
        # a year the graph no longer has for a subject it still lists goes; a subject no longer listed (a person
        # out of the top people) keeps its profile as it was
        alive = {u["unit"] for u in manifest}
        listed = {u["subject"] for u in manifest}
        for u in [u for u in st["units"] if u not in alive and u.rsplit("/", 1)[0] in listed]:
            del st["units"][u]
    by_subject: dict[str, dict] = {}
    for key, v in st["units"].items():
        by_subject.setdefault(key.rsplit("/", 1)[0], {})[key] = v
    notes = owned(vault, state or state_path())
    changed = 0
    for subject, units in sorted(by_subject.items()):
        title = st["titles"].get(subject) or subject
        if not any(v.get("statements") for v in units.values()):
            continue
        path = vault / note_path(subject, title)
        if not notes.makedirs(str(path.parent)):
            continue
        content = render(subject, title, units, generated).encode("utf-8")
        # without the ledger (lost, or from before it), a note is ours only if it is exactly what we last wrote
        last = st.setdefault("written", {}).get(subject)
        r = notes.write(str(path), content, legacy=lambda data, last=last: last == hashlib.sha256(data).hexdigest())
        if r in ("written", "same"):
            st["written"][subject] = hashlib.sha256(content).hexdigest()
        changed += r == "written"
    notes.save()
    if notes.kept:
        print(f"memory-consolidate: {notes.kept} notes left as they are (edited, or not written by this job)")
    return changed


# ── the run ──────────────────────────────────────────────────────────────────────────────────────
def write_units(st: dict, units: list[dict], ask, save, now: float, log=print) -> tuple[int, str | None]:
    """Asks the model for each unit, keeps what passes check(), saves after each. (units written, why it stopped)."""
    done = 0
    for unit in units:
        if not unit.get("facts") and not unit.get("passages"):
            st["units"][unit["unit"]] = {"facts_hash": unit["facts_hash"], "at": now, "statements": []}
            save()
            continue
        try:
            answer = ask(unit)
            kept, dropped = check(answer, unit)
        except Paused as exc:
            return done, f"paused by the subscription cap: {exc}"
        except Exception as exc:  # noqa: BLE001 — the unit is asked again next run
            log(f"  ! {unit['unit']}: {type(exc).__name__}: {str(exc)[:120]}")
            continue
        st["units"][unit["unit"]] = {"facts_hash": unit["facts_hash"], "at": now, "statements": kept}
        st["titles"][unit["subject"]] = unit.get("title") or unit["subject"]
        save()
        done += 1
        log(f"  {unit['unit']}: {len(kept)} statements" + (f", {dropped} dropped (no valid source or date)" if dropped else ""))
    return done, None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="memory_consolidate")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("request")
    w = sub.add_parser("write")
    w.add_argument("--evidence", required=True)
    sub.add_parser("render")
    args = ap.parse_args(argv)
    path = state_path()
    st = load_state(path)
    now = time.time()
    vault = Path(_get("VAULT_HOST_DIR") or "/vault")
    if args.cmd == "request":
        json.dump(request(st, int(_get("MEMORY_CONSOLIDATE_PASS_UNITS", "8")),
                          float(_get("MEMORY_CONSOLIDATE_REFRESH_DAYS", "90")), now), sys.stdout)
        return 0
    generated = time.strftime("%Y-%m-%d", time.localtime(now))
    if args.cmd == "render":
        print(f"memory-consolidate: {render_all(st, vault, generated, state=path)} notes rewritten")
        return 0
    manifest, units = read_evidence(args.evidence)
    cfg = llm_config()
    language = (settings.get_list("OWNER_LANGUAGES") or ["en"])[0]

    def ask(unit):
        system, user = prompt(unit, language)
        return complete(cfg, system, user, max_tokens=MAX_TOKENS)

    done, stop = write_units(st, units, ask, lambda: save_state(path, st), now)
    changed = render_all(st, vault, generated, manifest, state=path)
    save_state(path, st)
    if stop:
        print(f"  ~ stopped: {stop}; the next run goes on from here")
    print(f"memory-consolidate: {done} of {len(units)} units written, {changed} notes changed, "
          f"{len(manifest)} units known")
    if done:
        print(f"RESULT {done} unit")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
