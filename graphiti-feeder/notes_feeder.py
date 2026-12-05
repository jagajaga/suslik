# SPDX-License-Identifier: AGPL-3.0-only
"""Ingest the user's OWN WRITING (diary, notes) from the Obsidian vault into Graphiti as `text`
episodes, in per-source namespaces (notes_diary, notes_travel, …), with the ENTRY DATE as
reference_time so bi-temporal facts anchor correctly. People mentioned in the notes link to the same
contacts as in chats via graph-tools' roster-grounded cross-namespace queries (about/relationship/
people_for already match by name across every group_id) — so a person in your diary and in their chat
resolve together at query time, exactly as chats do, WITHOUT the same-name fusion a single flat index
would cause.

CONTINUOUS + RESUMABLE (notes-incremental.sh runs it every few hours):
  * folders: --folders, else the owner's own writing from config/rules/notes_folders.json (default_folders and
    own_writing_folders together). A folder another source feeds (its vault folder, passed in by the wrapper as
    NOTES_OTHER_FOLDERS, {folder: source}, from scripts/sources.py other-folders) is refused: notes_folders.py.
    Without that map nothing is sent (a dry run still reports).
  * watermark per FILE, on the content: a file is fed once, and again when its content changes (sha256 of the
    file). A file changed in the last NOTES_QUIET_S seconds (default an hour) waits for a later run, so a note
    being written is fed once it is done, not at every keystroke's save.
  * --max-episodes caps a run (the memory-import cap's grant); --since bounds dates; --dry-run sends nothing.
  * the subscription cap: when it pauses the feeders (subscription_cap.CapPaused, or the sink's paused()), the
    run stops at once, saves what it fed and ends normally; the next run goes on from there.
Last line: `DONE: <n> ingested, <m> already-done, <k> failed.` Reuses feeder.GraphitiCoreSink. Runs in the
graphiti image (has graphiti-core).

  scripts/stack --profile feeder run --rm notes-feeder --max-episodes 3 --dry-run
"""
import argparse
import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import feeder as F  # noqa: E402  (reuse: _make_sink, load_state, save_state, SELF_NAME)
import notes_folders  # noqa: E402
import subscription_cap  # noqa: E402

VAULT_DIR = os.environ.get("VAULT_DIR", "/vault")
NOTES_STATE_FILE = os.environ.get("NOTES_STATE_FILE", "/state/notes-feeder-state.json")
MAX_CHARS = int(os.environ.get("NOTES_MAX_CHARS", "6000"))
# Which folders are the owner's own notes, and their clean ASCII namespaces (group_id allows only
# [A-Za-z0-9_-], so a non-Latin folder name can't be a namespace directly). The folder names are the
# owner's, so they live in config/rules/notes_folders.json (neutral defaults: *.example.json).
_RULES = F.settings.rules("notes_folders")
DEFAULT_FOLDERS = notes_folders.own_writing(_RULES)
FOLDER_NS = dict(_RULES.get("namespaces", {}))
SELF_NAME = F.SELF_NAME
QUIET_S = int(os.environ.get("NOTES_QUIET_S", "3600"))      # a file changed this recently waits for a later run
SAVE_EVERY = 10

_FM_RE = re.compile(r"^\s*---\n(.*?)\n---\n", re.S)                          # YAML frontmatter
_DATEHDR_RE = re.compile(r"\*\*(\d{4})-(\d{2})-(\d{2})(?:[ T](\d{2}):(\d{2}))?\*\*")  # **2022-07-27 04:25**
_FM_DATE_RE = re.compile(r"^(?:date|created|day)\s*:\s*\"?(\d{4})-(\d{2})-(\d{2})", re.M)
_FN_ISO_RE = re.compile(r"(\d{4})[-.](\d{2})[-.](\d{2})")                    # YYYY-MM-DD in filename
_FN_YY_RE = re.compile(r"^(\d{2})\.(\d{2})\.(\d{2})(?:[ ._-]?(\d{2})[-.](\d{2}))?")  # YY.MM.DD HH-MM


def _ns_for(folder: str) -> str:
    return FOLDER_NS.get(folder) or ("notes_" + (re.sub(r"[^a-z0-9]+", "", folder.lower()) or "misc"))


def _dt(y, mo, d, hh=12, mm=0):
    try:
        return datetime(int(y), int(mo), int(d), int(hh), int(mm), tzinfo=timezone.utc)
    except ValueError:
        return None


def strip_frontmatter(text: str) -> tuple[str, str]:
    m = _FM_RE.match(text)
    return (text[m.end():], m.group(1)) if m else (text, "")


def entry_date(path: str, text: str, fm: str) -> datetime:
    """Best date for reference_time: body date-header (diary) → frontmatter date → filename → mtime."""
    m = _DATEHDR_RE.search(text)
    if m:
        dt = _dt(m.group(1), m.group(2), m.group(3), m.group(4) or 12, m.group(5) or 0)
        if dt:
            return dt
    m = _FM_DATE_RE.search(fm)
    if m and _dt(*m.groups()):
        return _dt(*m.groups())
    name = os.path.basename(path)
    m = _FN_ISO_RE.search(name)
    if m and _dt(*m.groups()):
        return _dt(*m.groups())
    m = _FN_YY_RE.match(name)
    if m:
        dt = _dt(2000 + int(m.group(1)), m.group(2), m.group(3), m.group(4) or 12, m.group(5) or 0)
        if dt:
            return dt
    return datetime.fromtimestamp(os.path.getmtime(path), tz=timezone.utc)


def build_note(path: str, folder: str):
    """(namespace, name, body, source_description, reference_time) for one note file, or None if empty."""
    try:
        raw = open(path, encoding="utf-8", errors="ignore").read()
    except OSError:
        return None
    body, fm = strip_frontmatter(raw)
    when = entry_date(path, body, fm)
    body = _DATEHDR_RE.sub("", body, count=1).strip()      # drop the redundant date header line
    if not body:
        return None
    name = f"{folder}: {os.path.splitext(os.path.basename(path))[0]} ({when:%Y-%m-%d})"
    sd = (f"Personal {folder} entry written by {SELF_NAME} on {when:%Y-%m-%d} (first person — 'I'/'я' "
          f"is {SELF_NAME}; other names are people {SELF_NAME} mentions).")
    return _ns_for(folder), name, body[:MAX_CHARS], sd, when


def discover(folders: list[str]) -> list[tuple[str, str]]:
    """(folder, path) for every .md under each requested folder, each file once, sorted by path (≈ chronological)."""
    out = {}
    for folder in folders:
        root = os.path.join(VAULT_DIR, folder)
        if not os.path.isdir(root):
            print(f"  ! folder not found: {root}", file=sys.stderr)
            continue
        for dirpath, _, files in os.walk(root):
            for fn in files:
                if fn.endswith(".md"):
                    out.setdefault(os.path.join(dirpath, fn), folder)
    return sorted(((folder, path) for path, folder in out.items()), key=lambda fp: fp[1])


def other_folders(env=None) -> dict[str, str] | None:
    """{vault folder: source} of every other source (NOTES_OTHER_FOLDERS, from the wrapper), plus the assistant's own
    chat (config/rules/own_chat.json vault_dirs); None when the wrapper did not say (nothing may be sent then)."""
    raw = (os.environ if env is None else env).get("NOTES_OTHER_FOLDERS")
    try:
        given = json.loads(raw) if raw else None
    except ValueError:
        given = None
    if not isinstance(given, dict):
        return None
    out = {k: str(v) for k, v in given.items() if isinstance(k, str) and k.strip()}
    try:
        own = F.settings.rules("own_chat").get("vault_dirs") or []
    except (OSError, ValueError):
        own = []
    for d in own:
        if isinstance(d, str) and d.strip("/ "):
            out.setdefault(d.strip("/ "), "the assistant's own chat")
    return out


def content_hash(path: str) -> str | None:
    try:
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return None


def load_watermark(path: str) -> dict:
    """The state, with its watermark `files` {path relative to the vault: {sha, ns, at}}. An entry of the older
    watermark (notes_done: {namespace: {absolute path: ts}}, the one-off runs', with no hash) is carried over with
    sha None: adopted as it is now on first sight, never fed again for being carried over."""
    state = F.load_state(path)
    files = state.setdefault("files", {})
    for ns, done in (state.pop("notes_done", None) or {}).items():
        for p, ts in (done or {}).items():
            rel = os.path.relpath(p, VAULT_DIR) if os.path.isabs(p) else p
            files.setdefault(rel, {"sha": None, "ns": ns, "at": ts})
    return state


def _paused(sink) -> str | None:
    paused = getattr(sink, "paused", None) if sink is not None else None
    why = paused() if paused is not None else None
    return why[0] if why else None


def _parse_date_arg(s):
    return datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=timezone.utc) if s else None


def main(argv=None, make_sink=None, now=None):
    p = argparse.ArgumentParser(prog="notes-feeder", description="Ingest authored vault notes into Graphiti.")
    p.add_argument("--folders", default=None,
                   help="Comma-separated vault folders (default: the own-writing folders of notes_folders.json).")
    p.add_argument("--since", help="Only entries on/after YYYY-MM-DD.")
    p.add_argument("--max-episodes", type=int, default=None, help="Cap episodes this run (cost guard).")
    p.add_argument("--dry-run", action="store_true", help="Build + report, send nothing.")
    args = p.parse_args(argv)
    since = _parse_date_arg(args.since)
    now = time.time() if now is None else now
    asked = DEFAULT_FOLDERS if args.folders is None else [f.strip() for f in args.folders.split(",") if f.strip()]

    others = other_folders()
    if others is None and not args.dry_run:
        print("notes-feeder: which folders other sources feed is not known (NOTES_OTHER_FOLDERS); nothing is sent. "
              "Run it through notes-incremental.sh.", file=sys.stderr)
        print("DONE: 0 ingested, 0 already-done, 0 failed.", flush=True)
        return 2
    folders, refused = notes_folders.select(asked, others or {})
    for folder, why in refused:
        print(f"  ! not fed: {folder}: {why}", file=sys.stderr)

    state = load_watermark(NOTES_STATE_FILE)
    files = state["files"]
    found = discover(folders)
    print(f"notes-feeder: {len(found)} files across {folders}; state={NOTES_STATE_FILE}; "
          f"{'DRY-RUN' if args.dry_run else 'INGEST'}", flush=True)

    make_sink = make_sink or (lambda: F._make_sink(os.environ))
    sink = None
    sent = skipped = failed = waiting = changed = 0
    stop = None
    try:
        for folder, path in found:
            rel = os.path.relpath(path, VAULT_DIR)
            sha = content_hash(path)
            if sha is None:
                continue
            had = files.get(rel)
            if had is not None and had.get("sha") in (None, sha):
                if had.get("sha") is None and not args.dry_run:
                    had["sha"] = sha             # carried over from the one-off runs: adopted as it is now
                skipped += 1
                continue
            try:
                if now - os.path.getmtime(path) < QUIET_S:
                    waiting += 1
                    continue
            except OSError:
                continue
            note = build_note(path, folder)
            if not note:
                continue
            ns, name, body, sd, when = note
            if since and when < since:
                continue
            if args.max_episodes is not None and sent >= args.max_episodes:
                stop = f"--max-episodes {args.max_episodes} reached"
                break
            if args.dry_run:
                print(f"  [{ns}] {when:%Y-%m-%d} {name}  ({len(body)} chars){'  (changed)' if had else ''}")
                sent += 1
                continue
            if sink is None:
                sink = make_sink()
                why = _paused(sink)
                if why:
                    stop = f"paused by the subscription cap: {why}"
                    break
            try:
                sink.add(name, body, sd, when, ns, source_type="text")
            except subscription_cap.CapPaused as exc:
                stop = f"paused by the subscription cap: {exc}"
                break
            except TimeoutError as exc:
                print(f"  ! skipped(timeout) {name}: {str(exc)[:90]}", file=sys.stderr)
                failed += 1
                continue
            except Exception as exc:  # noqa: BLE001 — keep going; unmarked files retry next run
                why = _paused(sink)
                if why:
                    stop = f"paused by the subscription cap: {why}"
                    break
                print(f"  ! deferred {name}: {type(exc).__name__}: {str(exc)[:90]}", file=sys.stderr)
                failed += 1
                continue
            files[rel] = {"sha": sha, "ns": ns, "at": int(when.timestamp())}
            sent += 1
            changed += bool(had)
            if sent % SAVE_EVERY == 0:
                F.save_state(NOTES_STATE_FILE, state)
                print(f"  … {sent} ingested", flush=True)
    finally:
        if not args.dry_run:
            F.save_state(NOTES_STATE_FILE, state)
        if sink is not None:
            sink.close()
    if changed:
        print(f"  {changed} of them changed since they were fed, and were fed again", flush=True)
    if waiting:
        print(f"  {waiting} changed in the last {QUIET_S // 60} minutes; a later run feeds them", flush=True)
    if stop:
        print(f"  ~ stopped: {stop}; the next run goes on from here", flush=True)
    print(f"DONE: {sent} ingested, {skipped} already-done, {failed} failed.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
