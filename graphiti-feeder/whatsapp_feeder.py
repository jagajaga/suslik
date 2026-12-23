#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""whatsapp-feeder: WhatsApp vault markdown -> Graphiti, the same way feeder.py feeds Telegram.

SOURCE = the notes scripts/whatsapp-render.py writes under ``vault/WhatsApp/<Chat>/<Chat>[ (year)].md``
(``**YYYY-MM-DD HH:MM · Sender**`` blocks, UTC, oldest first; front matter ``chat_id: <phone or group id>``
and ``> WhatsApp · private|group``). Each chat-day is one episode with reference_time = its last message.

GROUNDED, per-chat namespaces (anti-fusion, like Telegram's tg_/tgchat_):
  wa_<phone>        a 1:1 chat. The partner is named after the people registry: phone -> person -> their
                    Telegram id -> the roster's canonical name, labelled "<canonical> (#<tg id>)" exactly as
                    in their Telegram chat, so extraction names them the same; else the registry name, else
                    the chat's name, labelled "(#+<phone>)".
  wachat_<group id> a group of at most WA_GRAPH_MAX_GROUP_MEMBERS (default 25) members. A group with more,
                    or whose size the backup does not know, is left out and listed in every run's log
                    (owner: no groups with more than 25 people).

The registry and the group sizes live outside the container (people.db; the importer's decrypted msgstore.db and
the daily msgstore-increment-<k>.db next to it, which no container but the importer may mount), so the host
writes them first: ``--write-meta`` (stdlib only) -> WA_META (data/whatsapp-graph/meta.json). The ingest run reads only that file and the notes.

Watermark: day-key with the newest message time per day (feeder.py "upto"), so a day ingested while it was
still going gets the rest as a "(cont.)" episode. Order: newest month first, so a backfill fills recent
months before old ones. Cost guard: --max-episodes and --max-cost (USD at FEEDER_COST_PER_EPISODE).
"""

import argparse
import json
import os
import re
import sqlite3
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import feeder as F  # noqa: E402

DEFAULT_WHATSAPP_DIR = "/whatsapp"
DEFAULT_STATE_FILE = "/state/whatsapp-feeder-state.json"
DEFAULT_META = "/wa-meta/meta.json"
DEFAULT_MAX_GROUP_MEMBERS = 25
DEFAULT_COST_PER_EPISODE = 0.02   # DeepSeek-V4-Flash extraction, measured on Telegram (embeddings then were OpenAI's, a small share)

_FM_CHAT_ID_RE = re.compile(r"^chat_id:\s*(\S+)", re.M)
_KIND_RE = re.compile(r"^> WhatsApp · (\w+)", re.M)


@dataclass
class WaChat:
    dir_name: str
    paths: list
    name: str = ""
    chat_id: str = ""
    kind: str = "unknown"
    messages: list = None
    account: str = ""          # another WhatsApp number of the owner's (its notes are under +<number>/)


# --------------------------- host side: meta (group sizes + phone -> person) ---------------------------

def _ro(path):
    return sqlite3.connect(f"file:{quote(os.path.abspath(path))}?mode=ro", uri=True, timeout=10)


def group_sizes(msgstore_path) -> dict:
    """group id (jid user part) -> {"members": n or None, "subject"} from a decrypted msgstore.db.

    WhatsApp keeps the size in three places and often leaves one empty: chat.group_member_count (-1 when
    unknown), group_participant_user (current schema) and group_participants (legacy). Take the largest,
    so a group is never let in on a stale smaller list; None when none of them knows."""
    # immutable: the importer replaces the file once a day; never take a lock on it or write a -wal.
    db = sqlite3.connect(f"file:{quote(os.path.abspath(msgstore_path))}?mode=ro&immutable=1", uri=True)
    try:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        cols = {r[1] for r in db.execute("PRAGMA table_info(chat)")}
        gmc = "c.group_member_count" if "group_member_count" in cols else "NULL"
        gpu = ("(SELECT count(*) FROM group_participant_user g WHERE g.group_jid_row_id = j._id)"
               if "group_participant_user" in tables else "0")
        gp = ("(SELECT count(*) FROM group_participants p WHERE p.gjid = j.raw_string)"
              if "group_participants" in tables else "0")
        out = {}
        for raw, subject, n1, n2, n3 in db.execute(
                f"SELECT j.raw_string, c.subject, {gmc}, {gpu}, {gp} FROM chat c JOIN jid j ON j._id = c.jid_row_id "
                "WHERE j.server = 'g.us'"):
            known = [n for n in (n1, n2, n3) if isinstance(n, int) and n > 0]
            out[str(raw).split("@", 1)[0]] = {"members": max(known) if known else None, "subject": subject or ""}
        incs = increment_paths(msgstore_path)
        if incs:
            _apply_increments(db, out, incs, tables)
        return out
    finally:
        db.close()


# A daily backup after the last full one is a msgstore-increment-<k>.db next to msgstore.db: a zip of row-level
# changes (whatsapp-importer/wa_increments.py). A group created or joined since the full backup is only in them,
# and without them its size is unknown and it is left out of the graph. Each is a delta on the previous backup,
# applied oldest first; one created before the full backup's newest message predates it and is skipped.
_INC_RE = re.compile(r"^msgstore-increment-(\d+)\.db$")


def increment_paths(msgstore_path) -> list:
    d = os.path.dirname(os.path.abspath(msgstore_path))
    try:
        return [os.path.join(d, f) for f in sorted(os.listdir(d)) if _INC_RE.match(f)]
    except OSError:
        return []


class IncrementUnreadable(Exception):
    """A daily increment next to msgstore.db cannot be read: what it holds would be silently missing."""


def _inc_rows(z, names, prefix, table):
    rows = []
    for n in sorted(names):
        if n.startswith(prefix):
            rows += json.loads(z.read(n)).get(table) or []
    return rows


def _read_increment_groups(path) -> dict:
    """The group-relevant tables of one increment: creation time, jid rows, chat rows, participant changes."""
    import zipfile
    try:
        with zipfile.ZipFile(path) as z:
            names = set(z.namelist())
            header = json.loads(z.read("header.json"))
            created = int((header.get("header") or {}).get("creation_date") or 0)
            if created <= 0:
                raise ValueError("no creation_date in header.json")
            deleted = []
            for n in sorted(names):
                if n.startswith("group_participant_user_deleted_"):
                    deleted += json.loads(z.read(n)).get("deleted_ids") or []
            return {"created_ms": created,
                    "jid": _inc_rows(z, names, "jid_modified_", "jid"),
                    "chat": _inc_rows(z, names, "chat_modified_", "chat"),
                    "gpu": _inc_rows(z, names, "group_participant_user_modified_", "group_participant_user"),
                    "gpu_deleted": deleted}
    except (OSError, zipfile.BadZipFile, KeyError, ValueError, TypeError, AttributeError) as exc:
        raise IncrementUnreadable(f"{os.path.basename(path)}: {exc.__class__.__name__}: {exc}") from exc


def _apply_increments(db, out, paths, tables) -> None:
    """Bring group sizes and subjects from msgstore.db up to its newest increment (in place on `out`)."""
    jid = dict(db.execute("SELECT _id, raw_string FROM jid"))
    members = {}                                       # group_participant_user._id -> group jid row
    if "group_participant_user" in tables:
        members = dict(db.execute("SELECT _id, group_jid_row_id FROM group_participant_user"))
    newest = 0
    for table in ("message", "messages"):
        if table in tables:
            newest = db.execute(f"SELECT max(timestamp) FROM {table}").fetchone()[0] or 0
            break
    incs = sorted((_read_increment_groups(p) for p in paths), key=lambda i: i["created_ms"])
    chats = {}                                         # group jid row -> (gmc, subject) from its newest chat row
    changed = set()                                    # group jid rows whose participants an increment changed
    for inc in incs:
        if inc["created_ms"] <= newest:                # a leftover from before the full backup
            continue
        jid.update({r["_id"]: r.get("raw_string") for r in inc["jid"] if "_id" in r})
        for rid in inc["gpu_deleted"]:
            changed.add(members.pop(rid, None))
        for r in inc["gpu"]:
            if "_id" in r:
                changed.add(members.get(r["_id"]))
                members[r["_id"]] = r.get("group_jid_row_id")
                changed.add(r.get("group_jid_row_id"))
        for r in inc["chat"]:
            row = r.get("jid_row_id")
            if row is not None:
                prev = chats.get(row, (None, None))
                chats[row] = (r.get("group_member_count", prev[0]), r.get("subject") or prev[1])
    counts = {}
    for g in members.values():
        counts[g] = counts.get(g, 0) + 1
    for row in (changed | set(chats)) - {None}:
        raw = str(jid.get(row) or "")
        if not raw.endswith("@g.us"):
            continue
        gid = raw.split("@", 1)[0]
        cur = out.get(gid)
        if cur is None:
            if row not in chats:
                continue                               # participants of a group that is no chat of the owner's
            cur = out[gid] = {"members": None, "subject": ""}
        gmc, subject = chats.get(row, (None, None))
        # Never smaller than the full backup knew: a group is never let in on a list that may be stale (one that
        # shrank below the limit since stays out until the next full backup).
        known = [x for x in (cur["members"], counts.get(row, 0), gmc) if isinstance(x, int) and x > 0]
        cur["members"] = max(known) if known else None
        if subject:
            cur["subject"] = subject


def norm_phone(v) -> str:
    """Same as people_registry.norm_identifier('phone'): digits; Russian trunk 8XXXXXXXXXX -> 7XXXXXXXXXX."""
    d = re.sub(r"\D", "", str(v or ""))
    if len(d) == 11 and d.startswith("8"):
        d = "7" + d[1:]
    return d


def phone_people(people_db_path, roster) -> dict:
    """phone -> {"name", "tg", "person"} for every phone / wa identifier in the people registry. The name is
    the roster's canonical name of the person's Telegram chat when they have one (the name the graph already
    uses for them), else the registry's display name."""
    db = _ro(people_db_path)
    try:
        people = {r[0]: (r[1], r[2], r[3]) for r in db.execute("SELECT id, display_name, status, merged_into FROM person")}

        def live(pid):
            for _ in range(20):                      # follow merges to the surviving record
                row = people.get(pid)
                if not row or row[1] != "merged" or not row[2]:
                    return pid
                pid = row[2]
            return pid

        tg = {}
        for kind, value, pid in db.execute("SELECT kind, value, person_id FROM identifier WHERE kind = 'tg'"):
            tg.setdefault(live(pid), []).append(str(value))
        out = {}
        for kind, value, pid in db.execute(
                "SELECT kind, value, person_id FROM identifier WHERE kind IN ('wa', 'phone') ORDER BY kind DESC"):
            pid = live(pid)
            row = people.get(pid)
            if not row or row[1] not in ("active", "merged"):
                continue
            phone = norm_phone(value)
            if not phone or phone in out:
                continue
            uids = sorted(tg.get(pid, []), key=lambda u: (str(u) not in (roster or {}), u))
            uid = uids[0] if uids else None
            entry = (roster or {}).get(uid) if uid else None
            out[phone] = {"name": (entry or {}).get("canonical") or row[0], "tg": uid, "person": pid}
        return out
    finally:
        db.close()


def build_meta(msgstore_paths, people_db_path, roster, now=None, *, previous_path=None) -> dict:
    groups = {}
    readable = 0
    for p in msgstore_paths:
        try:
            sizes = group_sizes(p)
        except sqlite3.DatabaseError as exc:
            print(f"warning: skipped unreadable WhatsApp database ({type(exc).__name__})", file=sys.stderr)
            continue
        readable += 1
        for gid, g in sizes.items():
            old = groups.get(gid)
            if old is None or (g["members"] or 0) > (old["members"] or 0):
                groups[gid] = g
    if msgstore_paths and not readable:
        raise sqlite3.DatabaseError("no readable WhatsApp database")
    if readable < len(msgstore_paths) and previous_path:
        # A missing phone might have supplied a larger count. Never admit a group
        # on a smaller partial count or use stale evidence to admit an unknown one.
        previous = load_meta(previous_path) or {}
        for gid, g in groups.items():
            old = previous.get("groups", {}).get(gid, {}).get("members")
            if g["members"] and old and old > g["members"]:
                g["members"] = old
    phones = phone_people(people_db_path, roster) if people_db_path and os.path.exists(people_db_path) else {}
    return {"generated": (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "groups": groups, "phones": phones}


def write_meta(path, meta) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)


def load_meta(path) -> dict | None:
    try:
        meta = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return meta if isinstance(meta, dict) else None


# --------------------------- notes ---------------------------

def discover_chats(wa_dir) -> list[WaChat]:
    """The primary number's chats (WhatsApp/<chat>/), then each other number's (WhatsApp/+<number>/<chat>/,
    dir_name "+<number>/<chat>")."""
    out, others = [], []
    for d in sorted(p for p in Path(wa_dir).iterdir() if p.is_dir()):
        if re.fullmatch(r"\+\d{6,15}", d.name):
            others.append(d)
            continue
        mds = sorted(str(m) for m in d.glob("*.md"))
        if mds:
            out.append(WaChat(dir_name=d.name, paths=mds))
    for acc in others:
        for d in sorted(p for p in acc.iterdir() if p.is_dir()):
            mds = sorted(str(m) for m in d.glob("*.md"))
            if mds:
                out.append(WaChat(dir_name=f"{acc.name}/{d.name}", paths=mds, account=acc.name[1:]))
    return out


def chat_key(c: WaChat) -> str:
    """The watermark key: the chat id; another number's chat with the same partner has its own."""
    key = c.chat_id or c.dir_name
    return f"+{c.account}/{key}" if c.account else key


def source_of(c: WaChat) -> str:
    """Episodes of another number are named "WhatsApp +<number> · …"."""
    return f"WhatsApp +{c.account}" if c.account else "WhatsApp"


def parse_chat(ref: WaChat) -> WaChat:
    """Merge a chat's notes (one, or one per year) into one chronological message list."""
    seen, msgs = set(), []
    for p in ref.paths:
        try:
            text = Path(p).read_text(encoding="utf-8")
        except OSError as exc:
            raise F.FeederError(f"cannot read {p}: {exc}")
        if not ref.chat_id:
            cid = _FM_CHAT_ID_RE.search(text)
            ref.chat_id = cid.group(1).strip() if cid else ""
            name = F._FM_ALIASES_RE.search(text) or F._H1_RE.search(text)
            ref.name = name.group(1).strip() if name else ref.dir_name
            kind = _KIND_RE.search(text)
            ref.kind = kind.group(1) if kind else "unknown"
        for m in F.parse_messages(text):
            key = (int(m.dt.timestamp()), m.sender, m.text)
            if key not in seen:
                seen.add(key)
                msgs.append(m)
    msgs.sort(key=lambda m: m.dt)
    ref.messages = msgs
    return ref


# --------------------------- grounding + the group rule ---------------------------

def group_verdict(chat: WaChat, meta: dict, max_members: int):
    """(take?, member count or None) for a group chat. Unknown size -> left out (owner's rule)."""
    g = (meta.get("groups") or {}).get(chat.chat_id)
    n = g.get("members") if g else None
    return (n is not None and n <= max_members), n


def ground(chat: WaChat, meta: dict, self_name: str):
    """(group_id, participant line, regrounded messages, mode) — the WhatsApp twin of feeder.ground_chat."""
    me = f"{self_name} (#me)"
    phones = meta.get("phones") or {}

    def person_label(phone, fallback):
        p = phones.get(norm_phone(phone))
        if p and p.get("tg"):
            return f"{p['name']} (#{p['tg']})"
        return f"{p['name'] if p else fallback} (#+{norm_phone(phone)})"

    if chat.kind == "private":
        phone = norm_phone(chat.chat_id)
        label = person_label(phone, chat.name or phone)
        msgs = [F._dc.replace(m, sender=(me if m.sender == self_name else label)) for m in chat.messages]
        return F._gid_sanitize(f"wa_{phone}"), f"{label}, {me}", msgs, "1to1"

    def sender(s):
        if s == self_name:
            return me
        if re.fullmatch(r"\+?\d{7,15}", s.strip()) and norm_phone(s) in phones:
            return person_label(s, s)          # a member WhatsApp knows only by number
        return s

    msgs = [F._dc.replace(m, sender=sender(m.sender)) for m in chat.messages]
    members = sorted({m.sender for m in msgs if m.sender != me})[:30]
    return F._gid_sanitize(f"wachat_{chat.chat_id or chat.dir_name}"), ", ".join(members + [me]), msgs, "group"


# --------------------------- run ---------------------------

def _build_parser():
    p = argparse.ArgumentParser(prog="whatsapp-feeder", description="Ingest WhatsApp vault notes into Graphiti.")
    p.add_argument("--all", action="store_true", help="Every chat (groups only within the size rule).")
    p.add_argument("--chats", help="Comma-separated chat folder names.")
    p.add_argument("--since", help="Only days on/after YYYY-MM-DD.")
    p.add_argument("--until", help="Only days on/before YYYY-MM-DD.")
    p.add_argument("--max-episodes", type=int, default=None, help="Cap episodes this run (cost guard).")
    p.add_argument("--max-cost", type=float, default=None, help="Cap the estimated USD this run (cost guard).")
    p.add_argument("--dry-run", action="store_true", help="Count episodes (to send, and already in the graph) and the cost, send nothing.")
    p.add_argument("--write-meta", metavar="OUT", help="HOST step: write group sizes + phone->person to OUT.")
    p.add_argument("--msgstore", action="append", default=[], help="decrypted msgstore.db (with --write-meta).")
    p.add_argument("--people-db", help="people registry DB (with --write-meta).")
    p.add_argument("--roster", help="the people roster, roster.json (with --write-meta).")
    return p


def _estimate(episodes, per_ep):
    return round(episodes * per_ep, 2)


def main(argv=None, env=None, sink=None):
    env = os.environ if env is None else env
    try:
        args = _build_parser().parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if exc.code is not None else 2

    if args.write_meta:
        roster = {}
        if args.roster:
            try:
                roster = json.loads(Path(args.roster).read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                print(f"warning: roster unreadable ({exc}); names come from the registry", file=sys.stderr)
        stores = args.msgstore
        if not stores:
            print("error: no readable --msgstore (group sizes unknown: every group would be left out)", file=sys.stderr)
            return 2
        try:
            meta = build_meta(stores, args.people_db, roster, previous_path=args.write_meta)
        except sqlite3.DatabaseError as exc:
            print(f"error: WhatsApp metadata unavailable ({type(exc).__name__})", file=sys.stderr)
            return 2
        except IncrementUnreadable as exc:
            print(f"error: a daily WhatsApp increment is unreadable ({exc}); group sizes would stop at the last full "
                  "backup", file=sys.stderr)
            return 2
        write_meta(args.write_meta, meta)
        known = sum(1 for g in meta["groups"].values() if g["members"] is not None)
        print(f"meta: {len(meta['groups'])} group(s) ({known} with a known size), {len(meta['phones'])} phone(s) "
              f"-> {args.write_meta}")
        return 0

    if not args.all and not args.chats:
        print("error: pass --chats <names> or --all (nothing ingests by default).", file=sys.stderr)
        return 2
    wa_dir = env.get("WHATSAPP_DIR") or DEFAULT_WHATSAPP_DIR
    state_file = env.get("WA_STATE_FILE") or DEFAULT_STATE_FILE
    try:
        lane = F.parse_lane(env.get("FEEDER_LANE"))       # i/K: lane i of K WhatsApp feeders side by side
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    lock_dir = env.get("FEEDER_LOCK_DIR") or str(Path(state_file).parent / "locks")
    meta = load_meta(env.get("WA_META") or DEFAULT_META)
    if meta is None:
        print("error: no WhatsApp meta (group sizes) — run --write-meta on the host first", file=sys.stderr)
        return 2
    max_members = int(env.get("WA_GRAPH_MAX_GROUP_MEMBERS") or DEFAULT_MAX_GROUP_MEMBERS)
    per_ep = float(env.get("FEEDER_COST_PER_EPISODE") or DEFAULT_COST_PER_EPISODE)
    max_msgs = int(env.get("FEEDER_MAX_MSGS") or "50")
    abort_after = int(env.get("FEEDER_ABORT_AFTER_FAILS") or "25")
    self_name = env.get("FEEDER_SELF_NAME") or F.SELF_NAME or ""
    try:
        since = F._parse_date(args.since)
        until = F._parse_date(args.until)
        if until:
            until = until.replace(hour=23, minute=59, second=59)
    except ValueError as exc:
        print(f"error: bad date (use YYYY-MM-DD): {exc}", file=sys.stderr)
        return 2

    chats = discover_chats(wa_dir)
    if args.chats:
        want = {s.strip() for s in args.chats.split(",") if s.strip()}
        chats = [c for c in chats if c.dir_name in want]
        if len(chats) != len(want):
            print(f"error: no chat folder for {sorted(want - {c.dir_name for c in chats})}", file=sys.stderr)
            return 2
    state = F.load_state(state_file)
    low_content = (env.get("FEEDER_FASTPATH") or "").strip() not in ("", "0")
    if low_content:
        from fastpath import should_extract

    # Pass 1 (light): which chats are in, and which months each still has to send. Nothing kept but names.
    left_out, todo = [], {}            # todo: month -> [chat index]
    plan = []                          # (WaChat ref, key)
    sent_before = 0                    # dry run: episodes already in the graph
    groups_seen = set()                # a group several of the owner's numbers are in is fed once
    for ref in chats:
        c = parse_chat(WaChat(dir_name=ref.dir_name, paths=ref.paths, account=ref.account))
        if c.kind != "private":
            ok, n = group_verdict(c, meta, max_members)
            if not ok:
                left_out.append(f"{c.name} ({n if n is not None else 'unknown'})")
                continue
            if c.chat_id and c.chat_id in groups_seen:
                continue
            groups_seen.add(c.chat_id)
        key = chat_key(c)
        eps = F.build_episodes(c.name, c.messages, since=since, until=until, max_msgs=max_msgs,
                               ingested_days=F.load_dayset(state, key), day_upto=F.load_dayupto(state, key),
                               source=source_of(c))
        if args.dry_run:               # what of this chat is in the graph already (memory_import.py's "done")
            sent_before += max(0, len(F.build_episodes(c.name, c.messages, since=since, until=until, max_msgs=max_msgs,
                                                       source=source_of(c))) - len(eps))
        months = {e.day[:7] for e in eps}
        if months:
            plan.append((ref, key))
            for mo in months:
                todo.setdefault(mo, []).append(len(plan) - 1)
    print(f"discovered {len(chats)} chat(s) under {wa_dir}; {len(left_out)} group(s) left out "
          f"(over {max_members} members or size unknown): {', '.join(sorted(left_out)) or 'none'}", flush=True)

    total = skipped_total = consec_fail = 0
    planned = 0
    by_month, by_kind, dry_low = {}, {True: 0, False: 0}, 0
    owns_sink = aborted = capped = False
    busy, stopped, held = 0, None, None   # see feeder.py "lanes": one feeder per namespace at a time
    import asyncio
    timeouts = (TimeoutError, asyncio.TimeoutError)
    try:
        for month in sorted(todo, reverse=True):                      # newest month first
            for idx in F.lane_order(todo[month], lane):
                if held is not None:
                    held.release()
                    held = None
                stopped = None if args.dry_run else F.stop_requested(env)   # chunks hold whole days
                if stopped:
                    raise F._StopGraceful()
                ref, key = plan[idx]
                c = parse_chat(WaChat(dir_name=ref.dir_name, paths=ref.paths, account=ref.account))
                gid, line, msgs, mode = ground(c, meta, self_name)
                if not args.dry_run:
                    held = F.namespace_lock(lock_dir, gid)
                    if held is None:
                        busy += 1
                        print(f"  busy {ref.dir_name} ({gid}): another feeder holds it; left to it", flush=True)
                        continue
                    F.reload_key(state_file, state, key)   # what another lane committed meanwhile
                lo = datetime.strptime(month + "-01", "%Y-%m-%d").replace(tzinfo=timezone.utc)
                hi = (datetime(lo.year + (lo.month == 12), lo.month % 12 + 1, 1, tzinfo=timezone.utc)
                      .timestamp() - 1)
                ingested, upto = F.load_dayset(state, key), F.load_dayupto(state, key)
                eps = F.build_episodes(c.name, msgs, since=max(lo, since) if since else lo,
                                       until=min(datetime.fromtimestamp(hi, timezone.utc), until) if until
                                       else datetime.fromtimestamp(hi, timezone.utc),
                                       max_msgs=max_msgs, ingested_days=ingested, day_upto=upto, source=source_of(c))
                room = []
                for e in eps:
                    if args.max_episodes is not None and planned >= args.max_episodes:
                        capped = True
                        break
                    if args.max_cost is not None and _estimate(planned + 1, per_ep) > args.max_cost:
                        capped = True
                        break
                    room.append(e)
                    planned += 1
                # never send part of a day: drop a trailing day the cap cut in two
                if len(room) < len(eps) and room and any(e.day == room[-1].day for e in eps[len(room):]):
                    cut = room[-1].day
                    planned -= sum(1 for e in room if e.day == cut)
                    room = [e for e in room if e.day != cut]
                if args.dry_run:
                    total += len(room)
                    by_month[month] = by_month.get(month, 0) + len(room)
                    by_kind[c.kind == "private"] += len(room)
                    if low_content:
                        dry_low += sum(1 for e in room if not should_extract(e.body, [])[0])
                    if capped:
                        break
                    continue
                if room and sink is None:
                    sink = F._make_sink(env)
                    owns_sink = True
                remaining, last, failed = {}, {}, set()
                for e in room:
                    remaining[e.day] = remaining.get(e.day, 0) + 1
                    last[e.day] = max(last.get(e.day, 0), e.ref_ts)

                def finish(day):
                    remaining[day] -= 1
                    if remaining[day] <= 0 and day not in failed:
                        ingested.add(day)
                        upto[day] = max(upto.get(day, 0), last[day])
                        F.store_dayset(state, key, ingested, upto)
                        F.save_state(state_file, state, keys=[key])

                sent = 0
                for e in room:
                    print(f"  · {e.name}", flush=True)
                    e.source_description = F.ground_source_description(mode, line, e.source_description)
                    if low_content and not should_extract(e.body, [])[0]:
                        print(f"  fastpath skip (low-content) {e.name}", flush=True)
                        skipped_total += 1
                        finish(e.day)
                        continue
                    outcome = F._attempt_episode(sink, e, gid, timeouts)
                    if outcome == "paused":       # the subscription cap: this day stays unsent; stop here
                        failed.add(e.day)
                        finish(e.day)
                        stopped = F.subscription_paused(env) or "paused by the subscription cap"
                        raise F._StopGraceful()
                    if outcome in ("ok", "timeout"):
                        sent += outcome == "ok"
                        total += outcome == "ok"
                        skipped_total += outcome == "timeout"
                        consec_fail = 0
                        finish(e.day)
                        continue
                    failed.add(e.day)
                    finish(e.day)
                    skipped_total += 1
                    consec_fail += 1
                    if consec_fail >= abort_after:
                        print(f"abort: {consec_fail} consecutive failures — likely API/credit/graph outage. "
                              "Watermark preserved; rerun to resume.", file=sys.stderr)
                        raise F._AbortBackfill()
                    time.sleep(min(30, 2 ** min(consec_fail, 5)))
                if room:
                    print(f"  {month} {ref.dir_name} ({c.kind}, {gid}): ingested {sent} of {len(room)}", flush=True)
                if capped:
                    break
            if capped:
                break
    except F._AbortBackfill:
        aborted = True
    except F._StopGraceful:
        print(f"stopping between days: {stopped}", flush=True)
    finally:
        if held is not None:
            held.release()
        if owns_sink and sink is not None:
            sink.close()

    cost = _estimate(total, per_ep)
    if aborted:
        print(f"aborted: stopped after {total} ingested / {skipped_total} skipped (circuit breaker)", file=sys.stderr)
        return 3
    left = " (cost guard reached; more to send)" if capped else ""
    if stopped:
        left += " (stopped early; more to send)"
    if busy:
        left += f" ({busy} chat-month(s) busy in another feeder)"
    if args.dry_run:
        for month in sorted(by_month, reverse=True):
            print(f"  {month}: {by_month[month]} episode(s) [dry-run]")
        print(f"  1:1 chats {by_kind[True]}, groups {by_kind[False]}; {len(plan)} chat(s) with something to send")
        if dry_low:
            print(f"  {dry_low} of them low-content (skipped without the LLM): "
                  f"~${_estimate(total - dry_low, per_ep):.2f} to the LLM")
        print(f"already: {sent_before} episode(s) in the graph")
        print(f"done: {total} episode(s) (dry-run), estimated ${cost:.2f} at ${per_ep}/episode{left}")
    else:
        print(f"done: {total} episode(s) ingested ({skipped_total} skipped), estimated ${cost:.2f}{left}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
