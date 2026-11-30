#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Render WhatsApp messages (KnugiHK whatsapp-chat-exporter JSON) into the vault, in the SAME
structure/format as the Telegram backup (telegram-backup/bin/build-vault.py):

  <vault>/WhatsApp/<slug>/<slug>.md          (single file; chats <= --split-threshold messages)
  <vault>/WhatsApp/<slug>/<slug> (YYYY).md   (per-year files; chats over the threshold — e.g. a long family chat)
  <vault>/WhatsApp/+<number>/<slug>/…        (chats of every OTHER WhatsApp account than --primary,
                                             so the same partner on two numbers never collides and
                                             the primary account's paths/links stay unchanged;
                                             their media keys are <prefix>/+<number>/…, as
                                             scripts/whatsapp-import.sh uploads them)

slug = chat name with spaces→underscores. Notes are OLDEST-FIRST with YAML frontmatter, blocks of
`**YYYY-MM-DD HH:MM · Sender**` and `![label](S3-url)` media embeds. Number-only senders/chat titles
are replaced with Google-contact names (--contacts). Also writes data sidecar whatsapp-messages.jsonl
(on the data volume) for the post-backfill graph feeder. STDLIB only. Idempotent; cleanup only
deletes files that start like a note write_note() writes (is_job_note) AND still have the content hash
this job recorded when it wrote them (owned_notes.py); a note the user edited or made is never changed.
"""
import argparse
import base64
import errno
import hashlib
import hmac
import json
import os
import re
import stat
import sys
import unicodedata
import urllib.parse
from collections import defaultdict
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config"))
import instance_settings as settings  # noqa: E402  (docs/PACKAGING.md)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from owned_notes import OwnedNotes, grew_from  # noqa: E402  (only notes this job provably wrote are changed)
VAULT_DIR = os.environ.get("VAULT_DIR") or settings.get("VAULT_HOST_DIR")
OUT_MD_DIR = os.path.join(VAULT_DIR, "WhatsApp")
OUT_JSONL = os.path.join(ROOT, "whatsapp-importer", "data", "whatsapp-messages.jsonl")

# Your identity: from_me messages render as this name (mirrors Telegram's SELF_NAME).
SELF_NAME = os.environ.get("WHATSAPP_SELF_NAME") or settings.get("OWNER_NAME")
SPLIT_THRESHOLD = int(os.environ.get("WHATSAPP_SPLIT_THRESHOLD", "10000"))

# Encrypted-media proxy mode: when MEDIA_PROXY_BASE + an HMAC secret are set, media links point at
# the decrypting proxy (https://$DOMAIN/secure/media) with a per-object capability token, instead of
# a public S3 URL. Key = "<MEDIA_KEY_PREFIX>/<rel>" (NFC) — must match the crypt remote's path and
# the proxy's canonicalization exactly. See docs/MEDIA_ENCRYPTION_PROXY_SPEC.md.
MEDIA_PROXY_BASE = os.environ.get("MEDIA_PROXY_BASE", "").rstrip("/")
MEDIA_KEY_PREFIX = os.environ.get("MEDIA_KEY_PREFIX", "WhatsApp/media").strip("/")
_SECRET_FILE = os.environ.get("MEDIA_HMAC_SECRET_FILE", "")
MEDIA_HMAC_SECRET = b""
if _SECRET_FILE and os.path.exists(_SECRET_FILE):
    with open(_SECRET_FILE, "rb") as _sf:
        MEDIA_HMAC_SECRET = _sf.read().strip()
PROXY_MODE = bool(MEDIA_PROXY_BASE and MEDIA_HMAC_SECRET)


def media_token(key: str) -> str:
    mac = hmac.new(MEDIA_HMAC_SECRET, key.encode("utf-8"), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(mac).decode().rstrip("=")

_TAG = re.compile(r'<[^>]+>')                      # wtsexporter injects <br>, <a href=…> into text
MEDIA_MISSING = "The media is missing"
# extensions Obsidian/publish render inline via ![](url) (mirrors build-vault.py)
IMG_EXT = {"jpg", "jpeg", "png", "gif", "webp", "svg", "avif"}
VID_EXT = {"mp4", "webm", "mov", "m4v", "ogv", "3gp"}
AUD_EXT = {"mp3", "wav", "ogg", "m4a", "opus", "aac", "flac", "oga"}
INLINE_EXT = IMG_EXT | VID_EXT | AUD_EXT


def slugify(name: str) -> str:
    """Chat display name → folder/file slug: spaces→underscores, drop path-unsafe chars (Cyrillic
    and dots/parens kept, matching the Telegram slugs like Ника_Пример_ЧП, Alex_NY, 04.05)."""
    s = re.sub(r'\s+', '_', (name or "").strip())
    s = re.sub(r'[\\/:*?"<>|\x00-\x1f]', '_', s)
    s = re.sub(r'_+', '_', s).strip('_')
    return s[:100] or "unknown"


def _clean(s) -> str:
    return " ".join(_TAG.sub(" ", str(s or "")).split())


def _is_media_path(data: str) -> bool:
    d = data.replace("\\", "/")
    return "<" not in d and ("/Media/" in d or d.startswith("Media/"))


def load_contacts(path: str) -> dict:
    if not path:
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}


def enrich(name: str, contacts: dict) -> str:
    if not contacts or not name:
        return name
    digits = re.sub(r"\D", "", name)
    if not digits or digits != name.strip() or not (7 <= len(digits) <= 15):
        return name
    return (contacts.get("by_digits", {}).get(digits)
            or contacts.get("by_last10", {}).get(digits[-10:]) or name)


def msg_ts(m: dict) -> int:
    raw = m.get("timestamp", m.get("date", 0))
    try:
        ts = int(float(raw))
    except (TypeError, ValueError):
        return 0
    return ts // 1000 if ts > 1_000_000_000_000 else ts


def is_media_row(m: dict) -> bool:
    return bool(m.get("media"))


def split_media(m: dict) -> tuple[str, str, str]:
    """(text, media_path, mime). Media rows: text=caption, path=`data` only if a real /Media/ path."""
    if is_media_row(m):
        data = str(m.get("data") or "")
        caption = _clean(m.get("caption"))
        mime = str(m.get("mime") or "")
        if data and data != MEDIA_MISSING and _is_media_path(data):
            return (caption, data, mime)
        text = caption or ("" if data == MEDIA_MISSING else _clean(data))
        return (text, "", mime)
    return (_clean(m.get("data")), "", "")


def media_rel(path: str) -> str:
    """Path relative to the WhatsApp Media/ root — the object's key suffix in the bucket."""
    p = str(path).replace("\\", "/")
    i = p.find("/Media/")
    if i != -1:
        return p[i + len("/Media/"):]
    if p.startswith("Media/"):
        return p[len("Media/"):]
    return p.rsplit("/", 1)[-1]


def media_url(path: str, base: str, sub: str = "") -> str:
    """The link of a media file; `sub` is the account folder ('' for the primary, '+<number>')."""
    if not path:
        return ""
    rel = f"{sub}/{media_rel(path)}" if sub else media_rel(path)
    if PROXY_MODE:
        key = unicodedata.normalize("NFC", f"{MEDIA_KEY_PREFIX}/{rel}")
        return f"{MEDIA_PROXY_BASE}/m/{urllib.parse.quote(key)}?t={media_token(key)}"
    if not base:
        return ""
    return base.rstrip("/") + "/" + urllib.parse.quote(rel)


def media_label(mime: str, ext: str, fn: str) -> str:
    mime = mime or ""
    if mime.startswith("image/") or ext in IMG_EXT:
        return "🩷 Sticker" if ext == "webp" else "🖼 Photo"
    if mime.startswith("video/") or ext in VID_EXT:
        return "🎬 Video"
    if mime.startswith("audio/") or ext in AUD_EXT:
        return "🎤 Voice message" if (ext in {"opus", "ogg", "oga"} or "ogg" in mime) else "🎵 Audio"
    if mime in ("text/x-vcard", "text/vcard"):
        return "👤 Contact"
    if fn:
        return f"📎 {fn}"
    return "📎 Media"


def is_group_chat(jid: str, chat: dict) -> bool:
    return bool(chat.get("type") == "group" or chat.get("is_group")
                or str(jid).endswith("@g.us") or str(jid).endswith("@broadcast"))


def msg_sender(m: dict, chat_name: str, is_group: bool, contacts: dict) -> str:
    if m.get("from_me"):
        return SELF_NAME
    if is_group:
        return enrich(m.get("sender") or m.get("name") or m.get("sender_jid") or "?", contacts)
    return chat_name


def account_of(path: str) -> str:
    """result.<number>.json -> <number> (the owner's WhatsApp account); '' when not encoded."""
    m = re.fullmatch(r"result\.(\d{6,15})\.json", os.path.basename(path))
    return m.group(1) if m else ""


def account_dir(account: str, primary: str) -> str:
    """Vault sub-folder for an account: '' for the primary (paths unchanged), '+<number>' otherwise."""
    return "" if not account or account == primary else f"+{account}"


def records_from(obj: dict, media_base: str = "", contacts: dict | None = None, account: str = "",
                 primary: str = ""):
    """Yield normalized message records grouped later by chat. chat=display name (enriched)."""
    contacts = contacts or {}
    sub = account_dir(account, primary)                     # where its media is in the store, as its notes
    for jid, chat in obj.items():
        if not isinstance(chat, dict):
            continue
        raw = chat.get("name") or str(jid).split("@", 1)[0]
        is_group = is_group_chat(jid, chat)
        name = raw if is_group else enrich(raw, contacts)
        for mid, m in (chat.get("messages") or {}).items():
            if not isinstance(m, dict):
                continue
            media = is_media_row(m)
            text, mpath, mime = split_media(m)
            if not text and not media:
                continue
            ts = msg_ts(m)
            rel = media_rel(mpath) if media else ""
            fn = rel.rsplit("/", 1)[-1] if rel else ""
            ext = fn.rsplit(".", 1)[-1].lower() if "." in fn else ""
            url = media_url(mpath, media_base, sub) if media else ""
            yield {
                "account": account,
                "jid": jid,
                "chat": name,
                "chat_type": "group" if is_group else "private",
                "msg_id": str(mid),
                "key_id": str(m.get("key_id") or ""),
                "ts": ts,
                "iso": datetime.fromtimestamp(ts, timezone.utc).isoformat() if ts else "",
                "from_me": bool(m.get("from_me")),
                "sender": msg_sender(m, name, is_group, contacts),
                "text": text,
                "media": media,
                "mime": mime,
                "media_url": url,
                "media_ext": ext,
                "label": media_label(mime, ext, fn) if media else "",
            }


def block(r: dict) -> str:
    """One message block, identical shape to build-vault.py."""
    # F-029: render the (absolute) epoch in UTC — the feeder treats this header as UTC, and line 204's
    # `iso` field is already UTC; naive LOCAL here caused a ~tz-offset skew in the stored valid_at.
    ts = datetime.fromtimestamp(r["ts"], timezone.utc).strftime("%Y-%m-%d %H:%M") if r["ts"] else "0000-00-00 00:00"
    b = f"**{ts} · {r['sender']}**  \n"
    if r["media"]:
        lbl = r["label"] or "📎 Media"
        url = r["media_url"]
        ext = r.get("media_ext", "")
        if url:
            if ext in IMG_EXT and ext != "svg":
                b += f"![{lbl}]({url})\n"                              # raster image -> inline
            elif ext in VID_EXT:
                b += f'<video controls preload="none" src="{url}"></video>\n'   # inline player
            elif ext in AUD_EXT:
                b += f'<audio controls preload="none" src="{url}"></audio>\n'   # voice note / audio
            else:
                b += f"[{lbl}]({url})\n"                              # svg/doc/other -> download link
        else:
            b += f"{lbl} _(missing)_\n"
        if r["text"]:
            b += "\n" + r["text"] + "\n"
    else:
        b += r["text"] + "\n"
    return b


def write_note(path: str, name: str, title: str, ctype: str, chat_id: str, msgs: list[dict]) -> str:
    content = note_bytes(name, title, ctype, chat_id, msgs)
    # unchanged -> skip (LiveSync-friendly); a note that isn't provably ours (edited, or the user's) is kept.
    # A note from before the ledger is ours only if it is an earlier render that the new one extends.
    return notes().write(path, content, legacy=lambda old: grew_from(old, content))


def note_bytes(name: str, title: str, ctype: str, chat_id: str, msgs: list[dict]) -> bytes:
    out = ["---", "tags: [whatsapp]", f'aliases: ["{name}"]', f"chat_id: {chat_id}", "---", "",
           f"# {title}", f"\n> WhatsApp · {ctype} · {len(msgs)} messages · oldest first\n"]
    out += [block(r) for r in msgs]
    return "\n".join(out).encode("utf-8")


_NOTES: OwnedNotes | None = None


def notes() -> OwnedNotes:
    """This run's ledger of notes it wrote, beside the jsonl sidecar on the data volume (never in the vault)."""
    global _NOTES
    root = os.path.abspath(OUT_MD_DIR)
    ledger = os.path.join(os.path.dirname(os.path.abspath(OUT_JSONL)), "owned-notes.json")
    if _NOTES is None or _NOTES.root != root or _NOTES.ledger != ledger:
        _NOTES = OwnedNotes(root, ledger)
    return _NOTES


def is_owned(path: str) -> bool:
    """Whether `path` still has a content hash this job recorded when it wrote it."""
    return notes().owns(path)[0]


# How every note write_note() writes starts: its whole header, then the first message. The title is the alias,
# plus the year in a yearly note. A name goes in as it is (quotes, line breaks, any length). chat_id is the part
# of the JID before "@", which is not always digits ("111-222", "status"). A chat export (import-export.py)
# always has a `source:` line, so it never matches. This shows the format, not who wrote the file.
JOB_NOTE = re.compile(
    rb'---\ntags: \[whatsapp\]\naliases: \["(.*?)"\]\n'
    rb'chat_id: [^@\s"\'\[\]]*\n---\n\n'
    rb'# \1(?: \((?:0|[1-9][0-9]{0,3})\))?\n\n'
    rb'> WhatsApp \xc2\xb7 (?:private|group) \xc2\xb7 [1-9][0-9]* messages \xc2\xb7 oldest first\n\n\*\*',
    re.DOTALL)


def _version(st: os.stat_result) -> tuple:
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def is_job_note(name: str, dir_fd: int | None = None) -> bool:
    """Whether `name` (in the open folder `dir_fd`, if given) is a regular file, not a link, that starts like
    a note of this job and did not change during the check. False when it can't be read. Line endings count
    as in write_note(), which leaves a note alone when only they differ. Edits below the start don't matter."""
    try:
        if not stat.S_ISREG(os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode):
            return False
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
        try:
            before = os.fstat(fd)
            if not stat.S_ISREG(before.st_mode):
                return False
            with open(fd, "rb", closefd=False) as f:
                data = f.read()
            after = os.fstat(fd)
            if not JOB_NOTE.match(data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")):
                return False
            named = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            return _version(before) == _version(after) == _version(named)
        finally:
            os.close(fd)
    except OSError:
        return False


def write_chat(recs: list[dict], base: str | None = None) -> int:
    """Write one chat's folder of notes (single file, or per-year when over the threshold).
    Idempotent: unchanged files keep their mtime; this job's stale notes (after a re-split) are removed."""
    import glob as _glob
    name = recs[0]["chat"]
    ctype = recs[0]["chat_type"]
    chat_id = str(recs[0]["jid"]).split("@", 1)[0]
    slug = slugify(name)
    note_dir = os.path.join(base or OUT_MD_DIR, slug)
    if not notes().makedirs(note_dir):                    # a file or link of the user's where the folder goes
        return 0
    msgs = sorted(recs, key=lambda r: r["ts"])        # oldest first (full-second ts)

    targets: dict[str, tuple] = {}
    if len(msgs) > SPLIT_THRESHOLD:
        by_year: dict[int, list] = defaultdict(list)
        for r in msgs:
            yr = datetime.fromtimestamp(r["ts"], timezone.utc).year if r["ts"] else 0  # F-029: UTC, consistent with header
            by_year[yr].append(r)
        for yr in sorted(by_year):
            targets[os.path.join(note_dir, f"{slug} ({yr}).md")] = (f"{name} ({yr})", by_year[yr])
    else:
        targets[os.path.join(note_dir, f"{slug}.md")] = (name, msgs)

    for path, (title, ms) in targets.items():
        write_note(path, name, title, ctype, chat_id, ms)
    # remove only this slug's STALE notes (e.g. a chat that re-split) that start like this job's
    for old in (_glob.glob(os.path.join(note_dir, _glob.escape(slug) + ".md"))
                + _glob.glob(os.path.join(note_dir, _glob.escape(slug) + " (*).md"))):
        if old in targets:
            continue
        if is_job_note(old) and is_owned(old):
            os.remove(old)
        elif is_job_note(old):
            notes().kept += 1
        elif os.path.isdir(old) and not os.path.islink(old):    # still stops the run, as os.remove() would
            raise IsADirectoryError(errno.EISDIR, os.strerror(errno.EISDIR), old)
    return len(targets)


def prune_folder(folder: str) -> bool:
    """Delete a chat folder if EVERY entry is a note of this job (is_job_note), else keep all of it. Works in
    the opened folder, so swapping its path can't move a delete elsewhere; never enters a subfolder or
    follows a link. Each note is checked again right before its delete; if that fails, the rest stays. Only
    an empty folder is removed. True when it is gone; a real delete error stops the run."""
    if os.path.islink(folder):
        raise OSError("Cannot call rmtree on a symbolic link")       # still stops the run, as rmtree() would
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        names = os.listdir(fd)
        if not names or not all(n.endswith(".md") and is_job_note(n, fd) and is_owned(os.path.join(folder, n))
                                for n in names):
            return False
        for n in names:
            if not is_job_note(n, fd) or not is_owned(os.path.join(folder, n)):
                return False
            os.unlink(n, dir_fd=fd)
        opened, named = os.fstat(fd), os.lstat(folder)
        if (opened.st_dev, opened.st_ino) != (named.st_dev, named.st_ino):
            return False                                 # another folder (or a link) is there now
        try:
            os.rmdir(folder)
        except OSError as e:
            if e.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                raise
            return False                                 # a file was added meanwhile
        return True
    finally:
        os.close(fd)


def prune_orphans(kept_slugs: set[str], base: str | None = None) -> int:
    """Remove chat folders under WhatsApp/ that aren't in THIS run (e.g. a chat renamed number→name
    when a Google contact was saved). Heavily guarded: no-op on an empty run; only inside the
    WhatsApp/ dir; only folders where every entry starts like a note of this job (prune_folder). Others
    are left: by name when an entry isn't *.md, else only counted."""
    if not kept_slugs:
        return 0
    root = os.path.realpath(OUT_MD_DIR)
    base = os.path.realpath(base or OUT_MD_DIR)
    if os.path.basename(root) != "WhatsApp" or not os.path.isdir(base):
        return 0
    if base != root and (os.path.dirname(base) != root or not os.path.basename(base).startswith("+")):
        return 0                                         # only WhatsApp/ itself or WhatsApp/+<number>/
    removed = kept = 0
    for entry in os.listdir(base):
        d = os.path.join(base, entry)
        if not os.path.isdir(d) or entry in kept_slugs:
            continue
        contents = os.listdir(d)
        if contents and all(f.endswith(".md") for f in contents):
            if prune_folder(d):
                removed += 1
            else:
                kept += 1
        else:
            print(f"  ~ prune: keeping non-note folder {entry!r}", file=sys.stderr)
    if kept:                                             # no names: they can be somebody's own folders
        print(f"  ~ prune: kept {kept} folder(s) with files not recognised as this job's", file=sys.stderr)
    return removed


def load_inputs(paths: list[str], media_base: str, contacts: dict, primary: str = "") -> list[dict]:
    """Load every result(.<number>).json; records carry their account. Messages are unique per
    (account, chat jid, key id) — a repeated key (e.g. the same file passed twice) is dropped."""
    files: list[str] = []
    for p in paths:
        if os.path.isdir(p):
            files += [os.path.join(p, f) for f in sorted(os.listdir(p)) if f.endswith(".json")]
        else:
            files.append(p)
    recs: list[dict] = []
    for fp in files:
        try:
            with open(fp, encoding="utf-8") as f:
                obj = json.load(f)
        except (OSError, json.JSONDecodeError) as e:
            print(f"  ✗ {fp}: {e}", file=sys.stderr)
            continue
        recs += list(records_from(obj, media_base, contacts, account_of(fp), primary))
    seen, out = set(), []
    for r in recs:
        k = (r["account"], r["jid"], r.get("key_id") or r["msg_id"])
        if k not in seen:
            seen.add(k)
            out.append(r)
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("inputs", nargs="+", help="result.json file(s) or directory from wtsexporter")
    ap.add_argument("--media-base-url", default="")
    ap.add_argument("--contacts", default="")
    ap.add_argument("--prune", action="store_true",
                    help="remove WhatsApp/ chat folders not in this (FULL) render when every file in them "
                         "starts like a note of this job (text added below that start doesn't protect "
                         "it). Only use it on a complete render.")
    ap.add_argument("--primary", default=os.environ.get("WHATSAPP_PRIMARY", ""),
                    help="account (number) whose chats live directly under WhatsApp/; others go to "
                         "WhatsApp/+<number>/. Default: the first input's account.")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    contacts = load_contacts(args.contacts)
    primary = args.primary or next((account_of(p) for p in args.inputs if account_of(p)), "")
    recs = load_inputs(args.inputs, args.media_base_url, contacts, primary)
    if not recs:
        sys.exit("no messages parsed (check the wtsexporter JSON path/schema)")

    by_chat: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for r in recs:
        # group by destination folder slug, NOT by r["jid"]: a contact with multiple numbers
        # (or a group migrated to a new JID) maps to ONE folder. Grouping by jid made each
        # number a separate write_chat on the same slug, whose stale-note cleanup wiped
        # the other number's exclusive year files (e.g. Anta's 2016 under an old number).
        by_chat[(account_dir(r["account"], primary), slugify(r["chat"]))].append(r)
    media_n = sum(1 for r in recs if r["media"])
    print(f"parsed {len(recs)} messages ({media_n} media) · {len(by_chat)} chats")
    if args.dry_run:
        return

    os.makedirs(os.path.dirname(OUT_JSONL), exist_ok=True)
    tmp = OUT_JSONL + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        for r in sorted(recs, key=lambda x: (x["ts"], x["jid"], x["msg_id"])):
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    os.replace(tmp, OUT_JSONL)

    files, kept = 0, defaultdict(set)
    for (adir, slug), rs in by_chat.items():
        if rs:
            files += write_chat(rs, os.path.join(OUT_MD_DIR, adir) if adir else None)
            kept[adir].add(slug)
    kept[""] |= {a for a in kept if a}                   # account folders are not orphans
    pruned = 0
    if args.prune:
        for adir, slugs in kept.items():
            pruned += prune_orphans(slugs, os.path.join(OUT_MD_DIR, adir) if adir else None)
    notes().save()
    if notes().kept:                                     # no names: they can be the owner's own titles
        print(f"  ~ kept {notes().kept} note(s) or folder(s) as they are: edited or not written by this job",
              file=sys.stderr)
    print(f"wrote {OUT_JSONL} + {files} note files across {len(by_chat)} chats under {OUT_MD_DIR}/"
          + (f"; pruned {pruned} orphan folders" if args.prune else ""))


if __name__ == "__main__":
    main()
