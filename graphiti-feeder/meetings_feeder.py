# SPDX-License-Identifier: AGPL-3.0-only
"""Ingest recorded meetings (meeting-sync notes in the vault, `Real Meetings/<date>/*.md`) into Graphiti.

One `text` episode per meeting in the `meetings` namespace, with the meeting start as reference_time.
The episode carries when/where (place, calendar event, invitees), who spoke (names recognised by
voice; unnamed voices stay "Speaker N"), the summary, decisions, action items and the beginning of
the transcript. People link to the same contacts as in chats through graph-tools' roster-grounded
cross-namespace queries, exactly like notes-feeder.

Meetings are taken only once they are --min-age-hours old (default 24) counted from the meeting's start, so
the owner has time to name voices (Telegram questions / app / Obsidian) before facts are extracted, and once
the note has not changed for SETTLE_S (it is not being written right now). The age is the meeting's, not the
note file's: meeting-sync re-renders notes (on every restart, when a voice is named), and counting from the
file kept 85 meetings "too recent" for eight days (2026-11-25 to 12-02) while updates restarted it daily. Incremental by
meeting_id; --dry-run builds + reports and sends nothing.

  docker-compose --profile feeder run --rm meetings-feeder --dry-run --max-episodes 3
"""
import argparse
import os
import re
import sys
import time
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import feeder as F  # reuse: _make_sink, load_state, save_state, SELF_NAME

VAULT_DIR = os.environ.get("VAULT_DIR", "/vault")
MEETINGS_DIR = os.path.join(VAULT_DIR, os.environ.get("MEETINGS_FOLDER", "Real Meetings"))
STATE_FILE = os.environ.get("MEETINGS_STATE_FILE", "/state/meetings-feeder-state.json")
MAX_CHARS = int(os.environ.get("MEETINGS_MAX_CHARS", "9000"))
NAMESPACE = "meetings"
SETTLE_S = 600          # a note changed this recently is being written: the next run takes it
# The meeting note's own section names (suslik/meetings/server/app/render.py writes them).
SPEAKERS_SECTION = "Speakers"
TRANSCRIPT_SECTION = "Transcript"
SELF_NAME = F.SELF_NAME

_FM_RE = re.compile(r"\A---\n(.*?)\n---\n", re.S)
_PROP_RE = re.compile(r'^([A-Za-z_][A-Za-z0-9_]*):[ \t]*(.*?)[ \t]*$', re.M)


def _unquote(v: str) -> str:
    v = v.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        v = v[1:-1]
    return v.replace('\\"', '"')


def parse_note(text: str):
    """(props, sections) — props from front matter, sections = {heading: body} from '## ' headings."""
    m = _FM_RE.match(text)
    props = {k: _unquote(v) for k, v in _PROP_RE.findall(m.group(1))} if m else {}
    body = text[m.end():] if m else text
    sections, title, current, buf = {}, "", None, []
    for line in body.split("\n"):
        if line.startswith("# ") and not title:
            title = line[2:].strip()
        elif line.startswith("## "):
            if current:
                sections[current] = "\n".join(buf).strip()
            current, buf = line[3:].strip(), []
        elif current:
            buf.append(line)
    if current:
        sections[current] = "\n".join(buf).strip()
    return props, title, sections


def invited(props) -> list[str]:
    raw = props.get("invited", "").strip()
    if not raw.startswith("["):
        return []
    return [_unquote(x) for x in re.findall(r'"(?:[^"\\]|\\.)*"', raw)]


def build_episode(path: str):
    """(meeting_id, name, body, source_description, reference_time) or None."""
    try:
        text = open(path, encoding="utf-8").read()
    except OSError:
        return None
    props, title, sec = parse_note(text)
    mid = props.get("meeting_id")
    date, hhmm = props.get("date", ""), props.get("time", "12:00")
    if not mid or not re.match(r"^\d{4}-\d{2}-\d{2}$", date):
        return None
    try:
        when = datetime.strptime(f"{date} {hhmm}", "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    speakers = sorted((int(k.split("_")[1]), v) for k, v in props.items() if re.match(r"^speaker_\d+$", k))
    who = [v or f"Speaker {n} (not yet identified)" for n, v in speakers]
    head = [f"Meeting recorded by {SELF_NAME} on {date} at {hhmm}: {title or 'Meeting'}."]
    if props.get("place"):
        head.append(f"Place: {props['place']}.")
    if props.get("event"):
        inv = invited(props)
        head.append(f"Calendar event: {props['event']}" + (f"; invited: {', '.join(inv)}" if inv else "") + ".")
    if who:
        head.append(f"Speakers: {', '.join(who)}. {SELF_NAME} is the owner who recorded it.")
    parts = ["\n".join(head)]
    # The summary is every section above the generated tail, which starts at the speakers section
    # (render.py, generated_tail); the transcript is added below, cut to fit.
    for key, text in sec.items():
        if key == SPEAKERS_SECTION:
            break
        if text:
            parts.append(f"{key}:\n{text}")
    body = "\n\n".join(parts)
    transcript = re.sub(r"\*\*\[(\d{2}:\d{2}:\d{2})\] ([^*]+?):\*\*", r"[\1] \2:", sec.get(TRANSCRIPT_SECTION, ""))
    room = MAX_CHARS - len(body) - 40
    if transcript and room > 500:
        body += "\n\nTranscript (beginning):\n" + transcript[:room]
    name = f"Meeting: {title or 'Meeting'} ({date} {hhmm})"
    sd = (f"Recorded real-life meeting on {date} ({', '.join(who) or 'participants unknown'}), transcribed with "
          f"speaker recognition and summarized for {SELF_NAME}. Statements are attributed to named speakers.")
    return mid, name, body, sd, when


def discover() -> list[str]:
    out = []
    for dirpath, _, files in os.walk(MEETINGS_DIR):
        out += [os.path.join(dirpath, f) for f in files if f.endswith(".md")]
    return sorted(out)


def young_note(now: float, start: float, mtime: float, min_age_hours: float) -> bool:
    """Is a meeting too recent to feed: it started less than min_age_hours ago, or its note is being written now?"""
    return now - start < min_age_hours * 3600 or now - mtime < SETTLE_S


def main(argv=None):
    p = argparse.ArgumentParser(prog="meetings-feeder", description="Ingest recorded meetings into Graphiti.")
    p.add_argument("--min-age-hours", type=float, default=24.0, help="Skip meetings that started more recently.")
    p.add_argument("--max-episodes", type=int, default=None, help="Cap episodes this run (cost guard).")
    p.add_argument("--dry-run", action="store_true", help="Build + report, send nothing.")
    args = p.parse_args(argv)

    state = F.load_state(STATE_FILE)
    done = state.setdefault("meetings_done", {})   # meeting_id -> reference ts
    files = discover()
    print(f"meetings-feeder: {len(files)} notes in {MEETINGS_DIR}; state={STATE_FILE}; "
          f"{'DRY-RUN' if args.dry_run else 'INGEST'}", flush=True)
    sink = None if args.dry_run else F._make_sink(os.environ)
    sent = skipped = young = failed = 0
    now = time.time()
    try:
        for path in files:
            ep = build_episode(path)
            if not ep:
                continue
            mid, name, body, sd, when = ep
            if mid in done:
                skipped += 1
                continue
            if young_note(now, when.timestamp(), os.path.getmtime(path), args.min_age_hours):
                young += 1
                continue
            if args.max_episodes is not None and sent >= args.max_episodes:
                break
            if args.dry_run:
                print(f"  {when:%Y-%m-%d %H:%M} {name}  ({len(body)} chars)")
                sent += 1
                continue
            try:
                sink.add(name, body, sd, when, NAMESPACE, source_type="text")
                done[mid] = int(when.timestamp())
                sent += 1
                if sent % 10 == 0:
                    F.save_state(STATE_FILE, state)
                    print(f"  … {sent} ingested", flush=True)
            except Exception as exc:  # noqa: BLE001 - unmarked meetings retry next run
                print(f"  ! deferred {name}: {type(exc).__name__}: {str(exc)[:90]}", file=sys.stderr)
                failed += 1
    finally:
        if sink:
            F.save_state(STATE_FILE, state)
            sink.close()
    print(f"DONE: {sent} ingested, {skipped} already-done, {young} too recent, {failed} failed.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
