#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Import a standard chat export into the vault, with no live backup configured.

  scripts/import-export.py telegram <export-dir>            Telegram Desktop "Export chat history"
                                                            (result.json, or the HTML flavour)
  scripts/import-export.py whatsapp <chat.txt|chat.zip> ... WhatsApp "Export chat" (in-app)

Writes the same notes the live pipelines write (docs/VAULT_FORMAT.md):

  <vault>/Telegram/<slug>/<slug>.md      <vault>/WhatsApp/<slug>/<slug>.md

The vault is --vault, else VAULT_HOST_DIR; the name the owner's own messages are signed with is
--owner-name, else OWNER_NAME (config/instance.env). Text only: attachments become a label line
ending in "_(missing)_", exactly what the live renderers write for media they do not have.

Safe to re-run. A note this tool wrote (frontmatter "source: ...-export") is merged with the new
export, so a second, later or overlapping export adds only the messages that are not there yet. A
note it did not write is never touched: the import goes to "<slug>-Import.md" beside it, which the
feeder merges with the main note and de-duplicates. Nothing is ever deleted. --dry-run prints the
plan and writes nothing. Standard library only.
"""
import argparse
import importlib.util
import json
import os
import re
import sys
import zipfile
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or str(ROOT / "config"))
import instance_settings as settings  # noqa: E402  (docs/PACKAGING.md)

# The header every reader matches (graphiti-feeder/feeder.py _HEADER_RE). "·" is U+00B7.
HEADER_RE = re.compile(r"^\*\*(\d{4}-\d{2}-\d{2} \d{2}:\d{2}) · (.+?)\*\* *$", re.M)
SOURCE_TELEGRAM = "telegram-desktop-export"
SOURCE_WHATSAPP = "whatsapp-chat-export"
OUR_SOURCES = (SOURCE_TELEGRAM, SOURCE_WHATSAPP)
MISSING = " _(missing)_"
SPLIT_THRESHOLD = 10000


class UserError(Exception):
    """A problem the user can fix (bad path, undetectable date order, unknown owner name)."""


def _load(rel: str, name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@dataclass
class Msg:
    ts: datetime          # aware, UTC
    sender: str
    text: str = ""
    label: str = ""       # media label (no file): rendered as "<label> _(missing)_"
    order: int = 0        # tie-break inside one second (message id / line number)


@dataclass
class Chat:
    source: str           # "Telegram" | "WhatsApp"
    name: str
    kind: str             # private | group | channel
    chat_id: str          # digits, or "" when the export does not carry one
    messages: list
    slug: str = ""
    owner_messages: int = 0


# ============================================================================ rendering + merge
def clean_sender(name: str) -> str:
    """A sender must fit the header: one line, no '*' (it would end the bold run early)."""
    return " ".join(str(name or "").replace("*", "").split()) or "Unknown"


def clean_body(text: str) -> str:
    """Message text as stored. A line that itself looks like a message header would be read as a
    new message by every parser, so it is escaped with a backslash (Markdown renders it the same)."""
    lines = [ln.rstrip() for ln in str(text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    return "\n".join("\\" + ln if HEADER_RE.match(ln) else ln for ln in lines).strip()


def render_block(m: Msg) -> str:
    """One message block, the shape build-vault.py and whatsapp-render.py write."""
    b = f"**{m.ts:%Y-%m-%d %H:%M} · {m.sender}**  \n"
    if m.label:
        b += f"{m.label}{MISSING}\n"
        if m.text:
            b += "\n" + m.text + "\n"
    else:
        b += m.text + "\n"
    return b


def split_note(raw: str):
    """(preamble, [block, ...]) of an existing chat note; a block is a header line up to the next."""
    ms = list(HEADER_RE.finditer(raw))
    if not ms:
        return raw, []
    blocks = [raw[ms[i].start():(ms[i + 1].start() if i + 1 < len(ms) else len(raw))].rstrip("\n") + "\n"
              for i in range(len(ms))]
    return raw[:ms[0].start()], blocks


def merge_blocks(existing: list, new: list) -> tuple:
    """(merged, added). Keeps every existing block; adds a new block only as often as it is missing
    (two identical messages in one minute stay two, and stay two on a re-run). Chronological by the
    header minute; inside a minute existing blocks keep their order and new ones follow."""
    have = Counter(existing)
    seen: Counter = Counter()
    extra = []
    for b in new:
        seen[b] += 1
        if seen[b] > have[b]:
            extra.append(b)
    merged = sorted(existing + extra, key=lambda b: b[2:18])    # "YYYY-MM-DD HH:MM", stable
    return merged, len(extra)


def frontmatter_of(raw: str) -> dict:
    if not raw.startswith("---\n"):
        return {}
    end = raw.find("\n---", 3)
    out = {}
    for line in raw[4:end if end > 0 else 0].split("\n"):
        k, sep, v = line.partition(":")
        if sep and re.fullmatch(r"[a-z_]+", k):
            out[k] = v.strip()
    return out


def note_text(chat: Chat, source_tag: str, title: str, blocks: list) -> str:
    fm = ["---", f"tags: [{chat.source.lower()}]", 'aliases: ["' + chat.name.replace('"', "'") + '"]']
    if chat.chat_id:
        fm.append(f"chat_id: {chat.chat_id}")
    fm += [f"source: {source_tag}", "---", "", f"# {title}",
           f"\n> {chat.source} · {chat.kind} · {len(blocks)} messages · oldest first\n"]
    return "\n".join(fm + blocks)


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _notes_in(note_dir: Path, stem: str) -> dict:
    """{path: text} of '<stem>.md' and '<stem> (YYYY).md' in a chat folder."""
    out = {}
    if note_dir.is_dir():
        for p in sorted(note_dir.iterdir()):
            if p.name == f"{stem}.md" or re.fullmatch(re.escape(stem) + r" \(\d{4}\)\.md", p.name):
                out[p] = _read(p) or ""
    return out


def _ours(text: str) -> bool:
    return frontmatter_of(text).get("source") in OUR_SOURCES


def write_chat(vault: Path, chat: Chat, source_tag: str, dry_run: bool = False,
               split_threshold: int = SPLIT_THRESHOLD) -> list:
    """Write/merge one chat. Returns [(path, status, total, added)], status in
    created | updated | unchanged. Never removes a file and never rewrites a note it did not write."""
    base = vault / chat.source
    slug = chat.slug
    # another chat with the same name already lives in this folder -> keep them apart by id
    for text in _notes_in(base / slug, slug).values():
        other = frontmatter_of(text).get("chat_id", "")
        if _ours(text) and chat.chat_id and other and other != chat.chat_id:
            slug = f"{slug}_{chat.chat_id}"
            break
    note_dir = base / slug
    stem = slug
    if any(not _ours(t) for t in _notes_in(note_dir, slug).values()):
        stem = f"{slug}-Import"              # a live backup's (or hand-written) note: leave it alone
    existing = _notes_in(note_dir, stem)
    foreign = [p.name for p, t in existing.items() if not _ours(t)]
    if foreign:
        raise UserError(f"{note_dir / foreign[0]} exists and was not written by this tool; "
                        f"move it aside or import into another vault")

    msgs = sorted(chat.messages, key=lambda m: (m.ts, m.order))
    yearly = [p for p in existing if p.name != f"{stem}.md"]
    if yearly or (not existing and len(msgs) > split_threshold):
        groups = defaultdict(list)
        for m in msgs:
            groups[m.ts.year].append(m)
        targets = {note_dir / f"{stem} ({y}).md": (f"{chat.name} ({y})", groups[y]) for y in sorted(groups)}
    else:
        targets = {note_dir / f"{stem}.md": (chat.name, msgs)}

    report = []
    for path, (title, ms) in targets.items():
        old = existing.get(path)
        old_blocks = split_note(old)[1] if old is not None else []
        blocks, added = merge_blocks(old_blocks, [render_block(m) for m in ms])
        text = note_text(chat, source_tag, title, blocks)
        status = "created" if old is None else ("unchanged" if old == text else "updated")
        if status != "unchanged" and not dry_run:
            _write_atomic(path, text)
        report.append((path, status, len(blocks), added))
    return report


# ============================================================================ Telegram
def tg_slug(name: str) -> str:
    """Folder/file slug, the rule of telegram-backup/bin/backup.sh: path-unsafe characters and
    whitespace become '_', leading/trailing dots and underscores go, 60 characters at most."""
    s = re.sub(r'[/:\\",]', "_", str(name or ""))
    s = re.sub(r"[\x00-\x1f]", "", s)
    s = re.sub(r"\s+", "_", s)
    s = re.sub(r"_+", "_", s)
    s = re.sub(r"^[._]+|[._]+$", "", s)[:60]
    return s or "chat"


TG_KIND = {"personal_chat": "private", "bot_chat": "private", "saved_messages": "private",
           "private_group": "group", "private_supergroup": "group", "public_supergroup": "group",
           "private_channel": "channel", "public_channel": "channel"}


def _dur(seconds) -> str:
    try:
        d = int(round(float(seconds)))
    except (TypeError, ValueError):
        return ""
    m, s = divmod(d, 60)
    return f"{m // 60}:{m % 60:02d}:{s:02d}" if m >= 60 else f"{m}:{s:02d}"


def tg_json_label(m: dict) -> str:
    """Media label for a result.json message, in build-vault.py's vocabulary ('' = no media)."""
    def with_dur(base):
        d = _dur(m.get("duration_seconds"))
        return f"{base} · {d}" if d else base
    if m.get("photo"):
        return "🖼 Photo"
    mt = m.get("media_type")
    if mt == "voice_message":
        return with_dur("🎤 Voice message")
    if mt == "video_message":
        return with_dur("⭕ Video message")
    if mt == "video_file":
        return with_dur("🎬 Video")
    if mt == "animation":
        return "🎞 GIF"
    if mt == "sticker":
        return "🩷 Sticker"
    if mt == "audio_file":
        parts = [p for p in (m.get("performer"), m.get("title")) if p]
        return with_dur("🎵 Audio" + (" · " + " – ".join(parts) if parts else ""))
    f = m.get("file")
    if f:
        name = m.get("file_name") or ("" if str(f).startswith("(File") else os.path.basename(str(f)))
        return f"📎 {name or 'File'}"
    if m.get("location_information"):
        return "📍 Location"
    if m.get("poll"):
        return "📊 Poll"
    if m.get("contact_information"):
        return "👤 Contact"
    return ""


def _tg_ts(m: dict, tz) -> datetime | None:
    try:
        return datetime.fromtimestamp(int(m["date_unixtime"]), timezone.utc)
    except (KeyError, TypeError, ValueError):
        pass
    try:    # old exports: only a naive local time of the exporting computer
        return datetime.fromisoformat(m.get("date", "")).replace(tzinfo=tz).astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def tg_json_chat(c: dict, *, owner_name: str, self_id: int | None, self_names: set, tz, text_of,
                 fallback_ids: frozenset = frozenset()) -> Chat:
    """One result.json chat. Who is the owner, most reliable first: `self_id` (--self-id or the
    export's own personal_information); in a 1:1 chat, whoever is not the partner (the chat's id is
    the partner's user id); the ids in the settings; the display name."""
    ctype = c.get("type") or "personal_chat"
    kind = TG_KIND.get(ctype, "group")
    cid = c.get("id")
    name = c.get("name") or ("Saved Messages" if ctype == "saved_messages" else f"Chat {cid}")
    msgs, mine = [], 0
    for m in c.get("messages") or []:
        if m.get("type") != "message":
            continue                                   # service lines: joins, pins, calls
        ts = _tg_ts(m, tz)
        text, label = clean_body(text_of(m)), tg_json_label(m)
        if ts is None or not (text or label):
            continue
        fid = str(m.get("from_id") or "")
        uid = int(fid[4:]) if fid.startswith("user") and fid[4:].isdigit() else None
        frm = m.get("from")
        if ctype == "saved_messages":
            is_owner = True
        elif self_id is not None:
            is_owner = uid == self_id
        elif ctype in ("personal_chat", "bot_chat") and uid is not None:
            is_owner = uid != cid                      # a 1:1 chat's id is the partner's user id
        else:
            is_owner = uid in fallback_ids or (bool(frm) and frm.casefold() in self_names)
        mine += is_owner
        if is_owner:
            sender = owner_name
        elif kind == "private":
            sender = name
        else:
            sender = frm or ("Deleted Account" if uid else name)
        msgs.append(Msg(ts=ts, sender=clean_sender(sender), text=text, label=label, order=int(m.get("id") or 0)))
    return Chat("Telegram", name, kind, str(cid) if cid is not None else "", msgs, tg_slug(name), mine)


def tg_json_chats(path: Path, **kw) -> list:
    rj = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(rj.get("chats"), dict):              # whole-account export
        pid = (rj.get("personal_information") or {}).get("user_id")
        if kw.get("self_id") is None and isinstance(pid, int):
            kw["self_id"] = pid
        raw = rj["chats"].get("list") or []
    else:                                              # one chat
        raw = [rj]
    return [tg_json_chat(c, **kw) for c in raw if isinstance(c, dict)]


TG_HTML_LABEL = {"photo": "🖼 Photo", "video": "🎬 Video", "video_message": "⭕ Video message",
                 "voice": "🎤 Voice message", "sticker": "🩷 Sticker"}
_HTML_TITLE = re.compile(r'<div class="text bold">\s*(.*?)\s*</div>', re.S)
_HTML_NAIVE_DATE = re.compile(r"(\d{2})\.(\d{2})\.(\d{4}) (\d{2}):(\d{2}):(\d{2})")


def tg_html_chat(export_dir: Path, *, owner_name: str, self_names: set, tz, H, kind: str = "auto",
                 chat_name: str = "", chat_id: str = "") -> Chat:
    """One chat from the HTML flavour, parsed with tg-html-import.py's expressions (H)."""
    files = H.htmlfiles(str(export_dir))
    if not files:
        raise UserError(f"{export_dir}: neither result.json nor messages*.html found")
    rows, last_sender, seen, title = [], "", set(), ""
    for f in files:
        page = Path(f).read_text(encoding="utf-8", errors="replace")
        if not title:
            t = _HTML_TITLE.search(page)
            title = H.plain_text(t.group(1)) if t else ""
        for m in H.MSG.finditer(page):
            cls, mid, body = m.group(1), int(m.group(2)), m.group(3)
            if "service" in cls or mid in seen:
                continue
            seen.add(mid)
            # a forwarded message repeats from_name for the original author: look only above it
            head = body.split('class="forwarded body"', 1)[0]
            fn = H.FROM.search(head)
            sender = (H.plain_text(fn.group(1)) if fn else "") or last_sender
            last_sender = sender
            dm = H.DATE.search(body)
            stamp = dm.group(1) if dm else ""
            epoch = H.parse_date(stamp)
            if epoch:
                ts = datetime.fromtimestamp(epoch, timezone.utc)
            else:                                      # older exports: no UTC offset in the title
                nd = _HTML_NAIVE_DATE.match(stamp)
                if not nd:
                    continue
                d, mo, y, hh, mm, ss = map(int, nd.groups())
                ts = datetime(y, mo, d, hh, mm, ss, tzinfo=tz).astimezone(timezone.utc)
            tm = H.TEXT.search(body)
            rel, mkind = H.media_of(body)
            label = ""
            if mkind:
                label = TG_HTML_LABEL.get(mkind) or f"📎 {os.path.basename(rel) or 'File'}"
            text = clean_body(H.plain_text(tm.group(1)) if tm else "")
            if text or label:
                rows.append((ts, sender, text, label, mid))
    name = chat_name or title or export_dir.name
    senders = {s for _ts, s, *_ in rows if s}
    if kind == "auto":
        kind = "private" if len(senders) <= 2 and (name in senders or
                                                   all(s.casefold() in self_names for s in senders)) else "group"
    msgs, mine = [], 0
    for ts, sender, text, label, mid in rows:
        if kind == "private" and name in senders:
            is_owner = sender != name                  # in a 1:1 chat whoever is not the partner is you
        else:
            is_owner = sender.casefold() in self_names
        mine += is_owner
        shown = owner_name if is_owner else (name if kind == "private" else (sender or "Deleted Account"))
        msgs.append(Msg(ts=ts, sender=clean_sender(shown), text=text, label=label, order=mid))
    return Chat("Telegram", name, kind, chat_id, msgs, tg_slug(name), mine)


def load_telegram(src: Path, a, owner_name: str, tz) -> list:
    self_names = {n.casefold() for n in (a.self_name or [owner_name])}
    if src.is_file() and src.name.endswith(".json"):
        result, src = src, src.parent
    else:
        result = src / "result.json"
    if not src.is_dir():
        raise UserError(f"{src}: not a directory")
    if result.is_file():
        ids = frozenset(int(settings.get(k)) for k in ("TELEGRAM_EXPORT_SELF_ID", "TELEGRAM_OWNER_ID")
                        if settings.get(k).isdigit())
        D = _load("telegram-backup/bin/tg-desktop-import.py", "tg_desktop_import")
        chats = tg_json_chats(result, owner_name=owner_name, self_id=a.self_id, self_names=self_names,
                              tz=tz, text_of=D.text_of, fallback_ids=ids)
    else:
        H = _load("telegram-backup/bin/tg-html-import.py", "tg_html_import")
        kw = dict(owner_name=owner_name, self_names=self_names, tz=tz, H=H)
        subdirs = sorted(p.parent for p in src.glob("chats/chat_*/messages.html"))
        if subdirs:                                    # whole-account HTML export
            chats = [tg_html_chat(d, kind=a.kind, **kw) for d in subdirs]
        else:
            chats = [tg_html_chat(src, kind=a.kind, chat_name=a.chat_name or "",
                                  chat_id=a.chat_id or "", **kw)]
    kinds = {k.strip() for k in a.types.split(",") if k.strip()}
    wanted = [w.strip().casefold() for w in (a.chats or "").split(",") if w.strip()]
    out = []
    for c in chats:
        if c.kind not in kinds or not c.messages:
            continue
        if wanted and not any(w in c.name.casefold() or w == c.chat_id for w in wanted):
            continue
        out.append(c)
    # two chats with one name in the same run -> separate folders
    used: dict = {}
    for c in out:
        if c.slug in used and used[c.slug] != c.chat_id:
            c.slug = f"{c.slug}_{c.chat_id}" if c.chat_id else f"{c.slug}_{len(used)}"
        used[c.slug] = c.chat_id
    return out


# ============================================================================ WhatsApp
_WA_TIME = r"\d{1,2}[:.]\d{2}(?:[:.]\d{2})?(?: ?[APap]\.? ?[Mm]\.?)?"
_WA_DATE = r"\d{1,4}[./-]\d{1,2}[./-]\d{1,4}"
# iOS:      [12/31/23, 10:15:02 PM] Name: text
# Android:  31/12/2023, 22:15 - Name: text
_WA_IOS = re.compile(rf"^(\u200e?)\[({_WA_DATE}),? ({_WA_TIME})\] (.*)$")
_WA_ANDROID = re.compile(rf"^(\u200e?)({_WA_DATE}),? ({_WA_TIME}) - (.*)$")
_WA_ATTACHED = re.compile(r"<attached: ([^>]+)>")
_WA_FILE_ATTACHED = re.compile(r"^(.+?) \(file attached\)$")
# A body WhatsApp put in angle brackets in the phone's language ("<Media omitted>"): a placeholder.
_WA_PLACEHOLDER = re.compile(r"^<[^<>:/]+>$")
_WA_EDITED = re.compile(r"(?<=\S)\s*\u200e<[^<>:]+>$")  # iOS: a marked "<...>" note after the text (edited)
_QUOTES_OPEN = "\"“„«"
_QUOTES_CLOSE = "\"”“»"


def _unbalanced_quote(s: str) -> bool:
    """A sender part with an opening quote it does not close: the quoted group subject of a system
    line ('X changed the subject to "A: B"') was cut at its own ': '. A name never is."""
    straight = s.count('"')
    curly_open = sum(s.count(c) for c in _QUOTES_OPEN if c != '"')
    curly_close = sum(s.count(c) for c in _QUOTES_CLOSE if c not in ('"', "“"))
    return straight % 2 == 1 or curly_open > curly_close


def wa_media_notices(entries: list) -> set:
    """The bodies of iOS 'media omitted' lines of this export, told apart from WhatsApp's other
    notices without reading them: WhatsApp writes them as '<kind> <same word>' ("image omitted",
    "audio omitted"), so among the distinct marked notices they are the ones that share their last
    word while their first words differ ("Missed voice call"/"Missed video call" share both)."""
    notices = set()
    for _date, _time, rest, marked, _n in entries:
        sender, sep, text = rest.partition(": ")
        if sep and text.startswith("\u200e") and "\n" not in text:
            body = text.replace("\u200e", "").strip()
            if body and not _WA_ATTACHED.search(body):
                notices.add(body)
    by_last: dict = defaultdict(set)
    for b in notices:
        words = b.split()
        if len(words) >= 2:
            by_last[words[-1].casefold()].add(b)
    out = set()
    for group in by_last.values():
        firsts = [g.split()[0].casefold() for g in group]
        if len(group) >= 2 and len(set(firsts)) == len(firsts):
            out |= group
    return out


def wa_chat_name(path: Path, names=(), siblings=()) -> str:
    """The chat's name. WhatsApp writes it into the export's file name ('WhatsApp Chat with
    <name>.txt', 'WhatsApp Chat - <name>.zip', in the phone's language), so it is the end of the
    file name (or of the folder of a bare '_chat.txt'):
      * the longest of `names` (the export's senders, the sender of its first notice) it ends with;
      * else what is left after the part every sibling export's name shares ("WhatsApp Chat with ");
      * else what follows the template's connecting word or dash (_wa_after_template);
    '' when none says."""
    stems = ([path.stem] if path.stem != "_chat" else []) + [path.parent.name]
    for stem in stems:
        hits = [n for n in names if n and stem.strip().endswith(n)
                and (len(stem.strip()) == len(n) or not stem.strip()[-len(n) - 1].isalnum())]
        if hits:
            return max(hits, key=len)
    others = {_wa_stem(Path(s)) for s in siblings} - {""}
    own = _wa_stem(path)
    if own and len(others) >= 2 and own in others:
        prefix = os.path.commonprefix(sorted(others))
        cut = len(prefix) - len(prefix.split()[-1]) if prefix and not prefix[-1].isspace() else len(prefix)
        if "WhatsApp" in prefix[:cut] and own[cut:].strip():
            return own[cut:].strip(" -")
    for stem in stems:
        name = _wa_after_template(stem.strip())
        if name:
            return name
    return ""


def _wa_after_template(stem: str) -> str:
    """The name in one export's file name, from the shape of WhatsApp's template alone: after the
    word holding "WhatsApp", past its " - " or up to its first lower-case connecting word
    ("WhatsApp Chat with <name>", "WhatsApp Chat - <name>", "Чат WhatsApp с <name>")."""
    words = stem.split(" ")
    at = next((i for i, w in enumerate(words) if "WhatsApp" in w), None)
    if at is None:
        return ""
    for i in range(at + 1, len(words) - 1):
        w = words[i]
        if w in ("-", "\u2013", "\u2014") or (w[:1].islower() and w.isalpha()):
            return " ".join(words[i + 1:]).strip()
    return ""


def _wa_stem(p: Path) -> str:
    return (p.stem if p.stem != "_chat" else p.parent.name).strip()


def wa_read(path: Path) -> str:
    """The chat text of a .txt export or of the .txt inside a .zip export."""
    if path.suffix.lower() == ".zip":
        with zipfile.ZipFile(path) as z:
            names = [n for n in z.namelist() if n.lower().endswith(".txt") and not n.endswith("/")]
            if not names:
                raise UserError(f"{path}: no .txt chat file inside the archive")
            pick = next((n for n in names if os.path.basename(n) == "_chat.txt"), names[0])
            return z.read(pick).decode("utf-8-sig", errors="replace")
    return path.read_text(encoding="utf-8-sig", errors="replace")


def wa_lines(text: str) -> list:
    """[(date, time, rest, marked, lineno)] — one entry per message, continuation lines joined.
    `marked` = the entry begins with U+200E (iOS marks what WhatsApp itself wrote)."""
    out = []
    for n, raw in enumerate(text.replace("\r\n", "\n").replace("\r", "\n").split("\n")):
        line = raw.replace("\u202f", " ").replace("\u00a0", " ")
        m = _WA_IOS.match(line) or _WA_ANDROID.match(line)
        if m:
            out.append([m.group(2), m.group(3), m.group(4), bool(m.group(1)), n])
        elif out:
            out[-1][2] += "\n" + line
    return out


def wa_date_order(dates: list) -> str:
    """'dmy' | 'mdy' | 'ymd' for the export's date strings. Decided by a component that can only
    be a day (> 12); when no date has one, by which reading keeps the chat in chronological order.
    Raises when the export does not say (then pass --date-order)."""
    parts = [tuple(int(x) for x in re.split(r"[./-]", d)) for d in dates]
    if not parts:
        raise UserError("no dated message lines found — is this a WhatsApp chat export?")
    if all(len(str(p[0])) == 4 or p[0] > 31 for p in parts):
        return "ymd"
    first_big = any(p[0] > 12 for p in parts)
    second_big = any(p[1] > 12 for p in parts)
    if first_big != second_big:
        return "dmy" if first_big else "mdy"
    if not first_big:
        def descents(order):
            seq = [((p[2], p[1], p[0]) if order == "dmy" else (p[2], p[0], p[1])) for p in parts]
            return sum(1 for a, b in zip(seq, seq[1:]) if b < a)
        d, m = descents("dmy"), descents("mdy")
        if d != m:
            return "dmy" if d < m else "mdy"
    raise UserError("cannot tell day/month order from the dates in this export "
                       "(every date reads both ways) — pass --date-order dmy or --date-order mdy")


def wa_datetime(date: str, time: str, order: str, tz) -> datetime | None:
    a, b, c = (int(x) for x in re.split(r"[./-]", date))
    y, mo, d = (a, b, c) if order == "ymd" else ((c, b, a) if order == "dmy" else (c, a, b))
    if y < 100:
        y += 2000
    t = re.match(r"(\d{1,2})[:.](\d{2})(?:[:.](\d{2}))?(?: ?([APap])\.? ?[Mm]\.?)?$", time)
    hh, mm, ss = int(t.group(1)), int(t.group(2)), int(t.group(3) or 0)
    if t.group(4):
        hh = hh % 12 + (12 if t.group(4).lower() == "p" else 0)
    try:
        return datetime(y, mo, d, hh, mm, ss, tzinfo=tz).astimezone(timezone.utc)
    except ValueError:
        return None


def wa_message(rest: str, marked: bool, media_label, media_notices=frozenset()) -> tuple | None:
    """(sender, text, label) of one entry, or None for a line WhatsApp wrote itself. Told by its
    shape: no "Name: " part (Android), the U+200E mark (iOS), a cut quoted subject."""
    sender, sep, text = rest.partition(": ")
    if not sep or "\n" in sender or _unbalanced_quote(sender):
        return None                                    # no "Name: " part = a system line
    sender = sender.replace("\u200e", "").strip()
    wa_wrote = marked or text.startswith("\u200e")     # iOS: an attachment placeholder or a notice
    text = _WA_EDITED.sub("", text).replace("\u200e", "").strip()
    label = ""
    first, _, tail = text.partition("\n")
    att = _WA_ATTACHED.search(text)
    fa = _WA_FILE_ATTACHED.match(first)
    if att:
        fn = att.group(1).strip()
        text = (text[:att.start()] + text[att.end():]).strip()
    elif fa:
        fn, text = fa.group(1).strip(), tail.strip()
    elif first in media_notices or (not wa_wrote and _WA_PLACEHOLDER.match(first)):
        fn, text = "", tail.strip()
        label = "📎 Media"
    elif wa_wrote or text == "null":                   # "null": Android's view-once media
        return None
    else:
        fn = ""
    if (att or fa) and fn:
        ext = fn.rsplit(".", 1)[-1].lower() if "." in fn else ""
        label = media_label("", ext, fn)
    if not sender or not (text or label):
        return None
    return sender, clean_body(text), label


def wa_chat(path: Path, *, owner_name: str, me_names: set, tz, media_label, slugify, chat_name: str = "",
            chat_id: str = "", kind: str = "auto", date_order: str = "auto", allow_no_owner: bool = False,
            siblings=()) -> Chat:
    entries = wa_lines(wa_read(path))
    order = date_order if date_order != "auto" else wa_date_order([e[0] for e in entries])
    notices = wa_media_notices(entries)
    rows = []
    for date, time, rest, marked, n in entries:
        got = wa_message(rest, marked, media_label, notices)
        ts = wa_datetime(date, time, order, tz) if got else None
        if got and ts:
            rows.append((ts, n) + got)
    if not rows:
        raise UserError(f"{path}: no messages parsed")
    first = entries[0][2].partition(": ") if entries else ("", "", "")
    notice_sender = first[0].replace("\u200e", "").strip() if first[1] and first[2].startswith("\u200e") else ""
    named = chat_name or wa_chat_name(path, {r[2] for r in rows} | ({notice_sender} - {""}), siblings)
    name = named or (path.parent.name if path.stem == "_chat" else path.stem)
    if not named:
        print(f"  note: no chat name in the file name {path.name!r}; using {name!r} — "
              f"pass --chat-name to set it", file=sys.stderr)
    senders = {r[2] for r in rows}
    mine = {s for s in senders if s.casefold() in me_names}
    if kind == "auto":
        kind = "private" if (len(senders) <= 2 and name in senders) or (senders == mine and len(senders) == 1) \
            else "group"
    if kind == "private" and name in senders:
        mine = senders - {name}                        # in a 1:1 chat whoever is not the partner is you
    if not mine and not (kind == "private" and senders == {name}) and not allow_no_owner:
        raise UserError(
            f"{path}: cannot tell which sender is you. Senders in this export: "
            + ", ".join(sorted(senders)) + ". Pass --me \"<your name as it appears above>\""
            + ("" if named else " and --chat-name \"<the chat's name>\"")
            + " (or --allow-no-owner if you never wrote in this chat).")
    if not chat_id and re.fullmatch(r"\+?[\d ()\-]{7,20}", name):
        chat_id = re.sub(r"\D", "", name)              # an unsaved contact: the name is the number
    msgs = []
    for ts, n, sender, text, label in rows:
        shown = owner_name if sender in mine else (name if kind == "private" else sender)
        msgs.append(Msg(ts=ts, sender=clean_sender(shown), text=text, label=label, order=n))
    return Chat("WhatsApp", name, kind, re.sub(r"\D", "", chat_id), msgs, slugify(name),
                sum(1 for r in rows if r[2] in mine))


def load_whatsapp(inputs: list, a, owner_name: str, tz) -> list:
    W = _load("scripts/whatsapp-render.py", "whatsapp_render")
    me = [n for n in (a.me or [owner_name, settings.get("OWNER_FIRST_NAME")]) if n]
    files = []
    for p in inputs:
        p = Path(p)
        if p.is_dir():
            files += sorted(q for q in p.iterdir() if q.suffix.lower() in (".txt", ".zip"))
        elif p.is_file():
            files.append(p)
        else:
            raise UserError(f"{p}: no such file")
    if not files:
        raise UserError("no .txt or .zip chat export found")
    if len(files) > 1 and (a.chat_name or a.chat_id):
        raise UserError("--chat-name/--chat-id describe one chat: pass one export at a time")
    return [wa_chat(f, owner_name=owner_name, me_names={n.casefold() for n in me}, tz=tz,
                    media_label=W.media_label, slugify=W.slugify, chat_name=a.chat_name or "",
                    chat_id=a.chat_id or "", kind=a.kind, date_order=a.date_order,
                    allow_no_owner=a.allow_no_owner, siblings=files) for f in files]


# ============================================================================ CLI
def _tz(name: str):
    if not name or name.upper() == "UTC":
        return timezone.utc
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        raise UserError(f"unknown time zone {name!r} (use an IANA name such as Europe/London)")


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="source", required=True)

    def common(p):
        p.add_argument("--vault", help="vault directory (default: VAULT_HOST_DIR)")
        p.add_argument("--owner-name", help="name your own messages are signed with (default: OWNER_NAME)")
        p.add_argument("--tz", help="time zone of export times that carry none (default: OWNER_TZ, else UTC)")
        p.add_argument("--dry-run", action="store_true", help="print what would be written; write nothing")
        p.add_argument("--split-threshold", type=int, default=SPLIT_THRESHOLD,
                       help="a NEW chat with more messages than this gets one note per year")

    t = sub.add_parser("telegram", help='Telegram Desktop "Export chat history" (JSON or HTML)')
    t.add_argument("export", help="the export folder (holds result.json or messages.html)")
    t.add_argument("--self-id", type=int, help="your Telegram user id. Default: the export's own "
                   "personal_information; in a 1:1 chat whoever is not the partner; else "
                   "TELEGRAM_EXPORT_SELF_ID / TELEGRAM_OWNER_ID; else the display name")
    t.add_argument("--self-name", action="append", help="your display name in the export, when there "
                   "is no id to go by (HTML; group JSON without ids). Repeatable. Default: the owner name")
    t.add_argument("--chats", help="only chats whose name contains one of these (comma-separated)")
    t.add_argument("--types", default="private,group", help="kinds to import: private,group,channel")
    t.add_argument("--kind", default="auto", choices=["auto", "private", "group", "channel"],
                   help="HTML only: the chat's kind when it cannot be told from the senders")
    t.add_argument("--chat-name", help="HTML, one chat: override the chat name")
    t.add_argument("--chat-id", help="HTML, one chat: the partner's user id (the HTML has none)")
    common(t)

    w = sub.add_parser("whatsapp", help='WhatsApp "Export chat" .txt or .zip')
    w.add_argument("export", nargs="+", help=".txt / .zip exports, or a folder of them")
    w.add_argument("--me", action="append", help="your name as it appears in the export. Repeatable. "
                   "Default: OWNER_NAME and OWNER_FIRST_NAME")
    w.add_argument("--chat-name", help="the chat's name (default: from the file name)")
    w.add_argument("--chat-id", help="the partner's phone number, digits (the export has none)")
    w.add_argument("--kind", default="auto", choices=["auto", "private", "group"])
    w.add_argument("--date-order", default="auto", choices=["auto", "dmy", "mdy", "ymd"])
    w.add_argument("--allow-no-owner", action="store_true", help="import even if none of the senders is you")
    common(w)
    return ap


def main(argv=None) -> int:
    a = _parser().parse_args(argv)
    try:
        owner = a.owner_name or settings.get("OWNER_NAME")
        if not owner:
            raise UserError("set OWNER_NAME in config/instance.env or pass --owner-name")
        vault_s = a.vault or settings.get("VAULT_HOST_DIR")
        if not vault_s:
            raise UserError("set VAULT_HOST_DIR in config/instance.env or pass --vault")
        vault = Path(vault_s)
        if not vault.is_dir():
            raise UserError(f"vault directory {vault} does not exist (create it, or fix --vault)")
        tz = _tz(a.tz or settings.get("OWNER_TZ") or "UTC")
        if a.source == "telegram":
            chats, tag = load_telegram(Path(a.export), a, owner, tz), SOURCE_TELEGRAM
        else:
            chats, tag = load_whatsapp(a.export, a, owner, tz), SOURCE_WHATSAPP
        if not chats:
            raise UserError("nothing to import (no chat of the requested kinds with messages)")
        totals = Counter()
        for c in chats:
            for path, status, total, added in write_chat(vault, c, tag, a.dry_run, a.split_threshold):
                totals[status] += 1
                print(f"{'would be ' if a.dry_run and status != 'unchanged' else ''}{status}: "
                      f"{path.relative_to(vault)}  ({c.kind}; {total} messages, {added} new; "
                      f"{c.owner_messages} of this export's {len(c.messages)} are yours)")
            if c.messages and not c.owner_messages and c.kind != "channel":
                print(f"  note: no message in {c.name!r} was recognised as yours — check "
                      f"{'--self-id/--self-name' if a.source == 'telegram' else '--me'}", file=sys.stderr)
        print(("dry run, nothing written — " if a.dry_run else "")
              + ", ".join(f"{n} {s}" for s, n in sorted(totals.items())) + f" under {vault / chats[0].source}")
        return 0
    except UserError as e:
        print(f"import-export: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
