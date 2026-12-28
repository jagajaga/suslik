#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""The trusted side of add-ons (docs/modules/connectors.md "Add-ons"): what Suslik does around an add-on's step.

An add-on is one of the owner's own extensions (`my-*`, MYBOT_STATE_DIR/connectors/<id>/) whose description has an
`addon` block. Its step (addon.py) runs in the connector sandbox (connectors_run.py, connectors/engine/addon.py); this
module is everything around it, and never runs the add-on's code itself:

  schedule   when it is due and when it runs next (at HH:MM, on weekdays, every N; in the owner's TZ)
  card       what the approval sheet and the apps say it reads, writes, when, and what it can reach, from the
             description's structure only (the title and `notes`, what it keeps, are the assistant's own words, and
             the sheet says so of the notes)
  inputs     the readers: Slack (read methods only, the workspaces it names; the token never enters the sandbox), a
             vault folder (a copy: regular files only, no links, capped), a Google Drive folder (what is new or
             changed; all of it once more when the description's `again` was raised; names only for `list`, with what is to
             be seen in the photos and videos `look` names: addon_look.py) and Gmail (the emails that came to one linked
             account since the last run, from the senders it names, through the google-actions service: no Google
             credential here or in the sandbox). They write connectors/<id>/in/ fresh for every run; the sandbox sees it
             read-only at /in.
  outputs    the writers: the notes the run left under out/addon/ (walked here without following any link, regular
             files only, hashes computed here) go into the vault under Add-ons/<folder>/ through owned_notes (nothing
             the owner edited is replaced, nothing is deleted), defused of what Obsidian would run (a .json file, data
             for a widget, as it is); messages are
             queued for the gateway, which shows them as Inbox items "From your add-on <title>"; emails the run asks
             to forward (mailForward) go only to the addresses its description names, only emails its gmail input
             handed it this run, each once (a ledger of ids), at most perDay a day: past that the add-on is paused and
             the owner told (a notice in his Inbox, in Suslik's words).
  proof      before approval: the proposal's tests and a dry run on its samples, in a sandbox of its own
             (connectors/proof-<proposal>/), with no network and no key.
  rollback   the version before the last approved update is kept in previous/ and can be put back.
  knowing    what each add-on that is on keeps, for the prompt of every turn (what_they_keep).

Stdlib only. Nothing here logs message text, note text, names or a token."""
from __future__ import annotations

import calendar
import contextlib
import datetime as dt
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
if str(Path(__file__).resolve().parents[1]) not in sys.path:
    sys.path.append(str(Path(__file__).resolve().parents[1]))  # appended: the repository never shadows the stdlib

ADDONS_FOLDER = "Add-ons"            # every add-on writes under <vault>/Add-ons/<its folder>/
# The weekdays as the schema spells them (mon … sun, Monday first, as date.weekday() counts) and as a sentence says them,
# from the calendar of the C locale rather than a list of names here.
DAYS = tuple(calendar.day_abbr[i].lower() for i in range(7))
DAY_WORDS = tuple(calendar.day_name[i] + "s" for i in range(7))
RUN_FILE = "addon-run.json"          # trusted: the last runs, what they did ({at, ok, did, why, counts, wrote})
OUTBOX = "outbox"                    # trusted: messages waiting for the gateway
PREVIOUS = "previous"
PROOF_PREFIX = "proof-"
HISTORY = 10
MESSAGES_A_DAY = 12
TOTAL_MAX = 512 * 1024 * 1024        # notes an add-on may keep in the vault, together
CODE_MAX = 32 * 1024                 # addon.py, addon_test.py
SAMPLES_MAX = 256 * 1024             # all samples together
FILES = ("addon.py", "addon_test.py")
from connectors.engine.definition import ADDON_INPUTS  # noqa: E402 - the schema's inputs: one list of sample files
SAMPLE_FILES = tuple(f"samples/{k}.json" for k in ADDON_INPUTS)
SAMPLE_RE = re.compile(r"^samples/(" + "|".join(map(re.escape, ADDON_INPUTS)) + r")\.json$")
# Gmail: read and forwarded through the google-actions service (openclaw/skills/google-actions/addonmail.py), which
# answers only the add-ons' trusted side, on its own network.
MAIL_URL = "http://google-actions.addonmail:8000"   # its alias on addonmail alone (stack/compose.yml)
FORWARDS_A_DAY = 50                  # mailForward's perDay when the description does not say
FORWARD_LEDGER = "trusted/forwarded.json"
FORWARD_LOG = "trusted/forward-log.jsonl"
LEDGER_IDS = 5000
# Slack: the only methods the reader may call (read-only). A test holds this list to the read scopes.
SLACK_METHODS = ("auth.test", "conversations.list", "conversations.history", "conversations.replies", "users.info")
SLACK_API = "https://slack.com/api/"
SLACK_MAX_MESSAGES = 5000            # per run; the rest next run
SLACK_SECONDS = 300                  # per run
# Files of a storage folder (Google Drive, through the google-actions service: addonfiles.py), copied for one run.
FILES_A_RUN = 2000                   # the rest next run
FILES_BYTES_A_RUN = 2 * 1024 * 1024 * 1024
FILES_SECONDS = 600
FILES_AT_ONCE = 8                    # an export is thousands of small files: one at a time takes longer than a run
FILE_MB = 500                        # a larger file is left out unless the description says (maxFileMB)
PICTURE_MAX = 4 * 1024 * 1024       # a picture for addon_look.py: Google's own, 1024 pixels
FILES_KEEP_FREE = 3 * 1024 * 1024 * 1024   # the server's disk always keeps this much
SLACK_FIRST_DAYS = 30
VAULT_MAX_FILES = 2000
VAULT_MAX_FILE = 1024 * 1024
VAULT_MAX_TOTAL = 50 * 1024 * 1024
_URL = re.compile(r"\b[a-zA-Z][a-zA-Z0-9+.-]{1,20}://[^\s<>()\[\]]+|\bwww\.[^\s<>()\[\]]+")
_FENCE = re.compile(r"^(\s{0,3})(`{3,}|~{3,})[^`\n]*$", re.M)
_INLINE = re.compile(r"(`+)(\$?=)")


class Refused(Exception):
    def __init__(self, sentence: str):
        super().__init__(sentence)
        self.sentence = sentence


# Of a failure's own message: an absolute path, and a run of characters long enough to be a key.
_PATH = re.compile(r"(?<![\w:/.])/[\w.@+-][^\s'\"<>,;()]*")
_OPAQUE = re.compile(r"[A-Za-z0-9+/=_-]{32,}")


def reason(e: BaseException) -> str:
    """Why something failed, for the assistant and the log: the exception's class and message in one line, without the
    server's paths or anything that could be a key."""
    said = _OPAQUE.sub("…", _PATH.sub("(a path)", " ".join(str(e).split())))[:300]
    return f"{type(e).__name__}: {said}" if said else type(e).__name__


def is_addon(defn: dict | None) -> bool:
    return isinstance(defn, dict) and isinstance(defn.get("addon"), dict)


def recipe_of(defn: dict) -> str:
    return (defn.get("addon") or {}).get("recipe") or ""


def fold(name: str) -> str:
    """A folder name as two names compare on a case-insensitive file system (macOS, Windows sync)."""
    return unicodedata.normalize("NFC", name).casefold()


def vault_folder(defn: dict) -> str | None:
    return next((o["vault"]["folder"] for o in defn["addon"]["outputs"] if "vault" in o), None)


# ── schedule ─────────────────────────────────────────────────────────────────────────────────────
def owner_tz() -> ZoneInfo:
    try:
        return ZoneInfo(os.environ.get("TZ") or "UTC")
    except Exception:                                           # noqa: BLE001 - an unknown zone is UTC
        return ZoneInfo("UTC")


def _every_seconds(every: str) -> int:
    from connectors.engine.definition import addon_every_seconds  # noqa: PLC0415 - one reading of an interval
    return int(addon_every_seconds(every) or 0)


def _every_minutes(every: str) -> int:
    return _every_seconds(every) // 60


def schedule_words(defn: dict) -> str:
    s = defn["addon"]["schedule"]
    if "after" in s:
        return "After the nightly backup"
    if "every" in s:
        seconds = _every_seconds(s["every"])
        if seconds % 60:
            return f"Every {seconds} seconds"
        from connectors_registry import every_words  # noqa: PLC0415 - one wording for intervals
        return every_words(seconds // 60)
    days = s.get("on")
    if not days or len(days) == 7:
        return f"Every day at {s['at']}"
    names = [DAY_WORDS[DAYS.index(d)] for d in DAYS if d in days]
    return f"{', '.join(names[:-1])} and {names[-1]} at {s['at']}" if len(names) > 1 else f"{names[0]} at {s['at']}"


def due(defn: dict, last: dt.datetime | None, now: dt.datetime, tz: ZoneInfo | None = None) -> bool:
    """Due when its scheduled moment has come and no run started since that moment. A new add-on runs at once on
    approval (not here); after a missed day (the server was off) it runs once when it is back, not once per day."""
    s = defn["addon"]["schedule"]
    if "after" in s:
        return False                       # a recipe's runs are the backup's
    if last is None:
        return True
    if "every" in s:
        return now - last >= dt.timedelta(seconds=_every_seconds(s["every"]))
    tz = tz or owner_tz()
    hh, mm = map(int, s["at"].split(":"))
    days = set(s.get("on") or DAYS)
    local = now.astimezone(tz)
    for i in range(0, 8):                  # the latest scheduled moment at or before now
        day = (local - dt.timedelta(days=i)).date()
        if DAYS[day.weekday()] not in days:
            continue
        at = dt.datetime(day.year, day.month, day.day, hh, mm, tzinfo=tz)
        if at <= local:
            return last < at
    return False


def scheduled_next(defn: dict, last: dt.datetime | None, now: dt.datetime, tz: ZoneInfo | None = None):
    """The next moment it will start: now when it is due, else the first scheduled moment after now."""
    s = defn["addon"]["schedule"]
    if "after" in s:
        return None
    if due(defn, last, now, tz):
        return now
    if "every" in s:
        return last + dt.timedelta(seconds=_every_seconds(s["every"]))
    tz = tz or owner_tz()
    hh, mm = map(int, s["at"].split(":"))
    days = set(s.get("on") or DAYS)
    local = now.astimezone(tz)
    for i in range(0, 8):
        day = (local + dt.timedelta(days=i)).date()
        if DAYS[day.weekday()] not in days:
            continue
        at = dt.datetime(day.year, day.month, day.day, hh, mm, tzinfo=tz)
        if at > local:
            return at
    return None


def schedule_parts(defn: dict, now: dt.datetime | None = None, tz: ZoneInfo | None = None) -> dict:
    """The schedule as the apps say it in the reader's own time format (`schedule` is the server's words, for an app
    that does not read this): {kind: daily|weekly|every|after, at: epoch of its next scheduled moment (daily, weekly:
    the apps take its time of day, and for weekly its weekday, in their own zone), days: [mon…], minutes: n (every)}."""
    s = defn["addon"]["schedule"]
    if "after" in s:
        return {"kind": "after"}
    if "every" in s:
        seconds = _every_seconds(s["every"])
        if seconds % 60:            # under a minute: no app says seconds from parts, so they show `schedule`'s words
            return {"kind": "seconds", "seconds": seconds}
        return {"kind": "every", "minutes": seconds // 60}
    now = now or dt.datetime.now(dt.timezone.utc)
    tz = tz or owner_tz()
    hh, mm = map(int, s["at"].split(":"))
    days = [d for d in DAYS if d in (s.get("on") or DAYS)]
    local = now.astimezone(tz)
    at = None
    for i in range(0, 8):
        day = (local + dt.timedelta(days=i)).date()
        if DAYS[day.weekday()] in days:
            cand = dt.datetime(day.year, day.month, day.day, hh, mm, tzinfo=tz)
            if cand > local:
                at = cand
                break
    out = {"kind": "daily" if len(days) == 7 else "weekly", "at": int(at.timestamp()) if at else None}
    if len(days) != 7:
        out["days"] = days
    return out


# ── what the apps say ────────────────────────────────────────────────────────────────────────────
def _join(items: list[str]) -> str:
    return items[0] if len(items) == 1 else f"{', '.join(items[:-1])} and {items[-1]}"


def libraries(packages: list[str]) -> str:
    return (f"Python {'library' if len(packages) == 1 else 'libraries'} from PyPI, other people's code: "
            f"{_join([p.replace('==', ' ') for p in packages])}.")


def card(defn: dict) -> dict:
    """The approval sheet's and the row's lines, from the description's structure only."""
    a = defn["addon"]
    reads, writes, reach, gets = [], [], [], []
    for e in a.get("inputs", []):
        if "slack" in e:
            ws = e["slack"]["workspaces"]
            reads.append(f"Your Slack messages in {_join(ws)} ({'workspace' if len(ws) == 1 else 'workspaces'}): "
                         "every channel and conversation you're in, read only. The add-on never gets your Slack sign-in.")
        if "vault" in e:
            reads.append(f"A copy of your vault folder {e['vault']['folder']}/, read only.")
        if "gmail" in e:
            g = e["gmail"]
            who = f"from {_join(g['from'])}" if g.get("from") else "from anyone"
            since = ("the emails already there (the newest 200) and each new one" if g.get("existing")
                     else "each new email from now on")
            reads.append(f"Your Gmail account {g['account']}: {since} {who}, read only. The add-on never gets your "
                         "Google sign-in.")
        if "files" in e:
            f = e["files"]
            since = "the files already there and each new or changed one" if f.get("existing") else \
                "each new or changed file from now on"
            only = f" matching {_join(f['match'])}" if f.get("match") else ""
            reads.append(f"One folder of the Google Drive {f['account']} (drive.google.com/drive/folders/{f['folder']}): "
                         f"{since}{only}, read only. The add-on never gets your Google sign-in.")
            if f.get("list"):
                reads.append(f"The names, sizes and dates of the files matching {_join(f['list'])} in that folder, "
                             "never the files themselves.")
            if f.get("look"):
                reads.append("What can be seen in photos and videos there: Suslik sends a small picture of each (one "
                             "moment of a video) once to Claude (Anthropic), on your subscription, and gives the add-on only "
                             f"the description in words. The files matching {_join(f['look'])}.")
    for o in a["outputs"]:
        if "vault" in o:
            writes.append(f"Notes in your vault folder {ADDONS_FOLDER}/{o['vault']['folder']}/, and data files there "
                          "for a widget. Nothing you edited is replaced and nothing is deleted.")
        if "message" in o:
            writes.append("Short messages to you, in your Inbox (at most 3 a run).")
        if "backupCopy" in o:
            writes.append("A copy of your encrypted backup, in the place you sign in to.")
        if "mailForward" in o:
            f = o["mailForward"]
            writes.append(f"Forwards emails from your Gmail account {f['account']}, whole with their attachments, only "
                          f"to {_join(f['to'])}: only emails it read as above, each one once, at most "
                          f"{forwards_a_day(f)} a day. Past that it pauses and tells you.")
    if recipe_of(defn):
        reach.append("The place you sign in to, through Suslik's backup copying tool.")
    elif any("mailForward" in o for o in a["outputs"]):
        reach.append("Nothing on the internet. Suslik sends the forwards from your Gmail, to the addresses above only.")
    elif defn.get("domains"):
        reach.append(f"Only {_join(sorted(defn['domains']))}, to read (no other site).")
    else:
        reach.append("Nothing on the internet.")
    if any(x["kind"] == "token" for x in defn.get("auth", [])):
        gets.append(f"One key you paste here, sent only to {_join(sorted(defn['domains']))}.")
    else:
        gets.append("No keys or passwords.")
    if a.get("packages"):
        gets.append(libraries(a["packages"]))
    if a.get("notes"):
        writes.append(f"What it keeps, in the assistant's words (it is told this in every chat): \u201c{a['notes']}\u201d")
    params = [f"{k}: {v}" for k, v in (a.get("params") or {}).items()]
    return {"when": schedule_words(defn), "whenParts": schedule_parts(defn), "reads": reads, "writes": writes, "reach": reach, "gets": gets,
            "cant": ("It runs sealed off: it can't see your other data, your other add-ons and connections, the "
                     "server's keys, or anyone else's data."),
            "params": params, "recipe": recipe_of(defn) or None}


def changes(old: dict | None, new: dict, base: str = "") -> list[str]:
    """What an update adds to what the installed version (its directory: `base`) may do, first on the sheet."""
    if not is_addon(old):
        return []
    o, n = card(old), card(new)
    out = []
    if base and read_again([e["files"] for e in new["addon"].get("inputs", []) if "files" in e], files_cursors(base)):
        out.append("Reads all the files in the folder again from the start, once.")
    out += [f"Now also reads: {x}" for x in n["reads"] if x not in o["reads"]]
    out += [f"Now also writes: {x}" for x in n["writes"] if x not in o["writes"]]
    if n["reach"] != o["reach"]:
        out.append(f"Now reaches: {n['reach'][0]}")
    before = set(old["addon"].get("packages", []))
    if more := [p for p in new["addon"].get("packages", []) if p not in before]:
        out.append(f"Now also uses: {libraries(more)}")
    if n["gets"][0] != o["gets"][0]:
        out.append(f"Now takes: {n['gets'][0]}")
    if n["when"] != o["when"]:
        out.append(f"Now runs: {n['when']}")
    return out


# ── files of a proposal ──────────────────────────────────────────────────────────────────────────
def check_files(defn: dict, files) -> dict[str, str]:
    """The files that come with an add-on's proposal ({name: text}), checked; Refused with the reason."""
    if files is None:
        files = {}
    if not isinstance(files, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in files.items()):
        raise Refused("files is an object of file names and their text.")
    if not is_addon(defn):
        if files:
            raise Refused("Only an add-on comes with files.")
        return {}
    if recipe_of(defn):
        if files:
            raise Refused("A recipe add-on comes without code of its own.")
        return {}
    for name in files:
        if name not in FILES and not SAMPLE_RE.match(name):
            raise Refused(f"{name[:60]} is not a file an add-on has ({', '.join((*FILES, *SAMPLE_FILES))}).")
    for name in FILES:
        if not files.get(name, "").strip():
            raise Refused(f"An add-on comes with {name}.")
        if len(files[name].encode("utf-8")) > CODE_MAX:
            raise Refused(f"{name} is over {CODE_MAX // 1024} KB.")
        try:
            compile(files[name], name, "exec")
        except (SyntaxError, ValueError) as e:
            raise Refused(f"{name} is not valid Python ({e.__class__.__name__}).") from None
    inputs = {k for e in defn["addon"].get("inputs", []) for k in e}
    samples = {n: t for n, t in files.items() if n.startswith("samples/")}
    if sum(len(t.encode("utf-8")) for t in samples.values()) > SAMPLES_MAX:
        raise Refused(f"The samples are over {SAMPLES_MAX // 1024} KB together.")
    for n, t in samples.items():
        kind = SAMPLE_RE.match(n).group(1)
        if kind not in inputs:
            raise Refused(f"{n} is a sample of an input the add-on does not read.")
        try:
            v = json.loads(t)
        except ValueError:
            raise Refused(f"{n} is not JSON.") from None
        if kind == "slack" and not (isinstance(v, list) and all(isinstance(c, dict) for c in v)):
            raise Refused(f"{n} is a list of channels, as the Slack reader gives them.")
        if kind == "vault" and not (isinstance(v, dict) and all(isinstance(x, str) for x in v.values())):
            raise Refused(f"{n} is an object of note paths and their text, as the vault reader gives them.")
        if kind == "gmail" and not (isinstance(v, list) and all(isinstance(m, dict) and isinstance(m.get("id"), str)
                                                                for m in v)):
            raise Refused(f"{n} is a list of emails, each with its id, as the Gmail reader gives them.")
        if kind == "files":
            if not (isinstance(v, list) and all(isinstance(f, dict) and isinstance(f.get("path"), str) for f in v)):
                raise Refused(f"{n} is a list of files, each with its path and its text.")
            named = any((e.get("files") or {}).get("list") for e in defn["addon"]["inputs"])
            looks = any((e.get("files") or {}).get("look") for e in defn["addon"]["inputs"])
            if not all("seen" not in f or (looks and "text" not in f and isinstance(f["seen"], str)) for f in v):
                raise Refused(f"{n}: seen is the description of a photo or video the add-on names in look, beside its "
                              "path and without text.")
            if not all(isinstance(f.get("text"), str) or (named and "text" not in f) for f in v):
                raise Refused(f"{n} is a list of files, each with its path and its text (without text only a file the "
                              "add-on gets the name of: list).")
    for kind in inputs:
        if f"samples/{kind}.json" not in files:
            raise Refused(f"An add-on that reads {kind} comes with samples/{kind}.json: invented data its tests and "
                          "trial use.")
    return dict(files)


def write_files(base: str, files: dict[str, str]) -> None:
    """The add-on's files beside its definition (trusted directory, never the sandbox's)."""
    from connectors.engine import out as engine_out  # noqa: PLC0415
    for name in FILES:
        p = Path(base) / name
        if name in files:
            engine_out.write_text(p, files[name])
        else:
            with contextlib.suppress(OSError):
                p.unlink()
    sd = Path(base) / "samples"
    shutil.rmtree(sd, ignore_errors=True)
    for name, text in files.items():
        if name.startswith("samples/"):
            engine_out.write_text(Path(base) / name, text)


def read_files(base: str) -> dict[str, str]:
    got = {}
    for name in [*FILES, *SAMPLE_FILES]:
        with contextlib.suppress(OSError):
            got[name] = (Path(base) / name).read_text(encoding="utf-8")
    return got


# ── inputs ───────────────────────────────────────────────────────────────────────────────────────
def fresh_dir(path: str) -> None:
    """An empty directory only this side writes (mode 755: the sandbox's user reads it, never writes it)."""
    if os.path.islink(path) or os.path.isfile(path):
        os.unlink(path)
    shutil.rmtree(path, ignore_errors=True)
    os.makedirs(path, mode=0o755)
    os.chmod(path, 0o755)


def put_json(directory: str, name: str, value) -> None:
    fd = os.open(os.path.join(directory, name), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(value, f, ensure_ascii=False)


def read_vault(vault: str, folder: str) -> dict[str, str]:
    """{relative path: text} of the .md and .txt notes of one top-level vault folder: regular files only, nothing
    reached through a link at any level, no hidden part, within the caps (Refused past them)."""
    if not folder or folder.startswith(".") or "/" in folder:
        raise Refused("That is not a folder of your vault.")
    top = os.path.join(vault, folder)
    try:
        st = os.lstat(top)
    except FileNotFoundError:
        return {}
    if not stat.S_ISDIR(st.st_mode):
        raise Refused(f"Your vault's {folder} is not a plain folder.")
    got, total = {}, 0
    for d, dirs, files in os.walk(top, followlinks=False):
        dirs[:] = sorted(x for x in dirs if not x.startswith(".") and stat.S_ISDIR(os.lstat(os.path.join(d, x)).st_mode))
        for name in sorted(files):
            if name.startswith(".") or not name.lower().endswith((".md", ".txt")):
                continue
            full = os.path.join(d, name)
            try:
                fd = os.open(full, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            except OSError:
                continue
            with os.fdopen(fd, "rb") as f:
                fst = os.fstat(f.fileno())
                if not stat.S_ISREG(fst.st_mode) or fst.st_size > VAULT_MAX_FILE:
                    continue
                if len(got) >= VAULT_MAX_FILES or total + fst.st_size > VAULT_MAX_TOTAL:
                    raise Refused(f"Your vault's {folder} is larger than an add-on may read "
                                  f"({VAULT_MAX_FILES} notes, {VAULT_MAX_TOTAL // (1024 * 1024)} MB).")
                data = f.read(VAULT_MAX_FILE + 1)
            total += len(data)
            rel = os.path.relpath(full, top).replace(os.sep, "/")
            got[rel] = data.decode("utf-8", "replace")
    return got


class Slack:
    """Reads a Slack workspace with its owner's token, read methods only (SLACK_METHODS). `call(method, params,
    token) -> dict` is the transport (tests give a fake); the default is HTTPS to slack.com."""

    def __init__(self, call=None, clock=time.monotonic, sleep=time.sleep, pace: float = 1.0):
        self._call = call or self._https
        self.clock, self.sleep, self.pace = clock, sleep, pace
        self.calls = 0

    @staticmethod
    def _https(method: str, params: dict, token: str) -> dict:
        root = os.environ.get("SLACK_API_ROOT") or SLACK_API       # a stand-in's address (the install test's), else Slack's
        url = root.rstrip("/") + "/" + method + ("?" + urllib.parse.urlencode(params) if params else "")
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}", "User-Agent": "Suslik-addons/1"})
        for _ in range(3):
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    return json.loads(r.read(16 * 1024 * 1024))
            except urllib.error.HTTPError as e:
                wait = e.headers.get("Retry-After") if e.code == 429 else None
                e.close()
                if wait is None:
                    raise Refused(f"Slack answered HTTP {e.code}.") from None
                time.sleep(min(int(wait) if str(wait).isdigit() else 5, 60))
            except (urllib.error.URLError, OSError, ValueError):
                raise Refused("Slack could not be reached.") from None
        raise Refused("Slack kept asking to slow down; the rest comes next run.")

    def call(self, method: str, params: dict, token: str) -> dict:
        if method not in SLACK_METHODS:
            raise Refused(f"The Slack reader does not call {method}.")
        if self.calls and self.pace:
            self.sleep(self.pace)
        self.calls += 1
        got = self._call(method, params, token)
        if not isinstance(got, dict) or not got.get("ok"):
            err = str((got or {}).get("error", "")) if isinstance(got, dict) else ""
            if err in ("invalid_auth", "token_revoked", "account_inactive", "not_authed"):
                raise Refused("Slack did not accept the workspace's sign-in: link it again in Connections ▸ Slack.")
            raise Refused(f"Slack refused a read ({re.sub(r'[^a-z_]', '', err)[:40] or 'no reason'}).")
        return got

    def read(self, label: str, token: str, cursors: dict, now: dt.datetime, *, first_days: int = SLACK_FIRST_DAYS,
             max_messages: int = SLACK_MAX_MESSAGES, seconds: float = SLACK_SECONDS) -> tuple[list[dict], bool]:
        """(channels, complete) for one workspace: each channel the owner is in, with every message of each UTC day
        that has something new since its cursor (whole days, so the add-on can rewrite a day's note). `cursors`
        ({channel id: newest ts handed over}) is updated in place."""
        started = self.clock()
        team = self.call("auth.test", {}, token)
        workspace = str(team.get("team") or label)
        names: dict[str, str] = {}
        channels, cursor = [], ""
        listed = []
        while True:
            got = self.call("conversations.list", {"types": "public_channel,private_channel,mpim,im", "limit": 200,
                                                   "exclude_archived": "true", **({"cursor": cursor} if cursor else {})}, token)
            listed += [c for c in got.get("channels", []) if isinstance(c, dict) and (c.get("is_member") or c.get("is_im"))]
            cursor = (got.get("response_metadata") or {}).get("next_cursor") or ""
            if not cursor:
                break
        total, complete = 0, True
        first = (now - dt.timedelta(days=first_days)).timestamp()
        for c in sorted(listed, key=lambda c: str(c.get("id"))):
            if self.clock() - started > seconds or total >= max_messages:
                complete = False
                break
            cid = str(c.get("id"))
            last = cursors.get(cid)
            if last:
                day = dt.datetime.fromtimestamp(float(last), dt.timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
                oldest = day.timestamp()
            else:
                oldest = first
            msgs, cursor = [], ""
            while True:
                got = self.call("conversations.history", {"channel": cid, "oldest": f"{oldest:.6f}", "limit": 200,
                                                          **({"cursor": cursor} if cursor else {})}, token)
                msgs += [m for m in got.get("messages", []) if isinstance(m, dict) and m.get("ts")]
                cursor = (got.get("response_metadata") or {}).get("next_cursor") or ""
                if not cursor or len(msgs) + total >= max_messages:
                    break
            newest = max((float(m["ts"]) for m in msgs), default=0.0)
            if last and newest <= float(last):
                continue                                    # nothing new in this channel
            replies = []
            for m in msgs:
                if m.get("reply_count") and m.get("thread_ts") == m.get("ts"):
                    got = self.call("conversations.replies", {"channel": cid, "ts": m["ts"], "limit": 200}, token)
                    replies += [r for r in got.get("messages", [])[1:] if isinstance(r, dict) and r.get("ts")]
            out = []
            for m in sorted(msgs + replies, key=lambda m: float(m["ts"])):
                uid = str(m.get("user") or m.get("bot_id") or "")
                if uid and uid not in names:
                    names[uid] = self._name(uid, token) if m.get("user") else str(m.get("username") or "a bot")
                when = dt.datetime.fromtimestamp(float(m["ts"]), dt.timezone.utc)
                out.append({"ts": str(m["ts"]), "day": when.date().isoformat(), "time": when.strftime("%H:%M"),
                            "user": names.get(uid, "someone"), "text": str(m.get("text") or ""),
                            **({"thread_ts": str(m["thread_ts"])} if m.get("thread_ts") and m.get("thread_ts") != m["ts"] else {})})
            total += len(out)
            title = str(c.get("name") or "")
            if c.get("is_im"):
                title = names.get(str(c.get("user")), None) or self._name(str(c.get("user")), token)
            channels.append({"workspace": workspace, "label": label, "channel": title or cid, "id": cid,
                             "private": bool(c.get("is_private") or c.get("is_im") or c.get("is_mpim")),
                             "direct": bool(c.get("is_im") or c.get("is_mpim")), "messages": out})
            if newest:
                cursors[cid] = f"{newest:.6f}"
        return channels, complete

    def _name(self, uid: str, token: str) -> str:
        if not uid:
            return "someone"
        try:
            u = self.call("users.info", {"user": uid}, token).get("user") or {}
        except Refused:
            return "someone"
        p = u.get("profile") or {}
        return str(p.get("display_name") or p.get("real_name") or u.get("name") or "someone")[:80]


def slack_tokens(slack_dir: str) -> dict[str, str]:
    """{label: token} of the linked workspaces (state/slack/<label>.token, written by scripts/slack_mcp.py)."""
    got = {}
    with contextlib.suppress(OSError):
        for name in sorted(os.listdir(slack_dir)):
            if name.endswith(".token") and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", name[:-6]):
                with contextlib.suppress(OSError):
                    t = Path(slack_dir, name).read_text(encoding="utf-8").strip()
                    if t:
                        got[name[:-6]] = t
    return got


class MailRefused(Refused):
    """The google-actions service said no. `permanent`: it refused this email for good (its sender, its size), so a
    next run would be refused the same; otherwise (Gmail down, a token to refresh) the next run tries again."""

    def __init__(self, sentence: str, permanent: bool = False):
        super().__init__(sentence)
        self.permanent = permanent


class Gmail:
    """New mail and forwards through the google-actions service (addonmail.py), which holds the Google credentials and
    answers only this side. `call(path, payload) -> dict` is the transport (tests give a fake)."""

    def __init__(self, call=None):
        self._call = call or self._http

    @staticmethod
    def _http(path: str, payload: dict) -> dict:
        url = (os.environ.get("ADDON_MAIL_URL") or MAIL_URL).rstrip("/") + path
        req = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST",
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=180) as r:
                return json.loads(r.read(64 * 1024 * 1024))
        except urllib.error.HTTPError as e:
            try:
                why = str(json.loads(e.read(64 * 1024)).get("error") or "")
            except (ValueError, AttributeError, OSError):
                why = ""
            e.close()
            raise MailRefused(f"Gmail through Suslik said: {why or f'HTTP {e.code}'}"[:300],
                              permanent=why.startswith("refused:")) from None
        except (urllib.error.URLError, OSError, ValueError):
            raise MailRefused("Suslik's Google service could not be reached (is Gmail on in Connections?).") from None

    def new(self, account: str, senders: list, cursor: dict, existing: bool) -> dict:
        got = self._call("/addon/mail/new", {"account": account, "from": list(senders), "after": int(cursor.get("after") or 0),
                                              "seen": list(cursor.get("seen") or []), "existing": bool(existing)})
        if not isinstance(got, dict) or not isinstance(got.get("messages"), list):
            raise MailRefused("Suslik's Google service gave an answer that is not a list of emails.")
        return got

    def forward(self, account: str, mid: str, to: list, senders: list) -> dict:
        return self._call("/addon/mail/forward", {"account": account, "id": mid, "to": list(to), "from": list(senders)})


class Files:
    """The files of one storage folder through the google-actions service (addonfiles.py), which holds the Google
    credentials and hands over nothing outside that folder. `call(path, payload)` answers an open response (tests give a
    fake)."""

    def __init__(self, call=None, clock=time.monotonic, free=lambda d: shutil.disk_usage(d).free,
                 sleep=time.sleep):
        self._call = call or self._http
        self.clock, self.free, self.sleep = clock, free, sleep

    @staticmethod
    def _http(path: str, payload: dict):
        url = (os.environ.get("ADDON_MAIL_URL") or MAIL_URL).rstrip("/") + path
        req = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST",
                                     headers={"Content-Type": "application/json"})
        try:
            return urllib.request.urlopen(req, timeout=600)
        except urllib.error.HTTPError as e:
            try:
                why = str(json.loads(e.read(64 * 1024)).get("error") or "")
            except (ValueError, AttributeError, OSError):
                why = ""
            e.close()
            raise Refused(f"Google Drive through Suslik said: {why or f'HTTP {e.code}'}"[:300]) from None
        except (urllib.error.URLError, OSError):
            raise Refused("Suslik's Google service could not be reached (is Google on in Connections?).") from None

    def list(self, f: dict) -> list[dict]:
        ask = {k: [*f[k]] for k in ("match", "list", "look") if f.get(k)}
        try:
            with self._call("/addon/files/list", {"account": f["account"], "folder": f["folder"], "match": [], **ask}) as r:
                got = json.loads(r.read(64 * 1024 * 1024))
        except (OSError, ValueError):
            raise Refused("Suslik's Google service gave an answer that is not a list of files.") from None
        if not isinstance(got, dict) or not isinstance(got.get("files"), list):
            raise Refused("Suslik's Google service gave an answer that is not a list of files.")
        return [x for x in got["files"] if isinstance(x, dict) and isinstance(x.get("id"), str)]

    def picture(self, account: str, folder: str, fid: str) -> tuple[bytes, str]:
        """(a small picture of that photo or video, its type)."""
        try:
            with self._call("/addon/files/picture", {"account": account, "folder": folder, "id": fid}) as r:
                data, mime = r.read(PICTURE_MAX + 1), str(r.headers.get("Content-Type") or "")
                want = int(r.headers.get("Content-Length") or 0)
        except (OSError, ValueError):
            raise Refused("A picture could not be read from Google Drive.") from None
        if len(data) != want or mime not in ("image/jpeg", "image/png"):
            raise Refused("A picture came incomplete from Google Drive.")
        return data, mime

    def fetch(self, f: dict, fid: str, dest: str, most: int) -> int:
        """_fetch, tried again twice: among thousands of files, one hiccup of Google's must not lose the run."""
        for wait in (1, 5):
            try:
                return self._fetch(f, fid, dest, most)
            except Refused:
                with contextlib.suppress(OSError):
                    os.unlink(dest)
                self.sleep(wait)
        return self._fetch(f, fid, dest, most)

    def _fetch(self, f: dict, fid: str, dest: str, most: int) -> int:
        """That file's bytes at `dest` (new, never through a link); how many. Refused when it is cut short or grew past
        `most`."""
        fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
        size = 0
        try:
            with os.fdopen(fd, "wb") as w, self._call("/addon/files/get", {"account": f["account"], "folder": f["folder"],
                                                                           "id": fid}) as r:
                want = int(r.headers.get("Content-Length") or 0)
                while chunk := r.read(1024 * 1024):
                    size += len(chunk)
                    if size > most:
                        raise Refused("A file is larger than the add-on may read.")
                    w.write(chunk)
        except (OSError, ValueError):
            raise Refused("A file could not be copied from Google Drive.") from None
        if size != want:
            raise Refused("A file came incomplete from Google Drive.")
        return size

    def read(self, inputs: list[dict], d: str, cursors: dict) -> tuple[list[dict], str]:
        """(the new and changed files, a note on what is left): each copied to <d>/files/<n>; the files the
        description lists (`list`) are there every time, without a copy; those to look at also hold `look` (their folder)
        and `stamp`, which addon_look.look takes out. `cursors` ({account/folder: {file id: stamp},
        "again": {account/folder: n}}) is updated in place with what was handed over."""
        started = self.clock()
        os.makedirs(os.path.join(d, "files"), mode=0o755)
        os.chmod(os.path.join(d, "files"), 0o755)
        got, listed, total, left, large = [], [], 0, 0, 0
        for key in read_again(inputs, cursors):
            cursors[key] = {}
        for f in inputs:
            key = f"{f['account']}/{f['folder']}"
            if f.get("again"):
                cursors.setdefault(AGAIN, {})[key] = f["again"]
            all_ = self.list(f)
            there = [x for x in all_ if not x.get("listed")]
            listed += [{**{k: v for k, v in x.items() if k not in ("stamp", "listed")}, "account": f["account"],
                        **({"look": f["folder"], "stamp": str(x.get("stamp") or "")} if x.get("look") else {})}
                       for x in all_ if x.get("listed")]
            if key not in cursors and not f.get("existing"):
                cursors[key] = {x["id"]: x.get("stamp") for x in there}     # it starts now: only what comes later
                continue
            seen = {x["id"]: cursors.get(key, {}).get(x["id"]) for x in there if x["id"] in cursors.get(key, {})}
            cursors[key] = seen
            most = int(f.get("maxFileMB") or FILE_MB) * 1024 * 1024
            new = sorted((x for x in there if seen.get(x["id"]) != x.get("stamp") or x["id"] not in seen),
                         key=lambda x: (str(x.get("modified")), str(x.get("path"))))
            large += sum(int(x.get("size") or 0) > most for x in new)
            new = [x for x in new if int(x.get("size") or 0) <= most]
            while new:
                some: list[dict] = []
                for x in new[:FILES_AT_ONCE]:
                    size = int(x.get("size") or 0)
                    if len(got) + len(some) >= FILES_A_RUN or ((got or some) and total + size > FILES_BYTES_A_RUN):
                        break
                    total += size
                    some.append(x)
                if not some or self.clock() - started > FILES_SECONDS:
                    left += len(new)
                    break
                if self.free(d) - sum(int(x.get("size") or 0) for x in some) < FILES_KEEP_FREE:
                    raise Refused("The server's disk is too full to copy the files.")
                names = [f"files/{len(got) + i}" for i in range(len(some))]
                with ThreadPoolExecutor(FILES_AT_ONCE) as pool:
                    sizes = list(pool.map(lambda x, name: self.fetch(f, x["id"], os.path.join(d, name), most), some, names))
                for x, name, size in zip(some, names, sizes):
                    got.append({**{k: v for k, v in x.items() if k != "stamp"}, "size": size,
                                "account": f["account"], "file": name})
                    seen[x["id"]] = x.get("stamp")
                new = new[len(some):]
        note = f"{left} more files are waiting; they come in the next runs." if left else ""
        if large:
            note = f"{note} {large} larger than the add-on may read {'was' if large == 1 else 'were'} left out.".strip()
        return got + listed, note


AGAIN = "again"                      # in the files cursors: the description's `again` each folder was last read with


def files_cursors(base: str) -> dict:
    """What the last good run had read of its folders (Files.read's `cursors`); {} when there is none."""
    try:
        v = json.loads(Path(base, "trusted", "files-cursors.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return v if isinstance(v, dict) else {}


def read_again(inputs: list[dict], cursors: dict) -> list[str]:
    """The folders the next run reads from the start: read before, with another `again` than the description's now."""
    marks = cursors.get(AGAIN) or {}
    keys = {f"{f['account']}/{f['folder']}": f.get("again") for f in inputs}
    return [k for k, again in keys.items() if again and k in cursors and marks.get(k) != again]


def drop_files(base: str) -> None:
    """The copies a run read, gone once it ended: they are read again from where they are, never kept here."""
    shutil.rmtree(os.path.join(base, "in", "files"), ignore_errors=True)


def forwards_a_day(f: dict) -> int:
    return int(f.get("perDay") or FORWARDS_A_DAY)


def build_inputs(cid: str, defn: dict, base: str, *, vault: str | None, slack_dir: str, slack: Slack | None = None,
                 now: dt.datetime | None = None, gmail: Gmail | None = None, files: Files | None = None,
                 model=None) -> str:
    """connectors/<id>/in/, written fresh for this run from the description's inputs. Returns a note for the run's
    result when something was left for the next run ('' when all of it was read). `model` looks at photos and videos
    (addon_look.Claude)."""
    now = now or dt.datetime.now(dt.timezone.utc)
    d = os.path.join(base, "in")
    fresh_dir(d)
    note = ""
    for e in defn["addon"].get("inputs", []):
        if "vault" in e:
            if not vault:
                raise Refused("This server has no vault to read.")
            put_json(d, "vault.json", read_vault(vault, e["vault"]["folder"]))
        if "slack" in e:
            tokens = slack_tokens(slack_dir)
            cur_path = os.path.join(base, "trusted", "slack-cursors.json")
            try:
                cursors = json.loads(Path(cur_path).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                cursors = {}
            reader = slack or Slack()
            channels = []
            for label in e["slack"]["workspaces"]:
                if label not in tokens:
                    raise Refused(f"Slack workspace {label} isn't linked: link it in Connections ▸ Slack.")
                mine = cursors.setdefault(label, {})
                got, complete = reader.read(label, tokens[label], mine, now,
                                            first_days=e["slack"].get("days", SLACK_FIRST_DAYS))
                channels += got
                if not complete:
                    note = "More Slack messages are waiting; they come in the next runs."
            put_json(d, "slack.json", channels)
            pending_cursors(base, cursors)
    mail = [e["gmail"] for e in defn["addon"].get("inputs", []) if "gmail" in e]
    if mail:
        cur_path = os.path.join(base, "trusted", "gmail-cursors.json")
        try:
            cursors = json.loads(Path(cur_path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cursors = {}
        reader = gmail or Gmail()
        emails = []
        for g in mail:
            # the first run starts now, or (existing) with what is already there; later runs go on from the cursor
            cur = cursors.get(g["account"]) or {"after": 0 if g.get("existing") else int(now.timestamp() * 1000),
                                                "seen": []}
            got = reader.new(g["account"], g.get("from") or [], cur, bool(g.get("existing")) and not cursors.get(g["account"]))
            emails += [dict(m, account=g["account"]) for m in got["messages"] if isinstance(m, dict)]
            cursors[g["account"]] = {"after": int(got.get("after") or cur["after"]), "seen": list(got.get("seen") or [])[-500:]}
            if got.get("more"):
                note = "More emails are waiting; they come in the next runs."
        put_json(d, "gmail.json", emails)
        from connectors.engine import out as engine_out  # noqa: PLC0415
        engine_out.write_json(Path(base) / "trusted" / "gmail-cursors.next.json", cursors)
    folders = [e["files"] for e in defn["addon"].get("inputs", []) if "files" in e]
    if folders:
        cursors = files_cursors(base)
        reader = files or Files()
        got, said = reader.read(folders, d, cursors)
        import addon_look  # noqa: PLC0415
        saw = addon_look.look(base, got, files=reader, model=model, on=lambda: os.path.isfile(os.path.join(base, "on")))
        put_json(d, "files.json", got)
        note = " ".join(filter(None, (note, said, saw)))
        from connectors.engine import out as engine_out  # noqa: PLC0415
        engine_out.write_json(Path(base) / "trusted" / "files-cursors.next.json", cursors)
    return note


def pending_cursors(base: str, cursors: dict) -> None:
    """The Slack cursors this run would move to: kept aside and made current only when the run's notes were written
    (commit_cursors), so a failed run reads the same days again."""
    from connectors.engine import out as engine_out  # noqa: PLC0415
    engine_out.write_json(Path(base) / "trusted" / "slack-cursors.next.json", cursors)


CURSORS = ("slack-cursors", "gmail-cursors", "files-cursors")


def commit_cursors(base: str) -> None:
    for name in CURSORS:
        nxt = Path(base) / "trusted" / f"{name}.next.json"
        if nxt.exists():
            os.replace(nxt, Path(base) / "trusted" / f"{name}.json")


def drop_cursors(base: str) -> None:
    for name in CURSORS:
        with contextlib.suppress(OSError):
            os.unlink(Path(base) / "trusted" / f"{name}.next.json")


# ── outputs ──────────────────────────────────────────────────────────────────────────────────────
def walk_out(directory: str, *, max_files: int = 2000, max_file: int = 1024 * 1024,
             max_total: int = 64 * 1024 * 1024) -> dict[str, bytes]:
    """{relative path: bytes} of what a run left under out/addon/, read without following any link at any level:
    directories opened with O_NOFOLLOW|O_DIRECTORY relative to their parent, regular files with one link only, sizes
    checked before reading. Anything else (a link, a device, a hard link to elsewhere) fails the whole read."""
    from connectors.engine.addon import clean_path  # noqa: PLC0415
    got: dict[str, bytes] = {}
    total = 0
    try:
        top = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return got
    except OSError:
        raise Refused("The run's notes could not be read safely.") from None

    def walk(fd: int, prefix: str, depth: int) -> None:
        nonlocal total
        if depth > 6:
            raise Refused("The run left folders nested too deep.")
        for name in sorted(os.listdir(fd)):
            st = os.stat(name, dir_fd=fd, follow_symlinks=False)
            rel = f"{prefix}{name}"
            if stat.S_ISDIR(st.st_mode):
                sub = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                try:
                    walk(sub, rel + "/", depth + 1)
                finally:
                    os.close(sub)
                continue
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or clean_path(rel) is None:
                raise Refused("The run left something that is not a plain note.")
            if st.st_size > max_file or len(got) >= max_files or total + st.st_size > max_total:
                raise Refused("The run left more than an add-on may write.")
            ffd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
            with os.fdopen(ffd, "rb") as f:
                if os.fstat(f.fileno()).st_nlink != 1:
                    raise Refused("The run left something that is not a plain note.")
                data = f.read(max_file + 1)
            if len(data) > max_file:
                raise Refused("The run left more than an add-on may write.")
            total += len(data)
            got[rel] = data

    try:
        walk(top, "", 1)
    except OSError:
        raise Refused("The run's notes could not be read safely.") from None
    finally:
        os.close(top)
    return got


def defuse(text: str) -> str:
    """A note as Obsidian shows it but never runs: no info string on a fenced block (dataviewjs, templater…), no
    inline code that starts with = or $= (Dataview's inline queries), no Templater tag."""
    text = _FENCE.sub(lambda m: m.group(1) + m.group(2), text)
    text = _INLINE.sub(lambda m: m.group(1) + " " + m.group(2), text)
    return text.replace("<%", "<\\%")


def link_free(text: str, domains: list[str]) -> str:
    """A message with every address whose host is not one of the add-on's own replaced by "[link removed]"."""
    from connectors.engine.definition import host_allowed  # noqa: PLC0415

    def one(m):
        url = m.group(0)
        host = urllib.parse.urlsplit(url if "://" in url else "https://" + url).hostname or ""
        return url if domains and host_allowed(host, domains) else "[link removed]"
    return _URL.sub(one, text)


def _kept_bytes(target: str, owned: dict, notes: dict[str, bytes]) -> int:
    """The bytes its notes take once `notes` are written: each note once, however often it was written before."""
    size = sum(len(b) for b in notes.values())
    for rel in owned:
        if rel not in notes:
            with contextlib.suppress(OSError):
                size += os.lstat(os.path.join(target, rel)).st_size
    return size


def write_notes(cid: str, defn: dict, base: str, vault: str, notes: dict[str, bytes]) -> dict:
    """The run's notes into <vault>/Add-ons/<folder>/ through owned_notes: {wrote, kept, unchanged}."""
    import owned_notes  # noqa: PLC0415
    from connectors.engine.addon import broken_json  # noqa: PLC0415
    folder = vault_folder(defn)
    if not folder or not notes:
        return {"wrote": 0, "kept": 0, "unchanged": 0}
    for rel, data in notes.items():
        if broken_json(rel, data.decode("utf-8", "replace")):
            raise Refused(f"{rel} is not JSON, so nothing was written.")
    addons = os.path.join(vault, ADDONS_FOLDER)
    for p in (addons, os.path.join(addons, folder)):
        if os.path.islink(p) or (os.path.exists(p) and not os.path.isdir(p)):
            raise Refused(f"{os.path.relpath(p, vault)} in your vault is not a plain folder, so nothing was written.")
    os.makedirs(os.path.join(addons, folder), exist_ok=True)
    target = os.path.join(addons, folder)
    os.makedirs(os.path.join(base, "trusted"), mode=0o700, exist_ok=True)
    notes_ = owned_notes.OwnedNotes(target, os.path.join(base, "trusted", "owned.json"))
    if _kept_bytes(target, notes_.notes, notes) > TOTAL_MAX:
        raise Refused(f"The add-on's notes would pass {TOTAL_MAX // (1024 * 1024)} MB, so nothing was written.")
    wrote = kept = same = 0
    for rel, data in sorted(notes.items()):
        full = os.path.join(target, rel)
        if not notes_.makedirs(os.path.dirname(full)):
            kept += 1
            continue
        # a .json file is data a widget reads, never a note Obsidian shows: as it is, so that it stays JSON
        r = notes_.write(full, data if rel.lower().endswith(".json") else
                         defuse(data.decode("utf-8", "replace")).encode("utf-8"))
        wrote += r == "written"
        kept += r == "kept"
        same += r == "same"
    notes_.save()
    return {"wrote": wrote, "kept": kept, "unchanged": same}


def queue_messages(cid: str, defn: dict, base: str, messages: list, now: float) -> int:
    """The run's messages, links defused, into connectors/<id>/outbox/ for the gateway (at most MESSAGES_A_DAY a day)."""
    box = os.path.join(base, OUTBOX)
    os.makedirs(box, mode=0o700, exist_ok=True)
    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    count_path = os.path.join(base, "trusted", "messages-today.json")
    try:
        c = json.loads(Path(count_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        c = {}
    sent = int(c.get(day, 0)) if isinstance(c, dict) else 0
    n = 0
    for text in messages[:3]:
        if not isinstance(text, str) or not text.strip() or sent >= MESSAGES_A_DAY:
            continue
        body = link_free(text.strip()[:4000], defn.get("domains") or [])
        rec = {"id": cid, "title": defn["title"][:60], "body": body, "at": int(now)}
        name = f"{int(now * 1000)}-{secrets.token_hex(4)}.json"
        fd = os.open(os.path.join(box, name), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(rec, f, ensure_ascii=False)
        sent += 1
        n += 1
    os.makedirs(os.path.dirname(count_path), mode=0o700, exist_ok=True)
    Path(count_path).write_text(json.dumps({day: sent}), encoding="utf-8")
    return n


def queue_notice(cid: str, defn: dict, base: str, body: str, now: float) -> None:
    """A message of Suslik's own about the add-on (it paused it, and why), for his Inbox: not the add-on's words, and
    not counted against its messages a day."""
    box = os.path.join(base, OUTBOX)
    os.makedirs(box, mode=0o700, exist_ok=True)
    rec = {"id": cid, "title": defn["title"][:60], "body": body[:4000], "at": int(now), "notice": True}
    fd = os.open(os.path.join(box, f"{int(now * 1000)}-{secrets.token_hex(4)}.json"),
                 os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(rec, f, ensure_ascii=False)


def _ledger(base: str) -> dict:
    try:
        v = json.loads(Path(base, FORWARD_LEDGER).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        v = {}
    ids = v.get("ids") if isinstance(v, dict) and isinstance(v.get("ids"), dict) else {}
    days = v.get("days") if isinstance(v, dict) and isinstance(v.get("days"), dict) else {}
    return {"ids": ids, "days": days}


def _save_ledger(base: str, ledger: dict) -> None:
    from connectors.engine import out as engine_out  # noqa: PLC0415
    ids = ledger["ids"]
    if len(ids) > LEDGER_IDS:                       # the oldest go first; mail that old is not handed over again
        ids = dict(sorted(ids.items(), key=lambda kv: kv[1].get("at", 0))[-LEDGER_IDS:])
    days = dict(sorted(ledger["days"].items())[-14:])
    engine_out.write_json(Path(base) / FORWARD_LEDGER, {"ids": ids, "days": days})


def _log_forward(base: str, rec: dict) -> None:
    """One line per forward: when, which email (its id), what became of it. No address, subject or text."""
    p = Path(base) / FORWARD_LOG
    os.makedirs(p.parent, mode=0o700, exist_ok=True)
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec) + "\n")


def forward_mail(cid: str, defn: dict, base: str, ids: list, now: float, *, gmail: Gmail | None = None,
                 tz: ZoneInfo | None = None) -> dict:
    """The emails the run asked to forward, forwarded by its description's mailForward only: emails its gmail input
    handed it this run (in/gmail.json, written here), to the addresses the description names, each email once (the
    ledger: an id is written down before it is sent, so a crash never sends it twice), at most perDay a day. The day's
    cap reached with more to send: the add-on is paused (its `on` removed, as the app's Pause does) and he gets a
    notice. Returns {forwarded, again, refused, paused}."""
    done = dict(forwarded=0, again=0, refused=0, paused=False)
    if not ids:
        return done
    a = defn["addon"]
    f = next((o["mailForward"] for o in a["outputs"] if "mailForward" in o), None)
    if f is None:
        raise Refused("It asked to forward emails, but its description does not say it forwards any.")
    senders = next((e["gmail"].get("from") or [] for e in a.get("inputs", [])
                    if "gmail" in e and e["gmail"]["account"] == f["account"]), None)
    if senders is None:
        raise Refused("It forwards mail of an account it does not read.")
    try:
        given = json.loads(Path(base, "in", "gmail.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        given = []
    given = {m.get("id") for m in given if isinstance(m, dict) and m.get("account") == f["account"]}
    cap = forwards_a_day(f)
    day = dt.datetime.fromtimestamp(now, tz or owner_tz()).strftime("%Y-%m-%d")
    ledger = _ledger(base)
    reader = gmail or Gmail()
    for mid in ids:
        if not isinstance(mid, str) or mid not in given:
            raise Refused("It asked to forward an email Suslik did not read for it in this run, so nothing more was "
                          "forwarded.")
        if mid in ledger["ids"]:
            done["again"] += 1
            continue
        if int(ledger["days"].get(day, 0)) >= cap:
            done["paused"] = True
            break
        ledger["ids"][mid] = {"at": int(now), "state": "pending"}
        _save_ledger(base, ledger)
        try:
            reader.forward(f["account"], mid, f["to"], senders)
        except MailRefused as e:
            if not e.permanent:
                del ledger["ids"][mid]                  # it did not go out: the next run tries it again
                _save_ledger(base, ledger)
                raise Refused(f"A forward failed and is tried again next run. {e.sentence}") from None
            ledger["ids"][mid] = {"at": int(now), "state": "refused"}
            done["refused"] += 1
        else:
            ledger["ids"][mid] = {"at": int(now), "state": "sent"}
            ledger["days"][day] = int(ledger["days"].get(day, 0)) + 1
            done["forwarded"] += 1
        _save_ledger(base, ledger)
        _log_forward(base, {"at": int(now), "id": mid, "state": ledger["ids"][mid]["state"]})
    if done["paused"]:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(os.path.join(base, "on"))
        queue_notice(cid, defn, base, f"Suslik paused this add-on: it forwarded {cap} emails today, as many as it may "
                     "in a day, and more were waiting. Nothing more is forwarded until you turn it on again in Settings "
                     "▸ Connections ▸ Your add-ons; the emails still waiting are forwarded then.", now)
    return done


def take_messages(root: str, limit: int = 20) -> list[dict]:
    """The queued messages of every add-on, oldest first, removed as they are handed over (the gateway's pull)."""
    got = []
    with contextlib.suppress(OSError):
        for cid in sorted(os.listdir(root)):
            box = os.path.join(root, cid, OUTBOX)
            if not cid.startswith("my-") or not os.path.isdir(box):
                continue
            for name in sorted(os.listdir(box)):
                if len(got) >= limit:
                    return got
                p = os.path.join(box, name)
                try:
                    rec = json.loads(Path(p).read_text(encoding="utf-8"))
                    os.unlink(p)
                except (OSError, ValueError):
                    with contextlib.suppress(OSError):
                        os.unlink(p)
                    continue
                if isinstance(rec, dict) and isinstance(rec.get("body"), str):
                    got.append({"id": str(rec.get("id")), "title": str(rec.get("title", ""))[:60],
                                "body": rec["body"][:4000], "at": int(rec.get("at") or 0),
                                **({"notice": True} if rec.get("notice") is True else {})})
    return got


# ── runs, as the apps show them ──────────────────────────────────────────────────────────────────
def runs(base: str) -> list[dict]:
    try:
        v = json.loads(Path(base, RUN_FILE).read_text(encoding="utf-8"))
        return [r for r in v.get("runs", []) if isinstance(r, dict)] if isinstance(v, dict) else []
    except (OSError, ValueError):
        return []


def record_run(base: str, rec: dict) -> None:
    from connectors.engine import out as engine_out  # noqa: PLC0415
    engine_out.write_json(Path(base) / RUN_FILE, {"runs": ([rec] + runs(base))[:HISTORY]})


def last_started(base: str) -> dt.datetime | None:
    r = runs(base)
    if not r:
        return None
    with contextlib.suppress(ValueError, TypeError, KeyError):
        return dt.datetime.fromtimestamp(int(r[0]["at"]), dt.timezone.utc)
    return None


def view(defn: dict, base: str, *, on: bool, now: dt.datetime | None = None) -> dict:
    """The row's `addon` block (API.md "Add-ons")."""
    now = now or dt.datetime.now(dt.timezone.utc)
    history = runs(base)
    last = history[0] if history else None
    nxt = scheduled_next(defn, last_started(base), now) if on and not recipe_of(defn) else None
    c = card(defn)
    prev = previous_digest(base)
    proof = None
    with contextlib.suppress(OSError, ValueError):
        proof = json.loads(Path(base, "proof.json").read_text(encoding="utf-8"))
    return {
        "schedule": c["when"], "scheduleParts": schedule_parts(defn, now), "reads": c["reads"], "writes": c["writes"], "reach": c["reach"], "gets": c["gets"],
        "recipe": c["recipe"],
        "lastRun": ({"at": int(last.get("at") or 0), "ok": bool(last.get("ok")), "did": str(last.get("did") or ""),
                     "why": str(last.get("why") or ""), **({"error": str(last["error"])} if last.get("error") else {}),
                     **({"digest": last["digest"]} if last.get("digest") else {})}
                    if last else None),
        "lastOk": next((int(r.get("at") or 0) for r in history if r.get("ok")), None),
        "nextRun": int(nxt.timestamp()) if nxt else None,
        "previous": {"digest": prev} if prev else None,
        "folder": f"{ADDONS_FOLDER}/{vault_folder(defn)}" if vault_folder(defn) else None,
        "tests": (proof or {}).get("tests", {}).get("passed") if isinstance(proof, dict) else None,
    }


def state_of(defn: dict, base: str, on: bool) -> tuple[str, str]:
    """(state, detail) in the apps' one set of states."""
    if not on:
        return "off", "Paused."
    r = runs(base)
    if not r:
        return "connected", "Waiting for its first run."
    if r[0].get("ok"):
        return "connected", str(r[0].get("did") or "Ran.")
    return "failed", str(r[0].get("why") or "The last run failed.")


# ── what the assistant knows of them ─────────────────────────────────────────────────────────────
NOTES_FILE = "addon-notes.md"        # in the assistant's home; openclaw/hooks/addon-notes gives it to every turn
NOTES_MAX = 8000                     # characters: it is in every prompt


def what_they_keep(defns: list[dict]) -> str:
    """What the assistant is told of the add-ons that are on and keep notes: for each its folder and its own text
    (`addon.notes`; its blurb when it has none). '' when there is none."""
    rows = []
    for d in defns:
        folder = vault_folder(d)
        if folder:
            rows.append(f"- {d['title']} ({d['id']}), folder {ADDONS_FOLDER}/{folder}/ of the vault: "
                        f"{' '.join((d['addon'].get('notes') or d['blurb']).split())}\n")
    if not rows:
        return ""
    text = ("# What his add-ons keep\n\nThese add-ons of the owner are on. Each keeps its notes in the vault up to date by "
            "itself. When a question is about what one of them keeps, open its notes and answer from them, before you "
            "look anywhere else or say you do not know.\n\n")
    for i, row in enumerate(rows):
        if len(text) + len(row) > NOTES_MAX:
            return text + f"- and {len(rows) - i} more: `addons.py list` (skill addons) names them and their folders\n"
        text += row
    return text


# ── rollback ─────────────────────────────────────────────────────────────────────────────────────
def keep_previous(base: str) -> None:
    """Before an update is installed: the installed version's definition and files go to previous/ (one kept)."""
    p = os.path.join(base, PREVIOUS)
    shutil.rmtree(p, ignore_errors=True)
    if not os.path.isfile(os.path.join(base, "definition.json")):
        return
    os.makedirs(p, mode=0o700)
    for name in ("definition.json", *FILES, "proof.json"):
        src = os.path.join(base, name)
        if os.path.isfile(src) and not os.path.islink(src):
            shutil.copyfile(src, os.path.join(p, name))
    if os.path.isdir(os.path.join(base, "samples")):
        shutil.copytree(os.path.join(base, "samples"), os.path.join(p, "samples"), symlinks=False)


def digest_in(directory: str) -> str | None:
    """The digest of the version whose files are in `directory` (what he approved it by); None when there is none."""
    from connectors.engine import definition  # noqa: PLC0415
    try:
        text = Path(directory, "definition.json").read_text(encoding="utf-8")
        return definition.digest(text, None, read_files(directory) or None)
    except (OSError, ValueError):
        return None


def previous_digest(base: str) -> str | None:
    return digest_in(os.path.join(base, PREVIOUS))


def roll_back(base: str) -> dict:
    """Put previous/ back; the version it replaces is dropped (a rollback is not a new update). Returns the
    definition put back."""
    from connectors.engine import definition  # noqa: PLC0415
    p = os.path.join(base, PREVIOUS)
    text = Path(p, "definition.json").read_text(encoding="utf-8")
    defn = definition.load(text, custom=True)
    files = read_files(p)
    for name in ("definition.json", "proof.json"):
        with contextlib.suppress(OSError):
            shutil.copyfile(os.path.join(p, name), os.path.join(base, name))
    write_files(base, files)
    shutil.rmtree(p, ignore_errors=True)
    return defn


def same_reach(a: dict, b: dict) -> bool:
    return sorted(a.get("domains") or []) == sorted(b.get("domains") or []) and \
        [x["kind"] for x in a.get("auth", [])] == [x["kind"] for x in b.get("auth", [])]
