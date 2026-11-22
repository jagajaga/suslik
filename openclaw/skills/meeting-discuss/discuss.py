# SPDX-License-Identifier: AGPL-3.0-only
"""Meeting Sync recordings opened from the app ("Discuss in Telegram") for a conversation.

The app asks the server to open a Telegram topic for the recordings (context posted in it), then opens
the bot chat; the ``meeting-discuss-context`` hook (openclaw/hooks) loads that topic's recordings into
every turn in it with ``discuss.py context <topic>``. Older apps open the bot with ``/start rec_<recording>``
(one recording) or ``/start d_<handle>`` (several), handed to the same server endpoint; if the link cannot
be used, the server posts a message ending ``ref: discuss-<handle>``.

    discuss.py open "<the user's message>" [--topic N]   open the discussion in its own Telegram topic
                                                          (or, with --topic, right in topic N)
    discuss.py thread <topic id>                what a discussion topic is about: titles, people, summaries
    discuss.py context <topic id>               the same as a context block for the meeting-discuss-context hook
                                                (prints nothing for a topic that is not a discussion)
    discuss.py transcript <recording-id> [--grep WORD]... [--from MM:SS] [--to MM:SS] [--max-chars N]
    discuss.py parse "<text>"                   the payload found in a message (for checks)

Python 3.11 standard library only (it runs inside the gateway container).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request

TOKEN_FILE = "/home/node/.config/openclaw/meeting-sync-token"
_START = re.compile(r"(?:^|\s)/start(?:@\w+)?\s+([A-Za-z0-9_-]{1,64})(?=\s|$)")
_REF = re.compile(r"\bref:\s*discuss-([A-Za-z0-9]{10})\b")
_VALID = re.compile(r"^(?:rec_[A-Za-z0-9-]{8,60}|d_[A-Za-z0-9]{10})$")
_BARE = re.compile(r"(?:^|\s)((?:rec_[A-Za-z0-9-]{8,60})|(?:d_[A-Za-z0-9]{10}))(?=\s|$)")
MAX_CHARS = 60000


class Failure(Exception):
    """Printed as one '⚠️' line; the agent must not pretend it has the recordings."""


def find_payload(text: str) -> str | None:
    """The discussion payload in a message: '/start <payload>', 'ref: discuss-<id>' or a bare rec_/d_ token."""
    text = text or ""
    for rx, fmt in ((_START, "{}"), (_REF, "d_{}"), (_BARE, "{}")):
        m = rx.search(text)
        if m:
            p = fmt.format(m.group(1))
            if _VALID.fullmatch(p):  # also a valid Telegram start parameter (≤ 64 of [A-Za-z0-9_-])
                return p
    return None


def _config_value(key: str) -> str | None:
    if os.environ.get(key):
        return os.environ[key]
    cfg = os.environ.get("MYBOT_CONFIG_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..", "config")
    sys.path.insert(0, cfg)
    try:
        import instance_settings  # type: ignore
        return instance_settings.get(key)
    except Exception:  # noqa: BLE001 - reported below as missing configuration
        return None
    finally:
        sys.path.remove(cfg)


def settings() -> tuple[str, str]:
    base = _config_value("MEETING_SYNC_URL")
    if not base:
        raise Failure("Meeting Sync address missing (MEETING_SYNC_URL)")
    path = os.environ.get("MEETING_SYNC_TOKEN_FILE", TOKEN_FILE)
    try:
        with open(path, encoding="utf-8") as fh:
            token = fh.read().strip()
    except OSError:
        raise Failure(f"Meeting Sync token missing ({path})")
    return base.rstrip("/"), token


def fetch(path: str) -> dict:
    """GET a Meeting Sync API path as JSON (tests replace this)."""
    return _request(path)


def post(path: str, body: dict) -> dict:
    """POST JSON to a Meeting Sync API path (tests replace this)."""
    return _request(path, body)


def _request(path: str, body: dict | None = None) -> dict:
    base, token = settings()
    headers = {"Authorization": f"Bearer {token}"}
    data = None
    if body is not None:
        data, headers["Content-Type"] = json.dumps(body).encode("utf-8"), "application/json"
    req = urllib.request.Request(base + path, data=data, headers=headers, method="GET" if data is None else "POST")
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read().decode("utf-8")).get("detail")
        except Exception:  # noqa: BLE001
            detail = None
        raise Failure(f"Meeting Sync said {e.code}: {detail or e.reason}")
    except (urllib.error.URLError, TimeoutError, ValueError) as e:
        raise Failure(f"Meeting Sync is unreachable: {e}")


def clock(seconds: float) -> str:
    s = int(seconds or 0)
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def parse_clock(text: str) -> float:
    parts = [float(p) for p in text.strip().split(":")]
    if not 1 <= len(parts) <= 3:
        raise ValueError(text)
    total = 0.0
    for p in parts:
        total = total * 60 + p
    return total


def _when(rec: dict) -> str:
    start = (rec.get("meeting_start") or "")[:16].replace("T", " ")
    dur = rec.get("duration_s")
    return start + (f" · {round(dur / 60)} min" if dur else "")


def render_open(data: dict, note: str | None = None) -> str:
    recs = data.get("recordings") or []
    if not recs:
        raise Failure("none of these recordings is available (deleted or still processing)")
    out = [note] if note else []
    out.append(f"📎 Discussing {len(recs)} recording{'s' if len(recs) != 1 else ''}:")
    for i, r in enumerate(recs, 1):
        out.append("")
        out.append(f"[{i}] {r.get('title') or 'Untitled'} — {_when(r)}")
        out.append(f"    id: {r['id']}")
        if r.get("place") or r.get("event"):
            out.append("    " + " · ".join(x for x in (r.get("event"), r.get("place")) if x))
        if r.get("participants"):
            out.append("    participants: " + ", ".join(r["participants"]))
        if r.get("invited"):
            out.append("    invited: " + ", ".join(r["invited"]))
        if r.get("description"):
            out.append("    summary: " + r["description"])
        for key, label in (("key_points", "key points"), ("decisions", "decisions")):
            if r.get(key):
                out.append(f"    {label}:")
                out += [f"      - {x}" for x in r[key]]
        if r.get("action_items"):
            out.append("    action items:")
            for a in r["action_items"]:
                if isinstance(a, dict):
                    extra = ", ".join(x for x in (a.get("owner"), a.get("due")) if x)
                    out.append(f"      - {a.get('task', '')}" + (f" ({extra})" if extra else ""))
                else:
                    out.append(f"      - {a}")
    if data.get("missing"):
        out.append("")
        out.append(f"(not available: {', '.join(data['missing'])})")
    out.append("")
    out.append("Full transcript with timestamps: discuss.py transcript <id> [--grep WORD] [--from MM:SS --to MM:SS]")
    return "\n".join(out)


def render_transcript(detail: dict, grep: list[str] | None = None, start: float | None = None,
                      end: float | None = None, max_chars: int = MAX_CHARS) -> str:
    labels = {s["speaker"]: s.get("label") or f"Speaker {s['speaker']}" for s in detail.get("speakers") or []}
    words = [g.lower() for g in grep or [] if g.strip()]
    head = f"{detail.get('title') or 'Untitled'} — {_when(detail)} (id {detail.get('id')})"
    lines = []
    for t in detail.get("turns") or []:
        if start is not None and t["end"] < start:
            continue
        if end is not None and t["start"] > end:
            continue
        if words and not any(w in t["text"].lower() for w in words):
            continue
        lines.append(f"[{clock(t['start'])}] {labels.get(t['speaker'], 'Speaker %s' % t['speaker'])}: {t['text']}")
    if not lines:
        return head + "\n(no matching lines)"
    out, size = [head], len(head)
    for i, line in enumerate(lines):
        if size + len(line) + 1 > max_chars:
            out.append(f"… {len(lines) - i} more line(s) cut; narrow with --from/--to or --grep")
            break
        out.append(line)
        size += len(line) + 1
    return "\n".join(out)


def _topic(value) -> str | None:
    t = str(value).strip() if value is not None else ""
    if not t:
        return None
    if not re.fullmatch(r"[1-9][0-9]{0,9}", t):
        raise Failure(f"not a topic id: {t!r}")
    return t


def cmd_open(text: str, topic=None) -> str:
    """In the main chat the server opens a topic named after the recordings and posts their context there, so
    only a pointer is printed. Inside a topic (``topic``), or when no topic can be opened, the context is
    printed for a reply right here."""
    payload = find_payload(text)
    if payload is None:
        raise Failure("no discussion link in that message (expected '/start rec_…', '/start d_…' or 'ref: discuss-…')")
    topic = _topic(topic)
    if topic:
        note = f"(topic {topic} is now about these recordings — answer here)"
        try:
            post(f"/v1/discussions/{payload}/thread", {"thread_id": int(topic)})
        except Failure as e:
            note = f"(could not remember topic {topic} for later: {e})"
        return render_open(fetch("/v1/discussions/" + payload), note)
    try:
        got = post("/v1/discussions/open", {"payload": payload})  # what the app itself calls now
    except Failure as e:
        return render_open(fetch("/v1/discussions/" + payload),
                           f"(no separate thread could be opened — {e}; discuss it here)")
    name, tid = got.get("name") or "📎", got.get("thread_id")
    state = "was already open" if got.get("reused") else "is open"
    return "\n".join([
        f"🧵 THREAD OPENED: «{name}» (topic {tid}) {state}; the recordings' context is posted there.",
        f"Reply here with ONE short line and nothing else, e.g.: 🧵 Opened «{name}» — let's talk there.",
        "Do not summarize the recordings here: questions in that thread get them loaded automatically.",
    ])


def cmd_thread(topic) -> str:
    """What a discussion topic is about; a topic that is not one says so in one line (not a failure)."""
    t = _topic(topic)
    if t is None:
        raise Failure("no topic id (use topic_id from the conversation info)")
    try:
        data = fetch(f"/v1/discussions/threads/{t}")
    except Failure as e:
        if " 404:" in str(e):
            return f"(topic {t} is not a Meeting Sync discussion — answer normally)"
        raise
    return render_open(data, f"(topic {t} discusses these recordings)")


def cmd_context(topic) -> str | None:
    """The recordings of a discussion topic as a context block, or None when the topic is not a discussion."""
    t = _topic(topic)
    if t is None:
        raise Failure("no topic id")
    try:
        data = fetch(f"/v1/discussions/threads/{t}")
    except Failure as e:
        if " 404:" in str(e):
            return None
        raise
    name = data.get("name")
    head = [
        "# Meeting Sync discussion: this Telegram thread",
        "",
        f"This thread (topic {t}{f', «{name}»' if name else ''}) was opened from the Meeting Sync app to discuss the "
        "recording(s) below; they are already loaded, so do not run `discuss.py thread`. Answer the owner's messages "
        "here about THESE recordings (unless he clearly changes the subject): from the summaries when they cover it, "
        "otherwise from the transcript — `python3 /home/node/.openclaw/skills/meeting-discuss/discuss.py transcript "
        "<id> --grep WORD` — quoting short lines with their timestamps. Never use recordings of other threads.",
        "",
    ]
    return "\n".join(head) + render_open(data)


def cmd_transcript(rec_id: str, grep=None, start=None, end=None, max_chars=MAX_CHARS) -> str:
    if not re.fullmatch(r"[0-9A-Za-z-]{8,64}", rec_id or ""):
        raise Failure(f"not a recording id: {rec_id!r}")
    detail = fetch(f"/v1/recordings/{rec_id}/detail")
    return render_transcript(detail, grep, start, end, max_chars)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="discuss.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("open")
    p.add_argument("text", nargs="+")
    p.add_argument("--topic")
    p = sub.add_parser("thread")
    p.add_argument("topic")
    p = sub.add_parser("context")
    p.add_argument("topic")
    p = sub.add_parser("parse")
    p.add_argument("text", nargs="+")
    p = sub.add_parser("transcript")
    p.add_argument("id")
    p.add_argument("--grep", action="append")
    p.add_argument("--from", dest="start")
    p.add_argument("--to", dest="end")
    p.add_argument("--max-chars", type=int, default=MAX_CHARS)
    a = ap.parse_args(argv)
    try:
        if a.cmd == "parse":
            print(find_payload(" ".join(a.text)) or "none")
        elif a.cmd == "open":
            print(cmd_open(" ".join(a.text), a.topic))
        elif a.cmd == "thread":
            print(cmd_thread(a.topic))
        elif a.cmd == "context":
            out = cmd_context(a.topic)
            if out:
                print(out)
        else:
            try:
                start = parse_clock(a.start) if a.start else None
                end = parse_clock(a.end) if a.end else None
            except ValueError:
                raise Failure("times are MM:SS or H:MM:SS")
            print(cmd_transcript(a.id, a.grep, start, end, a.max_chars))
    except Failure as e:
        print(f"⚠️ {e}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
