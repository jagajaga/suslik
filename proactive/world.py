# SPDX-License-Identifier: AGPL-3.0-only
"""Read-only views over the owner's data: calendar, recorded meetings, Telegram and WhatsApp chats.

Pure parsing helpers are separated from file access so they can be unit-tested.
"""
import json
import re
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import common as C

MSG_HEAD = re.compile(r"^\*\*(\d{4}-\d{2}-\d{2} \d{2}:\d{2}) · (.+?)\*\*\s*$")
HEAD_ANY = re.compile(r"^\*\*(\d{4}-\d{2}-\d{2} \d{2}:\d{2}) · (.+?)\*\*", re.M)
SERVICE_TG = {"777000", "454000", "42777"}


def telegram_bots(root: Path | None = None) -> set[str]:
    """Private chats whose other side is a bot, by Telegram's protocol rather than its name: only a bot can
    attach a reply markup (buttons, a keyboard) to a message it sends. Read from the backup's raw messages
    (TELEGRAM_BACKUP_DIR/data/messages/<chat id>__<name>/*.json): an incoming message of the chat itself
    (not forwarded, not sent through an inline bot) that carries one."""
    base = root or Path(C.settings.get("TELEGRAM_BACKUP_DIR") or "/nonexistent") / "data" / "messages"
    out: set[str] = set()
    if not base.is_dir():
        return out
    for d in base.iterdir():
        cid = d.name.split("__", 1)[0]
        if not cid.isdigit() or cid in out:
            continue
        for f in sorted(d.glob("*.json")):
            try:
                blob = f.read_bytes()
                if b"ReplyMarkup" not in blob:
                    continue
                msgs = json.loads(blob).get("messages") or []
            except (OSError, ValueError, AttributeError):
                continue
            if any(_from_bot(m.get("raw")) for m in msgs if isinstance(m, dict)):
                out.add(cid)
                break
    return out


def _from_bot(raw) -> bool:
    if not isinstance(raw, dict) or raw.get("Out") or not raw.get("ReplyMarkup"):
        return False
    fwd = raw.get("FwdFrom") or {}
    return not raw.get("FromID") and not raw.get("ViaBotID") and not (fwd.get("FromID") or fwd.get("FromName") or fwd.get("Date"))


# --------------------------------------------------------------------------- calendar
def upcoming_events() -> list[dict]:
    out = []
    try:
        with open(C.DATA / "calendar-upcoming.jsonl", encoding="utf-8") as f:
            for line in f:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    pass
    except OSError:
        C.log("calendar-upcoming.jsonl missing — run calendar-export.py")
    return out


def norm_title(t: str) -> str:
    t = re.sub(r"^\[pending\]\s*", "", (t or "").strip(), flags=re.I)
    t = re.sub(r"\s*\|\s*partiful\s*$", "", t, flags=re.I)
    return re.sub(r"\s+", " ", t).strip()


def past_calendar_contacts(max_attendees: int = 25) -> dict[str, list[tuple]]:
    """email -> sorted [(date, attendee count)] of past calendar events shared with them."""
    out: dict[str, set] = defaultdict(set)
    for path in (C.DATA / "calendar-events.jsonl", C.DATA / "calendar-upcoming.jsonl"):
        try:
            f = open(path, encoding="utf-8")
        except OSError:
            continue
        with f:
            for line in f:
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                att = [a.lower() for a in ev.get("attendees") or []]
                if 2 <= len(att) <= max_attendees and ev.get("self_response") != "declined":
                    for a in att:
                        out[a].add((str(ev.get("start") or "")[:10], len(att)))
    return {k: sorted(v) for k, v in out.items()}


# --------------------------------------------------------------------------- meetings
def vault_rel(p: str) -> str:
    p = p or ""
    for pre in ("/vault/", str(C.VAULT) + "/"):
        if p.startswith(pre):
            return p[len(pre):]
    return p


def meeting_people(meta: dict, voices: dict) -> list[str]:
    """Registry ids of the non-owner participants: calendar attendees + recognised voices."""
    reg = C.registry()
    me = C.owner()["id"]
    ids = []
    cal = meta.get("calendar") if isinstance(meta.get("calendar"), dict) else {}
    for a in cal.get("attendees") or []:
        email = (a.get("email") if isinstance(a, dict) else str(a)) or ""
        pid = reg.by_identifier("email", email) if email else None
        if pid and pid != me and pid not in ids:
            ids.append(pid)
    for s in (voices.get("speakers") or {}).values():
        v = s.get("person") if isinstance(s, dict) else None
        if v and v != "owner":
            pid = reg.by_identifier("voice", v)
            if pid and pid != me and pid not in ids:
                ids.append(pid)
    return ids


def owner_speakers(voices: dict, summary: dict, owner_aliases) -> list[int]:
    """Speaker numbers that are the owner (voice match, else the summary's name)."""
    out = set()
    for k, s in (voices.get("speakers") or {}).items():
        if isinstance(s, dict) and s.get("person") == "owner" and str(k).isdigit():
            out.add(int(k))
    al = {a.lower() for a in owner_aliases}
    for s in summary.get("speakers") or []:
        if str(s.get("name", "")).strip().lower() in al and isinstance(s.get("speaker"), int):
            out.add(s["speaker"])
    return sorted(out)


def load_meeting(job_dir: Path) -> dict | None:
    meta = C.read_json(job_dir / "meta.json", None)
    if not meta or meta.get("status") != "done":
        return None
    summary = C.read_json(job_dir / "summary.json", None)
    if not summary:
        return None
    voices = C.read_json(job_dir / "voices.json", {})
    res = meta.get("result") or {}
    cal = meta.get("calendar") if isinstance(meta.get("calendar"), dict) else {}
    return {"id": meta.get("id") or job_dir.name, "sha": meta.get("sha256") or "",
            "start": meta.get("meeting_start") or "", "date": (meta.get("meeting_start") or "")[:10],
            "received_at": meta.get("received_at") or 0, "title": summary.get("title") or res.get("title") or "",
            "description": summary.get("description") or "", "decisions": summary.get("decisions") or [],
            "action_items": summary.get("action_items") or [], "speakers": summary.get("speakers") or [],
            "calendar_title": cal.get("title") or "", "attendees": cal.get("attendees") or [],
            "note": vault_rel(res.get("note") or ""), "voices": voices, "meta": meta, "summary": summary,
            "sent": (job_dir / "telegram.json").exists()}


def all_meetings() -> list[dict]:
    out = []
    base = C.MSYNC / "jobs"
    if not base.is_dir():
        return out
    for d in sorted(base.iterdir()):
        if d.is_dir():
            try:
                m = load_meeting(d)
            except Exception as e:  # one broken job must not sink the run
                C.log("meeting " + d.name + ": " + str(e))
                continue
            if m:
                out.append(m)
    return out


# --------------------------------------------------------------------------- Telegram
def parse_messages(text: str) -> list[dict]:
    """Vault chat note body -> [{'at': 'YYYY-MM-DD HH:MM', 'sender', 'text'}] in file order."""
    out, cur = [], None
    for line in text.split("\n"):
        m = MSG_HEAD.match(line)
        if m:
            if cur:
                cur["text"] = cur["text"].strip()
                out.append(cur)
            cur = {"at": m.group(1), "sender": m.group(2).strip(), "text": ""}
        elif cur is not None:
            cur["text"] += line.rstrip() + "\n"
    if cur:
        cur["text"] = cur["text"].strip()
        out.append(cur)
    return out


def _frontmatter(head: str) -> dict:
    if not head.startswith("---"):
        return {}
    end = head.find("\n---", 3)
    fm = head[3:end if end > 0 else len(head)]
    out = {}
    for line in fm.split("\n"):
        m = re.match(r"^([a-z_]+):\s*(.*)$", line)
        if m:
            out[m.group(1)] = m.group(2).strip().strip('"')
    return out


def telegram_chats() -> dict[str, dict]:
    """Private chats: chat_id -> {'title', 'main': Path, 'files': [Path]} (main = the live export)."""
    base = C.VAULT / "Telegram"
    chats: dict[str, dict] = {}
    if not base.is_dir():
        return chats
    for p in sorted(base.rglob("*.md")):
        try:
            with open(p, "rb") as f:
                head = f.read(2048).decode("utf-8", "replace")
        except OSError:
            continue
        fm = _frontmatter(head)
        cid = fm.get("chat_id", "")
        if not cid.isdigit():
            continue                                   # groups/channels have negative ids
        c = chats.setdefault(cid, {"title": "", "main": None, "files": []})
        c["files"].append(p)
        restored = "-Restored" in p.stem
        # an extra account's note (Telegram/_<label>/) never replaces the default account's as "main"
        extra = p.relative_to(base).parts[0].startswith("_")
        main_extra = c["main"] is not None and c["main"].relative_to(base).parts[0].startswith("_")
        if not restored and (c["main"] is None or (p.stem == p.parent.name and (main_extra or not extra))):
            c["main"] = p
            c["title"] = (fm.get("aliases", "").strip("[]").strip('"') or p.parent.name)
    for c in chats.values():
        if c["main"] is None:
            c["main"] = sorted(c["files"])[-1]
        if not c["title"]:
            c["title"] = c["main"].parent.name
    return chats


def read_tail(p: Path, n: int) -> str:
    with open(p, "rb") as f:
        f.seek(0, 2)
        size = f.tell()
        f.seek(max(0, size - n))
        data = f.read().decode("utf-8", "replace")
    if size > n:                                       # drop the partial first message
        i = data.find("\n**")
        data = data[i + 1:] if i >= 0 else ""
    return data


def recent_telegram(chat: dict, since: str, tail_bytes: int = 400_000) -> list[dict]:
    """Messages at or after `since` ('YYYY-MM-DD HH:MM') from the live note (oldest first)."""
    try:
        msgs = parse_messages(read_tail(chat["main"], tail_bytes))
    except OSError:
        return []
    return [m for m in msgs if m["at"] >= since]


def last_messages(chat: dict, n: int = 20) -> list[dict]:
    try:
        return parse_messages(read_tail(chat["main"], 60_000))[-n:]
    except OSError:
        return []


def monthly_counts(chat: dict, owner_names: set) -> dict[str, list[int]]:
    """'YYYY-MM' -> [messages by owner, messages by them] over every file of the chat."""
    out: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    seen = set()
    for p in chat["files"]:
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for m in HEAD_ANY.finditer(text):
            key = (m.group(1), m.group(2))
            if key in seen:                            # restored + live files overlap
                continue
            seen.add(key)
            out[m.group(1)[:7]][0 if m.group(2).strip() in owner_names else 1] += 1
    return dict(out)


# --------------------------------------------------------------------------- WhatsApp
WA_FILE = Path(C.settings.get("PROJECT_ROOT") or C.ROOT) / "whatsapp-importer" / "data" / "whatsapp-messages.jsonl"
_TS = re.compile(r'"ts": (\d+)')


def whatsapp_messages(since_ts: float | None = None, private_only: bool = True):
    """Yield WhatsApp message dicts (optionally only ts >= since_ts)."""
    path = Path(str(C.ROOT / "whatsapp-importer" / "data" / "whatsapp-messages.jsonl"))
    if not path.exists():
        path = WA_FILE
    try:
        f = open(path, encoding="utf-8")
    except OSError:
        return
    with f:
        for line in f:
            if since_ts is not None:
                m = _TS.search(line)
                if not m or int(m.group(1)) < since_ts:
                    continue
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if private_only and r.get("chat_type") != "private":
                continue
            if not r.get("jid") or str(r.get("jid")).startswith("0000"):
                continue
            yield r


def wa_at(r: dict) -> str:
    return datetime.fromtimestamp(int(r.get("ts") or 0), timezone.utc).strftime("%Y-%m-%d %H:%M")


def wa_person(jid: str) -> str | None:
    digits = re.sub(r"\D", "", jid.split("@")[0])
    reg = C.registry()
    return reg.by_identifier("phone", digits) or reg.by_identifier("wa", digits)
