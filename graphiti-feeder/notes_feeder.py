# SPDX-License-Identifier: AGPL-3.0-only
"""Ingest the user's OWN WRITING (diary, notes) from the Obsidian vault into Graphiti as `text`
episodes, in per-source namespaces (notes_diary, notes_travel, …), with the ENTRY DATE as
reference_time so bi-temporal facts anchor correctly. People mentioned in the notes link to the same
contacts as in chats via graph-tools' roster-grounded cross-namespace queries (about/relationship/
people_for already match by name across every group_id) — so a person in your diary and in their chat
resolve together at query time, exactly as chats do, WITHOUT the same-name fusion a single flat index
would cause.

SELECTIVE + INCREMENTAL: nothing ingests without --folders (default: the rule file's default_folders); --since bounds dates;
--max-episodes caps a run (cost guard); a per-FILE watermark makes re-runs incremental; --dry-run builds
+ reports, sends nothing. Reuses feeder.GraphitiCoreSink. Runs in the graphiti image (has graphiti-core).

  docker-compose run --rm notes-feeder --folders Diary --max-episodes 3 --dry-run
"""
import argparse
import os
import re
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import feeder as F  # reuse: _make_sink, load_state, save_state, SELF_NAME

VAULT_DIR = os.environ.get("VAULT_DIR", "/vault")
NOTES_STATE_FILE = os.environ.get("NOTES_STATE_FILE", "/state/notes-feeder-state.json")
MAX_CHARS = int(os.environ.get("NOTES_MAX_CHARS", "6000"))
# Which folders are the owner's own notes, and their clean ASCII namespaces (group_id allows only
# [A-Za-z0-9_-], so a non-Latin folder name can't be a namespace directly). The folder names are the
# owner's, so they live in config/rules/notes_folders.json (neutral defaults: *.example.json).
_RULES = F.settings.rules("notes_folders")
DEFAULT_FOLDERS = list(_RULES.get("default_folders", []))
FOLDER_NS = dict(_RULES.get("namespaces", {}))
SELF_NAME = F.SELF_NAME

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
    """(folder, path) for every .md under each requested folder, sorted by path (≈ chronological)."""
    out = []
    for folder in folders:
        root = os.path.join(VAULT_DIR, folder)
        if not os.path.isdir(root):
            print(f"  ! folder not found: {root}", file=sys.stderr)
            continue
        for dirpath, _, files in os.walk(root):
            for fn in files:
                if fn.endswith(".md"):
                    out.append((folder, os.path.join(dirpath, fn)))
    return sorted(out, key=lambda fp: fp[1])


def _parse_date_arg(s):
    return datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=timezone.utc) if s else None


def main(argv=None):
    p = argparse.ArgumentParser(prog="notes-feeder", description="Ingest authored vault notes into Graphiti.")
    p.add_argument("--folders", default=",".join(DEFAULT_FOLDERS), help="Comma-separated vault folders.")
    p.add_argument("--since", help="Only entries on/after YYYY-MM-DD.")
    p.add_argument("--max-episodes", type=int, default=None, help="Cap episodes this run (cost guard).")
    p.add_argument("--dry-run", action="store_true", help="Build + report, send nothing.")
    args = p.parse_args(argv)
    since = _parse_date_arg(args.since)
    folders = [f.strip() for f in args.folders.split(",") if f.strip()]

    state = F.load_state(NOTES_STATE_FILE)
    done = state.setdefault("notes_done", {})     # namespace -> {path: ref_ts}
    files = discover(folders)
    print(f"notes-feeder: {len(files)} files across {folders}; state={NOTES_STATE_FILE}; "
          f"{'DRY-RUN' if args.dry_run else 'INGEST'}", flush=True)

    sink = None if args.dry_run else F._make_sink(os.environ)
    timeouts = (TimeoutError,)
    sent = skipped = failed = 0
    try:
        for folder, path in files:
            note = build_note(path, folder)
            if not note:
                continue
            ns, name, body, sd, when = note
            if since and when < since:
                continue
            if path in done.get(ns, {}):
                skipped += 1
                continue
            if args.max_episodes is not None and sent >= args.max_episodes:
                break
            if args.dry_run:
                print(f"  [{ns}] {when:%Y-%m-%d} {name}  ({len(body)} chars)")
                sent += 1
                continue
            try:
                sink.add(name, body, sd, when, ns, source_type="text")
                done.setdefault(ns, {})[path] = int(when.timestamp())
                sent += 1
                if sent % 10 == 0:
                    F.save_state(NOTES_STATE_FILE, state)
                    print(f"  … {sent} ingested", flush=True)
            except timeouts as exc:
                print(f"  ! skipped(timeout) {name}: {str(exc)[:90]}", file=sys.stderr)
                failed += 1
            except Exception as exc:  # noqa: BLE001 — keep going; unmarked files retry next run
                print(f"  ! deferred {name}: {type(exc).__name__}: {str(exc)[:90]}", file=sys.stderr)
                failed += 1
    finally:
        if sink:
            F.save_state(NOTES_STATE_FILE, state)
            sink.close()
    print(f"DONE: {sent} ingested, {skipped} already-done, {failed} failed.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
