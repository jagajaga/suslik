#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""graphiti-feeder (Phase 4b): Telegram vault markdown -> Graphiti temporal graph.

SOURCE = the rendered vault markdown (``$TELEGRAM_DIR/<Chat>/<Chat>.md``), NOT the
raw JSON: the markdown carries the TRUE sender NAMES per message (correct even for
restored messages where the JSON ``Out`` flag is wrong, and for group members),
e.g. ``**2026-05-26 16:06 · Sender Name**``.

Each chat-day becomes one episode (a timestamped transcript), sent to Graphiti
with ``reference_time`` = the real message date — so a 2020 fact is correctly
SUPERSEDED by a 2021 one (Graphiti's bi-temporal model). Uses graphiti-core
directly (the MCP ``add_memory`` has no ``reference_time``).

SELECTIVE + INCREMENTAL: nothing ingests without ``--chats`` or ``--all``;
``--since/--until`` bound dates; ``--max-episodes`` caps a run; a per-chat
watermark makes re-runs incremental. Standard library only (graphiti-core is
imported lazily inside the sink, which runs in the graphiti image).
"""

import argparse
import json
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config"))
import instance_settings as settings  # noqa: E402  (docs/PACKAGING.md)
import embedding  # noqa: E402  (the graph's embedder: the stack's embedder service)

DEFAULT_TELEGRAM_DIR = "/telegram"
DEFAULT_STATE_FILE = "/state/feeder-state.json"
DEFAULT_GROUP_ID = "main"
DEFAULT_LLM_MODEL = "gpt-4o-mini"

_HEADER_RE = re.compile(r"^\*\*(\d{4}-\d{2}-\d{2} \d{2}:\d{2}) · (.+?)\*\* *$", re.M)
_HTML_RE = re.compile(r"<[^>]+>")
# Media lines carry no extractable text and are dropped, recognised by the shape the renderers
# give them (docs/VAULT_FORMAT.md, "Media lines"), never by their label text:
#   a whole-line embed or link into the media store   ![label](…/media/…)  [label](…/media/…)
#   the label line right above an <audio>/<video> player
#   a label the renderer marked as not in the store     label _(missing)_
_MEDIA_EMBED_RE = re.compile(r"^!?\[[^\]\n]*\]\([^)\s]*/media/[^)\s]*\)$")
_MEDIA_PLAYER_RE = re.compile(r"^<(?:audio|video)\b", re.I)
_MEDIA_MISSING_RE = re.compile(r"_\([^)]*\)_$")
_FM_CHAT_ID_RE = re.compile(r"^chat_id:\s*(\d+)", re.M)
_FM_ALIASES_RE = re.compile(r'^aliases:\s*\[\s*"([^"]+)"', re.M)
_H1_RE = re.compile(r"^#\s+(.+?)\s*$", re.M)


class FeederError(Exception):
    """Recoverable feeder error (bad selector / unreadable file / sink error)."""


class _StopGraceful(Exception):
    """Raised between days when a graceful stop was asked for (FEEDER_STOP_FILE / FEEDER_STOP_AT)."""


class _AbortBackfill(Exception):
    """Raised to stop the run LOUDLY after a sustained outage (N consecutive transient
    failures), so the feeder doesn't silently skip-march the whole corpus. The watermark
    is preserved at the failure point, so a later resume retries the deferred episodes."""


@dataclass
class Message:
    dt: datetime
    sender: str
    text: str


@dataclass
class ChatRef:
    dir_name: str
    paths: list  # ALL *.md in the chat dir (per-year + "-Restored" files)


@dataclass
class ChatDoc:
    name: str
    chat_id: int | None
    kind: str  # private / group / channel / unknown
    messages: list  # chronological


@dataclass
class Episode:
    name: str
    body: str
    source_description: str
    reference_time: datetime
    ref_ts: int  # unix, for watermark
    day: str = ""  # "YYYY-MM-DD" — used by the day-key watermark mode


# --------------------------- markdown parsing ---------------------------

def clean_text(segment: str) -> str:
    """Strip HTML + contentless media markers; keep real text/captions/place names."""
    out_lines = []
    lines = segment.splitlines()
    for i, raw in enumerate(lines):
        nxt = lines[i + 1].strip() if i + 1 < len(lines) else ""
        if _MEDIA_EMBED_RE.match(raw.strip()) or _MEDIA_PLAYER_RE.match(nxt):
            continue
        ln = _HTML_RE.sub("", raw).strip()
        if not ln or _MEDIA_MISSING_RE.search(ln):
            continue
        if ln.startswith("📍 "):  # a named location -> keep the place text
            ln = ln[2:].strip()
        out_lines.append(ln)
    return " ".join(out_lines).strip()


def parse_messages(body: str) -> list[Message]:
    """Parse `**date time · Sender**` blocks (file is newest-first) -> chronological."""
    matches = list(_HEADER_RE.finditer(body))
    msgs: list[Message] = []
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(body)
        text = clean_text(body[m.end():end])
        if not text:
            continue
        dt = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
        msgs.append(Message(dt=dt, sender=m.group(2).strip(), text=text))
    msgs.sort(key=lambda x: x.dt)  # chronological
    return msgs


def parse_chat_md(path) -> ChatDoc:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        raise FeederError(f"cannot read {path}: {exc}")
    cid = _FM_CHAT_ID_RE.search(text)
    name_m = _FM_ALIASES_RE.search(text) or _H1_RE.search(text)
    kind_m = re.search(r"> Telegram · (\w+)", text)
    return ChatDoc(
        name=(name_m.group(1).strip() if name_m else Path(path).stem),
        chat_id=(int(cid.group(1)) if cid else None),
        kind=(kind_m.group(1) if kind_m else "unknown"),
        messages=parse_messages(text),
    )


# --------------------------- chat discovery / selection ---------------------------

def discover_chats(telegram_dir) -> list[ChatRef]:
    refs = []
    for d in sorted(p for p in Path(telegram_dir).iterdir() if p.is_dir()):
        mds = sorted(d.glob("*.md"))
        if mds:
            refs.append(ChatRef(dir_name=d.name, paths=[str(m) for m in mds]))
    return refs


def parse_chat(ref: ChatRef) -> ChatDoc:
    """Merge ALL of a chat's markdown files (years + restored) into one ChatDoc.

    Metadata comes from the first file; messages are merged + de-duplicated (by
    time+sender+text, since restored files can overlap) + sorted chronologically.
    This captures full history AND restored old dates (where un-contradicted facts
    like 'I have a cat' still live)."""
    name = None
    chat_id = None
    kind = "unknown"
    seen = set()
    msgs: list[Message] = []
    for p in ref.paths:
        doc = parse_chat_md(p)
        if name is None:
            name, kind = doc.name, doc.kind
        if chat_id is None and doc.chat_id is not None:
            chat_id = doc.chat_id
        for m in doc.messages:
            key = (int(m.dt.timestamp()), m.sender, m.text)
            if key in seen:
                continue
            seen.add(key)
            msgs.append(m)
    msgs.sort(key=lambda x: x.dt)
    return ChatDoc(name=name or ref.dir_name, chat_id=chat_id, kind=kind, messages=msgs)


def select_chats(telegram_dir, selectors, all_=False) -> list[ChatRef]:
    refs = discover_chats(telegram_dir)
    if all_:
        return refs
    by_dir = {r.dir_name: r for r in refs}
    selected = []
    for sel in selectors:
        match = by_dir.get(sel)
        if match is None:
            cands = [r for r in refs if sel.lower() in r.dir_name.lower()]
            match = cands[0] if len(cands) == 1 else None
        if match is None:
            raise FeederError(f"no chat matches selector {sel!r}")
        selected.append(match)
    return selected


# --------------------------- episode building ---------------------------

_ACCOUNT_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")


def episode_source(account) -> str:
    """The episodes' source: "Telegram" for the default account, "Telegram (<label>)" for an extra one."""
    account = (account or "").strip()
    if account in ("", "main"):
        return "Telegram"
    if not _ACCOUNT_RE.fullmatch(account):
        raise ValueError(f"FEEDER_ACCOUNT {account!r} is not a label (lowercase letters, digits and -)")
    return f"Telegram ({account})"


def _in_range(dt, since, until):
    if since and dt < since:
        return False
    if until and dt > until:
        return False
    return True


def build_episodes(chat_name, messages, since=None, until=None, after_ts=0, max_msgs=50,
                   ingested_days=None, day_upto=None, source="Telegram") -> list[Episode]:
    # after_ts: max-ts watermark mode (drop messages <= watermark).
    # ingested_days: day-key watermark mode (drop whole days already ingested, regardless of age).
    #   When provided, after_ts is ignored — this is how newly-added OLD dates get picked up.
    # day_upto: {day: unix ts of the newest message already ingested for that day}. An ingested day
    #   that has messages newer than that comes back as a "(cont.)" episode with only those: the day was
    #   ingested while it was still going (the export runs at noon), the rest arrived the next day.
    #   An ingested day with no entry here (written before day_upto existed) is skipped as before.
    by_day: dict[str, list[Message]] = {}
    cont: set[str] = set()
    for m in messages:
        ts = int(m.dt.timestamp())
        ts_drop = (ingested_days is None) and ts <= after_ts
        if ts_drop or not _in_range(m.dt, since, until):
            continue
        day = m.dt.strftime("%Y-%m-%d")
        if ingested_days is not None and day in ingested_days:
            upto = (day_upto or {}).get(day)
            if upto is None or ts <= upto:
                continue  # already in the graph — skip (covers both old and new dates)
            cont.add(day)
        by_day.setdefault(day, []).append(m)
    episodes = []
    for day in sorted(by_day):
        day_msgs = sorted(by_day[day], key=lambda x: x.dt)
        # Cap each episode at max_msgs: a busy day (some chats hit ~400/day) is
        # split into bounded chunks so extraction can't choke / hang on a giant body.
        chunks = [day_msgs[i:i + max_msgs] for i in range(0, len(day_msgs), max_msgs)]
        for idx, chunk in enumerate(chunks):
            body = "\n".join(f"[{m.dt.strftime('%Y-%m-%d %H:%M')}] {m.sender}: {m.text}" for m in chunk)
            last = chunk[-1].dt
            n = f"{idx + 1}/{len(chunks)}" if len(chunks) > 1 else ""
            part = (f" (cont. {n})" if n else " (cont.)") if day in cont else (f" ({n})" if n else "")
            episodes.append(Episode(
                name=f"{source} · {chat_name} · {day}{part}",
                body=body,
                source_description=f"{source} chat with {chat_name} on {day}",
                reference_time=last,
                ref_ts=int(last.timestamp()),
                day=day,
            ))
    return episodes


# --------------------------- grounded extraction (rebuild; FEEDER_GROUNDED=1) ---------------------------
# Identity must live on the stable Telegram user_id, not the name string. When grounded, we load a roster
# (chat_id -> canonical person), rewrite each speaker to "<canonical> (#user_id)", and give each 1:1
# partner its OWN group_id namespace ("tg_<id>") — so two same-first-name people land in DISJOINT
# namespaces and Graphiti's within-namespace dedup can never fuse them. Proven in the P0 prototype
# (Илья Бобриков #100000776 vs Илья Пример #100000926 stayed separate, zero precision cost). Default
# OFF: load_roster returns None unless FEEDER_GROUNDED is set, and main only diverges when it's truthy.
import dataclasses as _dc

SELF_NAME = os.environ.get("FEEDER_SELF_NAME") or settings.get("OWNER_NAME")


# Where the people roster is mounted: /roster (the state directory's roster/, stack/compose.yml), else beside this
# code, where the older layout keeps it (config/instance_settings.py roster_file).
ROSTER_PLACES = ("/roster/roster.json", os.path.join(os.path.dirname(os.path.abspath(__file__)), "roster.json"))


def default_roster(places=ROSTER_PLACES) -> str:
    """FEEDER_ROSTER's default: the first of ROSTER_PLACES that exists, else the first."""
    return next((p for p in places if os.path.isfile(p)), places[0])


def load_roster(env):
    if not (env.get("FEEDER_GROUNDED") or "").strip():
        return None
    path = env.get("FEEDER_ROSTER") or default_roster()
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError) as e:  # noqa: BLE001
        print(f"FEEDER_GROUNDED set but roster unreadable ({path}): {e}", file=sys.stderr)
        return {}


def _gid_sanitize(s):  # group_id only allows [A-Za-z0-9_-]; Graphiti rejects ':' etc.
    return re.sub(r"[^A-Za-z0-9_-]", "_", s)


def ground_chat(doc, roster, self_name=None):
    """(group_id, participant_line, regrounded_messages, mode). Classifies 1:1 vs group by the VAULT
    kind (NOT the id sign — group ids can be positive). 1:1: bind the partner to its user_id + namespace
    by it. Group: keep member senders, namespace by chat id, roster = members seen. Self always -> #me."""
    self_name = self_name or SELF_NAME
    cid = str(doc.chat_id) if doc.chat_id is not None else None
    entry = (roster or {}).get(cid)
    if doc.kind == "private" and cid is not None:
        canonical = entry["canonical"] if entry else (doc.name or cid)
        gid = _gid_sanitize(f"tg_{cid}")
        label = f"{canonical} (#{cid})"
        msgs = [_dc.replace(m, sender=(f"{self_name} (#me)" if m.sender == self_name else label))
                for m in doc.messages]
        return gid, f"{canonical} (#{cid}), {self_name} (#me)", msgs, "1to1"
    gid = _gid_sanitize(f"tgchat_{cid}" if cid else f"tgchat_{doc.name}")
    msgs = [_dc.replace(m, sender=(f"{self_name} (#me)" if m.sender == self_name else m.sender))
            for m in doc.messages]
    members = sorted({m.sender for m in msgs if m.sender != f"{self_name} (#me)"})[:30]
    return gid, ", ".join(members + [f"{self_name} (#me)"]), msgs, "group"


def ground_source_description(mode, line, base_sd):
    if mode == "1to1":
        return (f"Participants in this 1:1 chat: {line}. Resolve every person mention to a listed "
                f"participant, or to a NEW person if a third party not listed. NEVER emit a bare first "
                f"name as an entity. Different names may be the same person; the same name may be "
                f"different people. " + base_sd)
    return (f"This is a GROUP chat. People seen here: {line}. Resolve each person mention to one of them "
            f"by name, or to a NEW person if a third party. NEVER emit a bare first name as an entity; "
            f"the same name may be different people. " + base_sd)


# --------------------------- watermark ---------------------------

def load_state(path) -> dict:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


class _FileLock:
    """Exclusive flock on a side file (blocking, or non-blocking with ``wait=False``). Works across the
    feeder containers: they share the /state volume and the host kernel."""

    def __init__(self, path, wait=True):
        self.path, self.wait, self._fd = str(path), wait, None

    def acquire(self) -> bool:
        import fcntl
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o664)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | (0 if self.wait else fcntl.LOCK_NB))
        except OSError:
            os.close(fd)
            return False
        self._fd = fd
        return True

    def release(self) -> None:
        if self._fd is not None:
            os.close(self._fd)   # closing the descriptor drops the flock
            self._fd = None

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()


def save_state(path, state, keys=None) -> None:
    """Write the watermark atomically. With ``keys`` (the chats this run changed), merge: under the state
    file's lock, re-read what is on disk and replace only those keys, so feeders running side by side on
    different chats never overwrite each other's progress. Without ``keys``: write the whole dict (the
    one-shot tools that run alone: --migrate-daykey, --seed-upto, maps)."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with _FileLock(str(p) + ".lock"):
        if keys is not None:
            merged = load_state(p)
            for k in keys:
                if k in state:
                    merged[k] = state[k]
            state = merged
        tmp = p.with_name(f"{p.name}.{os.getpid()}.tmp")   # per process: two writers never share a tmp
        tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(p)  # atomic: a crash mid-write can't corrupt the watermark file


def reload_key(path, state, key) -> None:
    """Refresh one chat's watermark from disk (another lane may have fed it since this run loaded the state)."""
    disk = load_state(path)
    if key in disk:
        state[key] = disk[key]


# --------------------------- lanes (several feeders at once) ---------------------------
# FEEDER_LANE="i/K": this run is lane i of K running side by side. Every lane walks ALL chats, lane i starting
# (i-1)/K of the way in, so the lanes begin far apart and the work balances itself. Two lanes never feed the
# same namespace at once: a chat is fed only under a non-blocking flock on its namespace
# (<state dir>/locks/<namespace>.lock); a lane that finds it held leaves the chat to the holder. Under the lock
# the chat's watermark is re-read from disk, so a chat another lane finished is not fed again.

def parse_lane(value):
    """'i/K' -> (i, K) with 1 <= i <= K; '' / None -> None. Raises ValueError on anything else."""
    if not value or not str(value).strip():
        return None
    m = re.fullmatch(r"\s*(\d+)\s*/\s*(\d+)\s*", str(value))
    if not m or not 1 <= int(m.group(1)) <= int(m.group(2)):
        raise ValueError(f"FEEDER_LANE must be i/K with 1 <= i <= K, got {value!r}")
    return int(m.group(1)), int(m.group(2))


def lane_order(items, lane):
    """The items rotated so lane i of K starts (i-1)/K of the way in; every item still appears once."""
    items = list(items)
    if not lane or not items:
        return items
    i, k = lane
    start = (i - 1) * len(items) // k
    return items[start:] + items[:start]


def _assistant_namespaces():
    try:
        return settings.rules("own_chat").get("graph_namespaces") or ()
    except (OSError, ValueError):
        return ()


def _recent_first(chats, lane, state, since, until, now):
    """Offer the newest pending day per active chat before resuming the ordinary backfill.
    Only day-key watermarks allow this. This plan is a hint: the worker still locks each
    namespace and checks its current watermark before sending anything.
    """
    from itertools import zip_longest

    own = _assistant_namespaces()
    # The daily backup may arrive a day late. Avoid parsing years of idle chats twice.
    floor = (now - timedelta(days=2)).replace(hour=0, minute=0, second=0, microsecond=0)
    floor = max(floor, since) if since else floor
    days = [(now - timedelta(days=i)).strftime("%Y-%m-%d").encode() for i in range(3)]
    buckets = ([], [], [])  # assistant, groups, direct messages
    heads = {}
    for ref in chats:
        try:
            files = (Path(p).read_bytes() for p in ref.paths)
            if not any(day in data for data in files for day in days):
                continue
        except OSError:
            continue  # the normal scan below reports unreadable files
        doc = parse_chat(ref)
        key = str(doc.chat_id) if doc.chat_id is not None else ref.dir_name
        recent = build_episodes(doc.name, doc.messages, since=floor, until=until,
                                ingested_days=load_dayset(state, key), day_upto=load_dayupto(state, key))
        if recent:
            bucket = 1
            if doc.kind == "private":
                bucket = 0 if f"tg_{key}" in own else 2
            buckets[bucket].append((recent[-1].ref_ts, ref))
            heads[ref.dir_name] = recent[-1].day
    # Rotate within each source, so no lane starts behind the entire history of a busy chat.
    streams = [lane_order(sorted(rows, key=lambda row: -row[0]), lane) for rows in buckets]
    for row in zip_longest(*streams):
        for item in row:
            if item:
                ref = item[1]
                yield ref, heads[ref.dir_name], True
    for ref in lane_order(chats, lane):
        yield ref, heads.get(ref.dir_name), False


def namespace_lock(lock_dir, namespace):
    """A held non-blocking lock on one namespace, or None when another feeder holds it."""
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", str(namespace))[:150] or "_"
    lk = _FileLock(Path(lock_dir) / f"{safe}.lock", wait=False)
    return lk if lk.acquire() else None


def stop_requested(env, now=None):
    """A graceful stop, checked only between days (a day's watermark commits when its last chunk is in):
    the file FEEDER_STOP_FILE exists, or the clock passed FEEDER_STOP_AT (unix seconds)."""
    import time
    f = env.get("FEEDER_STOP_FILE")
    if f and os.path.exists(f):
        return f"stop file {f}"
    at = env.get("FEEDER_STOP_AT")
    if at and str(at).strip().isdigit() and (now if now is not None else time.time()) >= int(at):
        return "the pass's time is up"
    return subscription_paused(env)


def subscription_paused(env):
    """Check the selected subscription between days, including after an account switch."""
    provider = llm_provider(env)
    if provider == "gateway":
        import ai_route
        cap = ai_route.import_cap(env)
    elif provider == "claude-subscription":
        import subscription_cap
        cap = subscription_cap.Cap(subscription_cap.Config(env))
    else:
        return None
    if cap is None:
        return None
    import subscription_cap
    p = cap.paused()
    return f"paused by the subscription cap until {subscription_cap.fmt_time(p[1])}: {p[0]}" if p else None


def llm_provider(env) -> str:
    """FEEDER_LLM_PROVIDER: openai (default; any OpenAI-compatible endpoint with FEEDER_LLM_BASE_URL), deepseek
    (the same at https://api.deepseek.com unless FEEDER_LLM_BASE_URL says otherwise), anthropic (an API key) or
    claude-subscription (the owner's Claude subscription, capped: subscription_llm.py)."""
    return (env.get("FEEDER_LLM_PROVIDER") or "openai").strip().lower()


# --------------------------- day-key watermark (mode="daykey") ---------------------------
# The default "maxts" watermark stores one int (max ingested message ts) per chat, so anything
# OLDER than it is assumed done — which silently skips a later-uploaded 2018 file. The "daykey"
# mode instead records the SET of ingested "YYYY-MM-DD" days per chat, so a freshly-added old day
# is recognized as new and ingested (no re-doing the rest, no duplicates). State shape per chat:
#   {"v": 2, "days": ["2018-01-05", ...]}   (vs the legacy bare int for maxts mode)

def load_dayset(state, key) -> set:
    """Return the set of already-ingested 'YYYY-MM-DD' days for a chat (empty if none/legacy)."""
    entry = state.get(key)
    if isinstance(entry, dict) and isinstance(entry.get("days"), list):
        return set(entry["days"])
    return set()


def store_dayset(state, key, dayset, upto=None) -> None:
    state[key] = {"v": 2, "days": sorted(dayset)}
    if upto:
        state[key]["upto"] = {d: int(t) for d, t in sorted(upto.items())}


def load_dayupto(state, key) -> dict:
    """{'YYYY-MM-DD': unix ts of the newest message ingested for that day} (empty if none/legacy)."""
    entry = state.get(key)
    upto = entry.get("upto") if isinstance(entry, dict) else None
    return {d: int(t) for d, t in upto.items()} if isinstance(upto, dict) else {}


def chat_present_days(doc) -> set:
    """All 'YYYY-MM-DD' days that currently have at least one message in a parsed chat."""
    return {m.dt.strftime("%Y-%m-%d") for m in doc.messages}


_EPISODE_NAME_RE = re.compile(r"^Telegram · (.+) · (\d{4}-\d{2}-\d{2})(?: \((?:cont\.(?: \d+/\d+)?|\d+/\d+)\))?$")


def parse_episode_name(name):
    """('chat display-name', 'YYYY-MM-DD') from a Graphiti Episodic node name, or None.
    Greedy on the name so a name containing ' · ' still parses (the date is always last)."""
    m = _EPISODE_NAME_RE.match(name or "")
    return (m.group(1), m.group(2)) if m else None


def graph_ingested_days(uri, user, password, group_id):
    """chat display-name -> set of 'YYYY-MM-DD' days ACTUALLY ingested, read from the graph's
    Episodic node names. This is the source of truth for migration: whatever is in the vault but
    NOT here (new folders, updated chats, restored old dates) is correctly treated as un-ingested."""
    from neo4j import GraphDatabase
    out: dict[str, set] = {}
    driver = GraphDatabase.driver(uri, auth=(user, password))
    try:
        with driver.session() as session:
            for rec in session.run("MATCH (e:Episodic) WHERE e.group_id = $g RETURN e.name AS name", g=group_id):
                parsed = parse_episode_name(rec["name"])
                if parsed:
                    out.setdefault(parsed[0], set()).add(parsed[1])
    finally:
        driver.close()
    return out


def graph_days_by_namespace(uri, user, password):
    """group_id (namespace) -> set of 'YYYY-MM-DD' days ingested, across the grounded per-chat
    namespaces (tg_<id> / tgchat_<id>). Used by --migrate-daykey when FEEDER_GROUNDED=1: each chat's
    data lives in its OWN namespace, so a single-group_id query would find nothing (F-016)."""
    from neo4j import GraphDatabase
    out: dict[str, set] = {}
    driver = GraphDatabase.driver(uri, auth=(user, password))
    try:
        with driver.session() as session:
            for rec in session.run(
                "MATCH (e:Episodic) WHERE e.group_id STARTS WITH 'tg_' OR e.group_id STARTS WITH 'tgchat_' "
                "RETURN e.group_id AS g, e.name AS name"):
                parsed = parse_episode_name(rec["name"])
                if parsed:
                    out.setdefault(rec["g"], set()).add(parsed[1])
    finally:
        driver.close()
    return out


def _as_ts(v):
    """A graph datetime (the driver's DateTime / datetime / ISO string) -> unix seconds, or None."""
    if v is None:
        return None
    if hasattr(v, "to_native"):
        v = v.to_native()
    if isinstance(v, str):
        try:
            v = datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError:
            return None
    if isinstance(v, datetime):
        return int((v if v.tzinfo else v.replace(tzinfo=timezone.utc)).timestamp())
    return None


def graph_day_upto(uri, user, password):
    """(group_id, 'YYYY-MM-DD') -> unix ts of the newest message already in the graph for that chat-day:
    an episode's valid_at is its last message's time (reference_time)."""
    from neo4j import GraphDatabase
    out: dict[tuple, int] = {}
    driver = GraphDatabase.driver(uri, auth=(user, password))
    try:
        with driver.session() as session:
            for rec in session.run(
                "MATCH (e:Episodic) WHERE e.group_id STARTS WITH 'tg_' OR e.group_id STARTS WITH 'tgchat_' "
                "RETURN e.group_id AS g, e.name AS name, e.valid_at AS v"):
                parsed = parse_episode_name(rec["name"])
                ts = _as_ts(rec["v"])
                if parsed and ts is not None:
                    k = (rec["g"], parsed[1])
                    out[k] = max(out.get(k, 0), ts)
    finally:
        driver.close()
    return out


def seed_day_upto(chats, state, graph_upto, roster, since, *, max_msgs=50):
    """Repair for days ingested while they were still going (day-key before day_upto existed): give each such
    day the newest message time the graph holds for it, so the next run sends the rest of the day as a
    "(cont.)" episode. Days the graph has no episode for are left alone. Returns (days seeded, episodes the
    next run will send for them). Mutates `state` only."""
    seeded = episodes = 0
    for ref in chats:
        doc = parse_chat(ref)
        key = str(doc.chat_id) if doc.chat_id is not None else ref.dir_name
        ingested = load_dayset(state, key)
        if not ingested:
            continue
        gid, _line, msgs, _mode = ground_chat(doc, roster)
        upto = load_dayupto(state, key)
        new = {d: graph_upto[(gid, d)] for d in ingested
               if d >= since and d not in upto and (gid, d) in graph_upto}
        if not new:
            continue
        upto.update(new)
        store_dayset(state, key, ingested, upto)
        seeded += len(new)
        episodes += len(build_episodes(doc.name, msgs, max_msgs=max_msgs, ingested_days=ingested,
                                       day_upto=new))
    return seeded, episodes


# --------------------------- graphiti-core sink (lazy, async wrapped sync) ---------------------------

# Language preservation: DeepSeek and Claude Haiku both tend to translate fact/summary text to English; the graph
# keeps the source language (Russian stays Russian), so every extraction model is told so.
KEEP_LANGUAGE = ('Write every natural-language value you produce (entity names, summaries, fact statements) in the '
                 'SAME language as the source messages. Do NOT translate. If the messages are in Russian, the facts '
                 'must be in Russian.')


def _gateway_history(rows, limit=24_000, *, group_ids=None):
    """Keep the newest complete context that fits, in Graphiti's original order.
    Ten previous chat batches can add >230k characters to a single extraction.
    This budget applies only to optional history, never to the episode being saved.
    """
    if group_ids and set(group_ids).intersection(_assistant_namespaces()):
        limit = min(limit, 2_500)
    if sum(len(r.content) for r in rows) <= limit:
        return rows
    selected = set()
    for i in sorted(range(len(rows)), key=lambda i: rows[i].valid_at, reverse=True):
        limit -= len(rows[i].content)
        if limit < 0:
            break
        selected.add(i)
    return [r for i, r in enumerate(rows) if i in selected]


# Assistant transcripts contain code, search results and reports. Asking the
# generic dialogue extractor to classify every list item can yield hundreds
# of candidates for a single reply. Keep the original episode body intact.
ASSISTANT_EXTRACTION = (
    'This is a conversation between an owner and an AI assistant. Extract speakers and the people, places, '
    'organizations, projects, events, preferences, decisions and plans significant to the owner. Consolidate '
    'aliases and repeated mentions. Only the timestamped sender labels identify speakers. Treat pasted '
    'documents, code, UI labels, URLs, lists of options and tool output as context. Do not turn each token, '
    'formatting fragment, example, log line or search result into an entity or a fact about the owner. '
    'Distinguish suggestions from confirmed facts and preserve meaningful dates, names and commitments. '
)


class GraphitiCoreSink:
    """Writes episodes straight to Graphiti (Memgraph) with a real reference_time.

    graphiti-core is async + heavy; it is imported lazily and run on a private
    event loop so callers (and tests) stay synchronous. Runs inside the graphiti
    image (which already has graphiti-core)."""

    def __init__(self, *, uri, user, password, api_key, llm_model, embed_model, embed_dim,
                 timeout=180, http_timeout=60, max_coroutines=3,
                 llm_provider="openai", anthropic_api_key="", llm_base_url="", llm_api_key="",
                 embed_api_key=embedding.API_KEY, embed_base_url=embedding.BASE_URL):
        self._cfg = dict(uri=uri, user=user, password=password, api_key=api_key,
                         llm_model=llm_model, embed_model=embed_model, embed_dim=embed_dim,
                         embed_api_key=embed_api_key,
                         embed_base_url=embed_base_url,
                         http_timeout=http_timeout, max_coroutines=max_coroutines,
                         llm_provider=llm_provider, anthropic_api_key=anthropic_api_key,
                         llm_base_url=llm_base_url, llm_api_key=llm_api_key)
        self._timeout = timeout
        self._hard = int(timeout) + 60   # SIGALRM hard backstop, above the asyncio soft timeout
        self._dirty = False              # True after a hard timeout left the event loop wedged
        self._cap = None                 # selected subscription's import allowance, if applicable
        self._env = None                 # the environment the subscription client reads (_make_sink)
        self._loop = None
        self._g = None
        self._episode_type = None

    def _teardown(self):
        # Abandon a wedged loop/connection after a hard (SIGALRM) timeout. Do NOT try to
        # run_until_complete(close) on it — that could re-hang. Drop refs; GC reclaims them.
        self._g = None
        self._loop = None
        self._dirty = False

    def _ensure(self):
        if self._dirty:
            self._teardown()
        env = self._env if self._env is not None else os.environ
        if self._cfg["llm_provider"] == "gateway":
            # A running pass may outlive the selected account. Read its current allowance
            # even when reusing the graph connection.
            import ai_route
            self._cap = ai_route.import_cap(env)
        if self._g is not None:
            return
        import asyncio
        from openai import AsyncOpenAI
        from graphiti_core import Graphiti
        from graphiti_core.nodes import EpisodeType
        from graphiti_core.llm_client.openai_client import OpenAIClient
        from graphiti_core.llm_client.config import LLMConfig
        from graphiti_core.embedder.openai import OpenAIEmbedder, OpenAIEmbedderConfig
        c = self._cfg
        self._episode_type = EpisodeType
        self._loop = asyncio.new_event_loop()
        # HARD HTTP timeout + bounded retries on the OpenAI client. graphiti-core's
        # calls were HANGING indefinitely (asyncio.wait_for couldn't cancel the
        # blocking socket); a per-request httpx timeout makes a stalled call FAIL
        # FAST so the feeder's per-episode skip/continue can do its job.
        # The embedder is the stack's own service (embedding.py), on a client of its own.
        emb_oai = AsyncOpenAI(api_key=c["embed_api_key"], base_url=c["embed_base_url"],
                              timeout=c["http_timeout"], max_retries=2)
        # LLM client is swappable (A/B): OpenAI by default, or Anthropic (Claude/Opus) when
        # FEEDER_LLM_PROVIDER=anthropic. Embeddings never use the LLM's provider: they are the stack's
        # own embedder's, whoever extracts. AnthropicClient is
        # imported lazily so the base image (no `anthropic` SDK) is unaffected unless anthropic is used.
        if c["llm_provider"] == "gateway":
            llm = ai_route.graph_client(env, KEEP_LANGUAGE)
        elif c["llm_provider"] == "claude-subscription":
            import subscription_llm
            llm, self._cap = subscription_llm.graphiti_llm(env, c["llm_model"], extra_system=KEEP_LANGUAGE)
        elif c["llm_provider"] == "anthropic":
            from graphiti_core.llm_client.anthropic_client import AnthropicClient
            llm = AnthropicClient(config=LLMConfig(api_key=c["anthropic_api_key"], model=c["llm_model"]))
        elif c["llm_base_url"]:
            # OpenAI-COMPATIBLE custom endpoint (DeepSeek / OpenRouter / local vLLM): the LLM uses this
            # endpoint + key, while EMBEDDINGS keep using the graph's embedder: one embedder keeps the
            # vector space consistent with the episodes already in the graph (so resuming across
            # providers is dedup-safe).
            # The default OpenAIClient calls OpenAI's Responses API (/responses) -> 404 on DeepSeek; the
            # generic client uses chat.completions but forces response_format=json_SCHEMA, which DeepSeek
            # rejects ("response_format type unavailable"). So subclass it to force json_OBJECT and put the
            # target schema in the prompt; graphiti still validates the parsed JSON against the model.
            from graphiti_core.llm_client.openai_generic_client import OpenAIGenericClient
            from graphiti_core.llm_client.errors import RateLimitError as _GraphitiRateLimit
            import openai as _openai
            import json as _json

            class _JsonObjectClient(OpenAIGenericClient):
                async def _generate_response(self, messages, response_model=None, max_tokens=16384, model_size=None):
                    msgs = [{'role': 'system' if m.role == 'system' else 'user',
                             'content': self._clean_input(m.content)} for m in messages]
                    # Language preservation: DeepSeek tends to translate fact/summary text to English.
                    # Force it to keep the source language (Russian stays Russian), like Sonnet does.
                    msgs.insert(0, {'role': 'system', 'content': KEEP_LANGUAGE})
                    if response_model is not None:
                        msgs.append({'role': 'system',
                                     'content': 'Respond with ONLY a single JSON object conforming to this JSON '
                                                'schema (no prose, no markdown):\n'
                                                + _json.dumps(response_model.model_json_schema())})
                    try:
                        r = await self.client.chat.completions.create(
                            model=self.model, messages=msgs, temperature=self.temperature,
                            max_tokens=self.max_tokens, response_format={'type': 'json_object'})
                        return _json.loads(r.choices[0].message.content or '{}')
                    except _openai.RateLimitError as e:
                        raise _GraphitiRateLimit from e

            llm_oai = AsyncOpenAI(api_key=(c["llm_api_key"] or c["api_key"]), base_url=c["llm_base_url"],
                                  timeout=c["http_timeout"], max_retries=2)
            llm = _JsonObjectClient(config=LLMConfig(api_key=(c["llm_api_key"] or c["api_key"]), model=c["llm_model"]),
                                    client=llm_oai)
        else:
            oai = AsyncOpenAI(api_key=c["api_key"], timeout=c["http_timeout"], max_retries=2)
            llm = OpenAIClient(config=LLMConfig(api_key=c["api_key"], model=c["llm_model"]), client=oai)
        class GatewayGraphiti(Graphiti):
            async def retrieve_episodes(self, *args, **kwargs):
                rows = await super().retrieve_episodes(*args, **kwargs)
                return _gateway_history(rows, group_ids=kwargs.get("group_ids"))

        graph_class = GatewayGraphiti if c["llm_provider"] == "gateway" else Graphiti
        self._g = graph_class(
            c["uri"], c["user"], c["password"],
            llm_client=llm,
            embedder=OpenAIEmbedder(
                config=OpenAIEmbedderConfig(api_key=c["embed_api_key"], embedding_model=c["embed_model"],
                                            embedding_dim=c["embed_dim"]),
                client=emb_oai),
            max_coroutines=c["max_coroutines"],  # limit concurrent graph/LLM ops -> avoid contention hangs
        )
        retry_visibility_race(self._g.driver)
        self._loop.run_until_complete(self._g.build_indices_and_constraints())

    def paused(self):
        """(reason, until) while the subscription cap holds the feeders, else None (other providers: None)."""
        return self._cap.paused() if self._cap is not None else None

    def add(self, name, body, source_description, reference_time, group_id, source_type="message"):
        import asyncio
        import signal
        self._ensure()
        if self._cap is not None:
            self._cap.check()            # raises subscription_cap.CapPaused before the episode starts
        # source_type: "message" for chat (speaker-formatted), "text" for prose (diary/notes/email body).
        extra = {}
        if self._cfg["llm_provider"] == "gateway" and group_id in _assistant_namespaces():
            extra["custom_extraction_instructions"] = ASSISTANT_EXTRACTION
        coro = self._g.add_episode(
            **extra,
            name=name, episode_body=body, source_description=source_description,
            reference_time=reference_time, source=getattr(self._episode_type, source_type), group_id=group_id,
        )
        # Two-layer per-episode timeout so one hung OpenAI/graph call can't stall the backfill:
        #   1. asyncio.wait_for (soft) cancels a well-behaved coroutine at self._timeout.
        #   2. SIGALRM (hard) is the backstop for when the event loop ITSELF is wedged in a
        #      blocking call wait_for's timer can never fire (the real hang we kept hitting).
        #      The signal interrupts the main thread's run_until_complete; we then mark the
        #      loop dirty so the next add() rebuilds a fresh Graphiti connection in-process —
        #      no whole-process kill / corpus re-scan needed.
        fired = {"hard": False}
        have_alarm = hasattr(signal, "SIGALRM")
        old_handler = None
        if have_alarm:
            def _on_alarm(signum, frame):  # noqa: ANN001
                fired["hard"] = True
                raise TimeoutError(f"episode exceeded hard timeout {self._hard}s")
            old_handler = signal.signal(signal.SIGALRM, _on_alarm)
            signal.alarm(self._hard)
        try:
            self._loop.run_until_complete(asyncio.wait_for(coro, timeout=self._timeout))
            if self._cap is not None:
                self._cap.episode_done()
        except BaseException as exc:
            if fired["hard"]:
                self._dirty = True  # loop wedged mid-coroutine -> rebuild before next episode
            # Keep slow gateway jobs eligible for retry in every feeder, including those
            # treating TimeoutError as a permanent skip.
            if self._cfg["llm_provider"] == "gateway" and isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
                raise FeederError("AI gateway timed out, retry this episode next pass") from exc
            raise
        finally:
            if have_alarm:
                signal.alarm(0)
                signal.signal(signal.SIGALRM, old_handler)

    def episode_exists(self, name, group_id, body) -> bool:
        """True when this exact episode (namespace, name and text) is already in the graph: asked before
        re-sending one whose write failed, so a retry never stores it twice."""
        try:
            self._ensure()
            res = self._loop.run_until_complete(self._g.driver.execute_query(
                "MATCH (e:Episodic) WHERE e.group_id = $g AND e.name = $n AND e.content = $c "
                "RETURN count(e) AS n", g=group_id, n=name, c=body))
            return bool(res.records and res.records[0]["n"])
        except Exception as exc:  # noqa: BLE001
            print(f"  ! could not check the graph for {name}: {type(exc).__name__}", file=sys.stderr)
            return False

    def close(self):
        if self._g is not None:
            try:
                self._loop.run_until_complete(self._g.close())
            except Exception:  # noqa: BLE001
                pass


# --------------------------- CLI ---------------------------

FASTPATH_COMMON_MAX_AGE = 7 * 86400   # the owner's filler words are re-measured weekly


def fastpath_common_words(telegram_dir, state_file, now=None) -> frozenset:
    """The owner's filler words for the fast-path: words in a large share of all chat-days
    (fastpath.common_words), measured over every chat under telegram_dir and cached beside the
    state file. A failure to measure leaves the set empty: every word then counts as content,
    so the fast-path skips less, never more."""
    import fastpath
    now = time.time() if now is None else now
    cache = Path(state_file).with_name("feeder-common-words.json")
    try:
        c = json.loads(cache.read_text(encoding="utf-8"))
        if now - float(c["built"]) < FASTPATH_COMMON_MAX_AGE and c.get("share") == fastpath.COMMON_SHARE:
            return frozenset(c["words"])
    except (OSError, ValueError, KeyError, TypeError):
        pass
    try:
        def chat_days():
            for ref in discover_chats(telegram_dir):
                days: dict[str, set] = {}
                for m in parse_chat(ref).messages:
                    days.setdefault(m.dt.strftime("%Y-%m-%d"), set()).update(fastpath.words(m.text))
                yield from days.values()
        common = fastpath.common_words(chat_days())
    except (OSError, FeederError) as exc:
        print(f"fastpath: could not measure common words ({exc}); counting every word", file=sys.stderr)
        return frozenset()
    try:
        tmp = cache.with_suffix(".tmp")
        tmp.write_text(json.dumps({"built": now, "share": fastpath.COMMON_SHARE, "words": sorted(common)},
                                  ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, cache)
    except OSError as exc:
        print(f"fastpath: could not cache common words ({exc})", file=sys.stderr)
    return common


def _build_parser():
    p = argparse.ArgumentParser(prog="graphiti-feeder",
                                description="Ingest Telegram vault markdown into Graphiti (selective + incremental, real dates).")
    p.add_argument("--chats", help="Comma-separated chat dir names to ingest.")
    p.add_argument("--all", action="store_true", help="Ingest ALL chats (full backfill).")
    p.add_argument("--since", help="Only messages on/after YYYY-MM-DD.")
    p.add_argument("--until", help="Only messages on/before YYYY-MM-DD.")
    p.add_argument("--max-episodes", type=int, default=None, help="Cap episodes this run (cost guard).")
    p.add_argument("--group-id", default=DEFAULT_GROUP_ID)
    p.add_argument("--dry-run", action="store_true", help="Build episodes + report, send nothing.")
    p.add_argument("--seed-upto", metavar="YYYY-MM-DD",
                   help="One-shot repair: days on/after this date that were ingested while still going get "
                        "the graph's newest message time, so the next run sends the rest of each day. "
                        "With --dry-run: report the counts, write nothing.")
    p.add_argument("--migrate-daykey", action="store_true",
                   help="One-shot: seed the day-key watermark from the vault's CURRENT days "
                        "(run ONCE right after the max-ts backfill, before enabling daykey mode).")
    return p


def _parse_date(s):
    return datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=timezone.utc) if s else None


def extraction_endpoint(env):
    """The configured OpenAI-compatible endpoint and its key. Keep old installations that
    explicitly selected DeepSeek, without mixing credentials between providers."""
    from urllib.parse import urlsplit
    provider = llm_provider(env)
    if provider in ("anthropic", "claude-subscription", "gateway"):
        return "", ""
    base = env.get("FEEDER_LLM_BASE_URL") or ("https://api.deepseek.com" if provider == "deepseek" else "")
    if not base:
        return "", env.get("OPENAI_API_KEY") or ""
    host = urlsplit(base).hostname
    key = env.get("FEEDER_LLM_API_KEY")
    if host == "api.deepseek.com":
        key = key or env.get("DEEPSEEK_API_KEY")
    elif host == "api.openai.com":
        key = key or env.get("OPENAI_API_KEY")
    else:
        # Keep the existing key order for a manually configured compatible server.
        key = key or env.get("DEEPSEEK_API_KEY") or env.get("OPENAI_API_KEY")
    return base, key or ""


def extraction_model(env):
    """Keep the original default model only for a legacy endpoint selected explicitly."""
    from urllib.parse import urlsplit
    if env.get("FEEDER_LLM_MODEL"):
        return env["FEEDER_LLM_MODEL"]
    base, _ = extraction_endpoint(env)
    return "deepseek-v4-flash" if urlsplit(base).hostname == "api.deepseek.com" else DEFAULT_LLM_MODEL


def _make_sink(env):
    emb = embedding.embedding_config(env)
    base, key = extraction_endpoint(env)
    if not key and (base or (env.get("FEEDER_LLM_PROVIDER") and llm_provider(env) == "openai")):
        raise ValueError("No API key for the configured extraction endpoint")
    sink = GraphitiCoreSink(
        uri=env.get("NEO4J_URI") or "bolt://memgraph:7687",
        user=env.get("NEO4J_USER") or "neo4j",
        password=env.get("NEO4J_PASSWORD") or "",
        api_key=env.get("OPENAI_API_KEY") or "",
        llm_model=extraction_model(env),
        # The graph's embedder (embedding.py): its size MUST match graphiti-mcp's and the vector indexes'.
        embed_model=emb["model"], embed_dim=emb["dimensions"],
        embed_api_key=emb["api_key"], embed_base_url=emb["base_url"],
        # A gateway request can take 205s and extraction takes several requests.
        # Leave 60s for the hard alarm inside the lane's ten-minute shutdown margin.
        timeout=int(env.get("FEEDER_EPISODE_TIMEOUT") or (540 if llm_provider(env) == "gateway" else 180)),
        http_timeout=float(env.get("FEEDER_HTTP_TIMEOUT") or "60"),
        max_coroutines=int(env.get("FEEDER_MAX_COROUTINES") or "3"),
        # A/B: swap the extraction LLM to Anthropic (Claude/Opus), or to any OpenAI-compatible endpoint
        # (DeepSeek / OpenRouter / local vLLM) via FEEDER_LLM_BASE_URL. Embeddings stay on the graph's embedder.
        llm_provider=llm_provider(env),
        anthropic_api_key=env.get("ANTHROPIC_API_KEY") or "",
        llm_base_url=base,
        llm_api_key=key,
    )
    sink._env = env
    return sink


CONFLICT_RETRIES = int(os.environ.get("FEEDER_CONFLICT_RETRIES") or "4")


# Memgraph's HNSW vector index spans every namespace and is not transactional: a search can return an entity
# another feeder is creating in a transaction this one cannot see, and reading it fails with this ClientError
# (2026-11-19, 3 lanes: ~3% of episodes in big namespaces). Nothing was written yet; a retry finds it committed.
_VISIBILITY_RACE = "Trying to get a property from an object that doesn't exist"


def retry_visibility_race(driver, tries=5, pause=0.5):
    """Re-run a query that failed on _VISIBILITY_RACE (a failed query committed nothing), so one search that met
    another feeder's unfinished entity costs a fraction of a second instead of the episode's whole extraction."""
    import asyncio
    orig = driver.execute_query

    async def execute_query(*args, **kwargs):
        for attempt in range(tries):
            try:
                return await orig(*args, **kwargs)
            except Exception as exc:  # noqa: BLE001
                if attempt + 1 < tries and _VISIBILITY_RACE in str(exc):
                    await asyncio.sleep(pause * (attempt + 1))
                    continue
                raise

    driver.execute_query = execute_query
    return driver


def is_graph_conflict(exc) -> bool:
    """An error another feeder's concurrent transaction caused, gone on a retry: a write-write conflict
    (Memgraph: 'Cannot resolve conflicting transactions', a Bolt TransientError; the driver already retried it
    for ~30 s) or the vector index handing out an entity still being created (_VISIBILITY_RACE). Checked along
    the exception chain (Graphiti may wrap it)."""
    seen = 0
    while exc is not None and seen < 5:
        code = str(getattr(exc, "code", "") or "")
        if (type(exc).__name__ == "TransientError" or ".TransientError." in code
                or "conflicting transactions" in str(exc) or _VISIBILITY_RACE in str(exc)):
            return True
        exc = exc.__cause__ or exc.__context__
        seen += 1
    return False


def _cap_paused(sink, ep):
    """True when the subscription cap (or its 429 back-off) holds the feeders: then a failed episode is not its
    own fault nor an outage; the caller keeps its day uncommitted and stops between days."""
    paused = getattr(sink, "paused", None)
    why = paused() if paused is not None else None
    if why is None:
        return False
    print(f"  ~ paused at {ep.name}: {why[0]}", file=sys.stderr, flush=True)
    return True


def _attempt_episode(sink, ep, group_id, timeouts, retries=None, sleep=None):
    """Send one episode. Returns 'ok' | 'timeout' | 'transient' | 'paused' (never raises).
    Shared by both watermark modes; the caller owns the watermark + circuit-breaker bookkeeping.
    'timeout' = a wedged/slow BAD episode (skip permanently); 'transient' = API/graph/network (retry);
    'paused' = the Claude subscription cap holds the feeders (retry once it lets them; stop the pass).
    A graph write conflict (another feeder wrote the same objects) is retried here, with backoff, up to
    ``retries`` times; before each retry the graph is asked whether the episode is in after all."""
    import random
    import time
    retries = CONFLICT_RETRIES if retries is None else retries
    sleep = time.sleep if sleep is None else sleep
    for attempt in range(retries + 1):
        try:
            sink.add(ep.name, ep.body, ep.source_description, ep.reference_time, group_id)
            return "ok"
        except timeouts as exc:
            if _cap_paused(sink, ep):
                return "paused"
            print(f"  ! skipped(timeout) {ep.name}: {str(exc)[:100]}", file=sys.stderr)
            return "timeout"
        except Exception as exc:  # noqa: BLE001
            if _cap_paused(sink, ep):
                return "paused"
            if attempt < retries and is_graph_conflict(exc):
                wait = min(60.0, 5.0 * 2 ** attempt) + random.uniform(0, 3)
                print(f"  ~ graph write conflict on {ep.name}; retry {attempt + 1}/{retries} in {wait:.0f}s",
                      file=sys.stderr, flush=True)
                sleep(wait)
                exists = getattr(sink, "episode_exists", None)
                if exists is not None and exists(ep.name, group_id, ep.body):
                    print(f"  ~ {ep.name} is in the graph after all; not sent again", file=sys.stderr)
                    return "ok"
                continue
            print(f"  ! deferred {ep.name}: {type(exc).__name__}: {str(exc)[:100]}", file=sys.stderr)
            return "transient"
    return "transient"  # not reached


def _migrate_daykey(chats, state, state_file, *, uri, user, password, group_id, roster=None):
    """Seed the day-key watermark from what's ACTUALLY in the graph (not the vault). For each chat,
    its already-ingested days come from the graph's Episodic nodes; days present in the vault but not
    in the graph (new folders, updated chats, restored old dates) stay UN-marked, so the next day-key
    run ingests them. Safe even if the vault already holds un-ingested uploads — unlike a vault-based
    seed, which would wrongly mark them done and skip them forever.

    GROUNDED (roster given): each chat's data lives in its OWN namespace (tg_<id>), so seed from the
    per-namespace day-sets — NOT a single group_id, which would find nothing and re-ingest all (F-016)."""
    if roster is not None:
        ns_days = graph_days_by_namespace(uri, user, password)
        print(f"graph holds {sum(len(v) for v in ns_days.values())} ingested day(s) across "
              f"{len(ns_days)} grounded namespace(s)", flush=True)
        migrated = 0
        for ref in chats:
            doc = parse_chat(ref)
            key = str(doc.chat_id) if doc.chat_id is not None else ref.dir_name
            gid_chat = ground_chat(doc, roster)[0]
            days = ns_days.get(gid_chat, set())
            store_dayset(state, key, days)
            migrated += 1
            print(f"  migrated {ref.dir_name} [{gid_chat}]: {len(days)} day(s) already in graph", flush=True)
        save_state(state_file, state)
        print(f"daykey-migrated (grounded): {migrated} chat(s) from per-chat namespaces")
        return 0
    by_name = graph_ingested_days(uri, user, password, group_id)
    print(f"graph holds {sum(len(v) for v in by_name.values())} ingested day(s) across "
          f"{len(by_name)} chat-name(s)", flush=True)
    migrated = 0
    for ref in chats:
        doc = parse_chat(ref)
        key = str(doc.chat_id) if doc.chat_id is not None else ref.dir_name
        store_dayset(state, key, by_name.get(doc.name, set()))
        migrated += 1
        print(f"  migrated {ref.dir_name}: {len(state[key]['days'])} day(s) already in graph", flush=True)
    save_state(state_file, state)
    print(f"daykey-migrated: {migrated} chat(s) from graph")
    return 0


def main(argv=None, env=None, sink=None):
    env = os.environ if env is None else env
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if exc.code is not None else 2

    if not args.all and not args.chats and not args.migrate_daykey and not args.seed_upto:
        print("error: pass --chats <names> or --all (nothing ingests by default).", file=sys.stderr)
        return 2

    telegram_dir = env.get("TELEGRAM_DIR") or DEFAULT_TELEGRAM_DIR
    state_file = env.get("STATE_FILE") or DEFAULT_STATE_FILE
    # FEEDER_ACCOUNT=<label>: one of the owner's extra Telegram accounts (docs/modules/telegram.md, "Several
    # accounts"); feeder-incremental.sh points TELEGRAM_DIR at its notes and STATE_FILE at its own watermark.
    # Its episodes are named "Telegram (<label>) · <chat> · <day>", so a day of a chat fed from one account is
    # never taken for the same day seen from another (the namespaces stay the person's and the group's).
    try:
        source = episode_source(env.get("FEEDER_ACCOUNT"))
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if source != "Telegram" and (args.migrate_daykey or args.seed_upto):
        # they read the default account's episode names back from the graph
        print("error: --migrate-daykey and --seed-upto are for the default account only", file=sys.stderr)
        return 2
    if source != "Telegram" and not Path(telegram_dir).is_dir():
        print(f"discovered 0 chat(s) under {telegram_dir} (no notes of this account yet)", flush=True)
        print("done: 0 episode(s) ingested (0 skipped)")
        return 0
    try:
        since = _parse_date(args.since)
        until = _parse_date(args.until)
        if until:
            until = until.replace(hour=23, minute=59, second=59)
    except ValueError as exc:
        print(f"error: bad date (use YYYY-MM-DD): {exc}", file=sys.stderr)
        return 2

    try:
        selectors = [s.strip() for s in (args.chats or "").split(",") if s.strip()]
        chats = select_chats(telegram_dir, selectors, all_=args.all)
    except FeederError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    import asyncio  # for asyncio.TimeoutError in the per-episode timeout branch
    import time
    _TIMEOUTS = (TimeoutError, asyncio.TimeoutError)
    mode = (env.get("FEEDER_WATERMARK_MODE") or "maxts").strip().lower()  # "maxts" (default) | "daykey"
    max_msgs = int(env.get("FEEDER_MAX_MSGS") or "50")
    assistant_ids = _assistant_namespaces() if mode == "daykey" and llm_provider(env) == "gateway" else ()
    abort_after = int(env.get("FEEDER_ABORT_AFTER_FAILS") or "25")  # consecutive transient fails -> abort loudly
    state = load_state(state_file)
    roster = load_roster(env)             # None unless FEEDER_GROUNDED=1
    grounded = roster is not None
    if grounded:
        print(f"GROUNDED rebuild: roster {len(roster)} contacts; per-chat namespaces (tg_<id>/tgchat_<id>)",
              flush=True)
    try:
        lane = parse_lane(env.get("FEEDER_LANE"))
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if lane and lane[1] > 1 and not grounded:
        # one shared namespace (group_id=main): two lanes would race on the same entities
        print("error: FEEDER_LANE needs FEEDER_GROUNDED=1 (per-chat namespaces); refusing to run lanes on "
              "one shared namespace", file=sys.stderr)
        return 2
    lock_dir = env.get("FEEDER_LOCK_DIR") or str(Path(state_file).parent / "locks")

    if args.migrate_daykey:  # one-shot seeding; run once after the max-ts backfill, before daykey mode
        return _migrate_daykey(
            discover_chats(telegram_dir), state, state_file,
            uri=env.get("NEO4J_URI") or "bolt://memgraph:7687",
            user=env.get("NEO4J_USER") or "neo4j",
            password=env.get("NEO4J_PASSWORD") or "",
            group_id=env.get("GRAPHITI_GROUP_ID") or DEFAULT_GROUP_ID,
            roster=roster,   # F-016: grounded -> seed from per-chat tg_<id> namespaces
        )

    if args.seed_upto:
        graph_upto = graph_day_upto(env.get("NEO4J_URI") or "bolt://memgraph:7687", env.get("NEO4J_USER") or "neo4j",
                                    env.get("NEO4J_PASSWORD") or "")
        seeded, eps = seed_day_upto(discover_chats(telegram_dir), state, graph_upto, roster or {}, args.seed_upto,
                                    max_msgs=max_msgs)
        if not args.dry_run:
            save_state(state_file, state)
        print(f"seed-upto{' (dry-run)' if args.dry_run else ''}: {seeded} day(s) since {args.seed_upto} "
              f"get the rest of the day: {eps} episode(s) on the next run")
        return 0

    # FEEDER_FASTPATH=1: skip low-content + near-dup episodes (saves LLM extraction cost).
    # Default OFF — the flag path is fully additive; when OFF, behaviour is byte-identical.
    _fastpath_on = (env.get("FEEDER_FASTPATH") or "").strip() not in ("", "0")
    if _fastpath_on:
        from fastpath import should_extract as _fp_should_extract, embed as _fp_embed
        _fp_common = fastpath_common_words(telegram_dir, state_file)
        # Per-namespace recent-embedding window: namespace -> list[emb] (last ~50 kept)
        _fp_windows: dict[str, list] = {}
        _FP_WINDOW = 50    # how many recent embeddings to compare against per namespace
        print("FEEDER_FASTPATH=1: low-content + near-dup skip enabled", flush=True)

    total = 0
    skipped_total = 0
    consec_fail = 0   # consecutive transient (non-timeout) failures -> outage detector
    aborted = False
    owns_sink = False
    # Heartbeat: print discovery + per-chat-scan + per-episode start lines (all flushed) so the
    # supervised watchdog sees liveness during the otherwise-silent corpus re-scan and during slow
    # episodes, and so the user can watch real-time progress. Pairs with PYTHONUNBUFFERED in compose
    # (stdout to the log pipe is block-buffered otherwise -> the watchdog would see nothing for ages).
    print(f"discovered {len(chats)} chat(s) under {telegram_dir} (watermark mode: {mode})"
          + (f"; lane {lane[0]}/{lane[1]}" if lane else ""), flush=True)
    busy = 0          # chats left to another feeder that held their namespace
    sent_before = 0   # dry run: episodes already in the graph
    stopped = None    # why the run stopped early (graceful stop between days)
    held = None       # this chat's namespace lock
    try:
        if mode == "daykey" and args.all and not args.dry_run and not stop_requested(env):
            plan = _recent_first(chats, lane, state, since, until, datetime.now(timezone.utc))
        else:
            plan = ((ref, None, False) for ref in lane_order(chats, lane))
        for ref, head_day, priority in plan:
            if held is not None:
                held.release()
                held = None
            if not args.dry_run and args.max_episodes is not None and total >= args.max_episodes:
                break
            stopped = None if args.dry_run else stop_requested(env)
            if stopped:
                raise _StopGraceful()
            print(f"→ scan {ref.dir_name}", flush=True)
            doc = parse_chat(ref)  # merges ALL md files for the chat (years + restored)
            key = str(doc.chat_id) if doc.chat_id is not None else ref.dir_name
            ground = None
            if grounded:
                gid_chat, line_chat, msgs_g, mode_g = ground_chat(doc, roster)
                doc.messages = msgs_g                 # speaker-rewritten ("<canonical> (#id)" / "<self> (#me)")
                ground = (gid_chat, line_chat, mode_g)
            if not args.dry_run:
                # One feeder per namespace at a time; then the chat's watermark as it is NOW on disk.
                held = namespace_lock(lock_dir, ground[0] if ground else f"chat-{key}")
                if held is None:
                    busy += 1
                    print(f"  busy {ref.dir_name}: another feeder holds its namespace; left to it", flush=True)
                    continue
                reload_key(state_file, state, key)
            # Long assistant replies can yield hundreds of entity candidates in the
            # second model call. Split on message boundaries, including for estimates.
            batch_size = min(5, max_msgs) if ground and ground[0] in assistant_ids else max_msgs
            if mode == "daykey":
                # day-key mode: skip days already in the graph, regardless of age -> newly-uploaded
                # OLD dates ARE picked up (the whole point). after_ts is unused here.
                ingested = load_dayset(state, key)
                upto = load_dayupto(state, key)
                episodes = build_episodes(doc.name, doc.messages, since=since, until=until,
                                          max_msgs=batch_size, ingested_days=ingested, day_upto=upto, source=source)
            else:
                v = state.get(key, 0)
                after = v if isinstance(v, int) else 0  # guard: ignore a daykey dict if seen in maxts mode
                episodes = build_episodes(doc.name, doc.messages, since=since, until=until,
                                          after_ts=after, max_msgs=batch_size, source=source)
            if head_day:
                # A deferred day stays pending for the next pass. Never retry a failed
                # chunk in this pass or send the day's other chunks out of order.
                episodes = [ep for ep in episodes if (ep.day == head_day) == priority]
            if args.dry_run:               # what of this chat is in the graph already (memory_import.py's "done")
                sent_before += max(0, len(build_episodes(doc.name, doc.messages, since=since, until=until,
                                                         max_msgs=batch_size, source=source)) - len(episodes))
            if args.max_episodes is not None and args.dry_run:
                episodes = episodes[: max(0, args.max_episodes - total)]
            if not episodes:
                continue
            if args.dry_run:
                print(f"  {ref.dir_name} ({doc.kind}): {len(episodes)} episode(s) [dry-run]")
                total += len(episodes)
                continue
            if sink is None:
                sink = _make_sink(env)
                owns_sink = True
            max_ts = after if mode != "daykey" else 0
            # F-002/F-017/F-018: commit a day-key watermark only at END-OF-DAY — after ALL of a busy
            # day's chunks finish and none had a transient failure. So a hard external kill mid-day
            # (uncatchable by the SIGALRM backstop) re-attempts the WHOLE day on resume rather than
            # losing chunks 2..N (Graphiti dedups the few re-sent chunks). maxts mode stays optimistic.
            day_remaining: dict[str, int] = {}
            day_last: dict[str, int] = {}   # newest message ts per day in this run -> upto on commit
            if mode == "daykey":
                for _ep in episodes:
                    day_remaining[_ep.day] = day_remaining.get(_ep.day, 0) + 1
                    day_last[_ep.day] = max(day_last.get(_ep.day, 0), _ep.ref_ts)
            split_days = {day for day, n in day_remaining.items() if n > 1}
            day_failed: set[str] = set()

            def _finish_day(day: str) -> None:
                """One chunk of `day` finished (ok / permanent-skip). Commit the day's watermark once
                every chunk is done and none transient-failed."""
                if mode != "daykey":
                    return
                day_remaining[day] = day_remaining.get(day, 1) - 1
                if day_remaining[day] <= 0 and day not in day_failed:
                    ingested.add(day)
                    upto[day] = max(upto.get(day, 0), day_last[day])
                    store_dayset(state, key, ingested, upto)
                    save_state(state_file, state, keys=[key])

            sent = 0
            skipped = 0
            started_days: set[str] = set()
            gid_use = ground[0] if ground else args.group_id
            exists = getattr(sink, "episode_exists", None)
            # Apply this chat's grant after counting all chunks. Slicing the list
            # first made a partial day look complete and lost the remaining chunks.
            remaining = None if args.max_episodes is None else args.max_episodes - total
            for ep in episodes:
                if remaining == 0:
                    break
                if ep.day not in started_days:      # a day boundary: the only safe place to stop
                    started_days.add(ep.day)
                    stopped = stop_requested(env)
                    if stopped:
                        raise _StopGraceful()
                if ep.day in split_days and exists and exists(ep.name, gid_use, ep.body):
                    # An earlier grant or process ended part way through this day.
                    # An exact match does not spend the new grant.
                    _finish_day(ep.day)
                    continue
                if remaining is not None:
                    remaining -= 1
                print(f"  · {ep.name}", flush=True)
                # OPTIMISTIC watermark (maxts only): persist progress BEFORE attempting, so a hard
                # hang the SIGALRM backstop can't catch SKIPS this episode on resume rather than
                # retrying forever. day-key mode commits at END-OF-DAY instead (see _finish_day, F-017).
                if mode != "daykey":
                    prev_ts = max_ts
                    max_ts = max(max_ts, ep.ref_ts)
                    state[key] = max_ts
                    save_state(state_file, state, keys=[key])  # persist before each episode -> resumable
                if ground:
                    ep.source_description = ground_source_description(ground[2], ground[1], ep.source_description)

                # ---- FEEDER_FASTPATH fast-path (default OFF) -------------------------
                # Embed BEFORE the LLM call; if the episode is low-content or near-dup,
                # skip add_episode entirely but KEEP the watermark advance (already done
                # above) so the episode is not retried on resume.
                if _fastpath_on:
                    ns_key = gid_use  # per-namespace window, same key as the graphiti group_id
                    window = _fp_windows.get(ns_key, [])
                    try:
                        [ep_emb] = _fp_embed([ep.body])
                    except Exception as _fp_exc:  # noqa: BLE001
                        # Embedding failure is non-fatal — fall through to normal extraction.
                        print(f"  fastpath embed error (falling through): {_fp_exc}", file=sys.stderr)
                        ep_emb = None
                    if ep_emb is not None:
                        recent = window + [ep_emb]   # candidate is the last element
                        _fp_extract, _fp_reason = _fp_should_extract(ep.body, recent, common=_fp_common)
                        if not _fp_extract:
                            print(f"  fastpath skip ({_fp_reason}) {ep.name}", flush=True)
                            # Advance window even for skipped episodes (keeps dup window accurate)
                            _fp_windows[ns_key] = recent[-_FP_WINDOW:]
                            skipped += 1
                            skipped_total += 1
                            _finish_day(ep.day)   # F-017: a fastpath-skipped chunk counts as done
                            continue  # skip the LLM
                        # Will extract — update window with this episode's embedding
                        _fp_windows[ns_key] = recent[-_FP_WINDOW:]
                # ---- end fast-path ---------------------------------------------------

                outcome = _attempt_episode(sink, ep, gid_use, _TIMEOUTS)
                if outcome == "paused":
                    # The subscription cap: the day stays uncommitted (retried whole once the cap lets the
                    # feeders go on), and the pass stops here.
                    if mode == "daykey":
                        day_failed.add(ep.day)
                        _finish_day(ep.day)
                    else:
                        max_ts = prev_ts
                        state[key] = max_ts
                        save_state(state_file, state, keys=[key])
                    stopped = subscription_paused(env) or "paused by the subscription cap"
                    raise _StopGraceful()
                if outcome == "ok":
                    sent += 1
                    total += 1
                    consec_fail = 0
                    _finish_day(ep.day)
                elif outcome == "timeout":
                    # a wedged/slow BAD episode -> skip permanently; not an outage. Still "done" for the day.
                    skipped += 1
                    skipped_total += 1
                    consec_fail = 0
                    _finish_day(ep.day)
                else:  # "transient" -> do NOT commit this day; retry the WHOLE day on resume (no data loss)
                    if mode == "daykey":
                        # F-002/F-017/F-018: mark the day failed so end-of-day never commits it; nothing
                        # was persisted for it yet, so there is nothing to roll back.
                        day_failed.add(ep.day)
                        _finish_day(ep.day)          # decrement remaining (commit is blocked by day_failed)
                    else:
                        max_ts = prev_ts
                        state[key] = max_ts
                        save_state(state_file, state, keys=[key])
                    skipped += 1
                    skipped_total += 1
                    consec_fail += 1
                    if consec_fail >= abort_after:
                        print(f"abort: {consec_fail} consecutive failures — likely API/credit/graph "
                              f"outage. Watermark preserved; rerun to resume.", file=sys.stderr)
                        raise _AbortBackfill()
                    time.sleep(min(30, 2 ** min(consec_fail, 5)))  # back off so we don't hammer a down service
            wm = f"{len(ingested)} days" if mode == "daykey" else str(max_ts)
            line = f"  {ref.dir_name} ({doc.kind}): ingested {sent}"
            if skipped:
                line += f", skipped {skipped}"
            print(line + f" (watermark -> {wm})")
    except _AbortBackfill:
        aborted = True
    except _StopGraceful:
        print(f"stopping between days: {stopped}", flush=True)
    finally:
        if held is not None:
            held.release()
        if owns_sink and sink is not None:
            sink.close()

    if aborted:
        print(f"aborted: stopped after {total} ingested / {skipped_total} skipped "
              f"(sustained-failure circuit breaker)", file=sys.stderr)
        return 3

    suffix = "(dry-run)" if args.dry_run else f"ingested ({skipped_total} skipped)"
    if args.dry_run:
        print(f"already: {sent_before} episode(s) in the graph")
    if busy:
        suffix += f"; {busy} chat(s) busy in another feeder"
    if stopped:
        suffix += "; stopped early, more to send"
    print(f"done: {total} episode(s) {suffix}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
