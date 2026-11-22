#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Import a Telegram Desktop *HTML* export (messages*.html + media folders) into a
tdl-style export.json + media dir that build-vault.py renders. Like tg-desktop-import.py
but for the HTML flavor (no result.json). Handles 'joined' messages (which omit the
sender name and inherit the previous one) and the deleted-account sender.

  tg-html-import.py --export-dir <ChatExport_dir> --work <work> --friend-id <id>
                    [--self-id <id>] [--self-name "Deleted Account"]
"""
import sys, os, re, json, glob, html, shutil, argparse, datetime
from pathlib import Path

sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or str(Path(__file__).resolve().parents[2] / "config"))
import instance_settings as settings  # noqa: E402

_SELF_ID = settings.get("TELEGRAM_EXPORT_SELF_ID")  # the owner's id inside the export

FOLDERS = ("photos", "images", "video_files", "round_video_messages", "video_messages",
           "voice_messages", "stickers", "files")
KIND = {"photos": "photo", "images": "photo", "video_files": "video",
        "round_video_messages": "video_message", "video_messages": "video_message",
        "voice_messages": "voice", "stickers": "sticker", "files": "file"}
IMG = {"jpg", "jpeg", "png", "gif", "webp"}
VID = {"mp4", "mov", "webm", "m4v"}

MSG = re.compile(r'<div class="message ([^"]*)"[^>]*id="message(-?\d+)"(.*?)(?=<div class="message |\Z)', re.S)
FROM = re.compile(r'<div class="from_name">\s*(.*?)\s*</div>', re.S)
DATE = re.compile(r'date[^"]*"[^>]*title="([^"]+)"')
TEXT = re.compile(r'<div class="text">(.*?)</div>', re.S)
MEDIA = re.compile(r'href="((?:%s)/[^"]+)"' % "|".join(FOLDERS))

def htmlfiles(d):
    def key(f):
        m = re.search(r'messages(\d*)\.html$', os.path.basename(f))
        return int(m.group(1)) if (m and m.group(1)) else 0
    return sorted(glob.glob(os.path.join(d, "messages*.html")), key=key)

def plain_text(frag):
    frag = re.sub(r'(?i)<br\s*/?>', '\n', frag)
    frag = re.sub(r'<[^>]+>', '', frag)
    return html.unescape(frag).strip()

def parse_date(t):
    m = re.match(r'(\d{2})\.(\d{2})\.(\d{4}) (\d{2}):(\d{2}):(\d{2})\s*UTC([+-]\d{2}):?(\d{2})?', t or "")
    if not m:
        return 0
    dd, mm, yy, H, M, S, oh, om = m.groups()
    try:
        sign = 1 if int(oh) >= 0 else -1
        tz = datetime.timezone(datetime.timedelta(hours=int(oh), minutes=sign * int(om or 0)))
        return int(datetime.datetime(int(yy), int(mm), int(dd), int(H), int(M), int(S), tzinfo=tz).timestamp())
    except Exception:
        return 0

def synth(kind, mid, mime=""):
    if kind == "photo":
        return {"Photo": {"ID": mid}}
    if kind == "voice":
        doc = {"Attributes": [{"Voice": True}]}
    elif kind == "video_message":
        doc = {"Attributes": [{"RoundMessage": True}]}
    elif kind == "video":
        doc = {"Attributes": [{"RoundMessage": False}], "MimeType": "video/mp4"}
    elif kind == "sticker":
        doc = {"Attributes": [{"Stickerset": {}}]}
    else:
        doc = {"Attributes": [], "MimeType": mime}
    return {"Document": doc}

def media_of(body):
    for m in MEDIA.finditer(body):
        rel = m.group(1)
        if rel.endswith("_thumb.jpg"):
            continue
        folder = rel.split("/", 1)[0]
        kind = KIND.get(folder, "file")
        if folder == "files":
            ext = rel.rsplit(".", 1)[-1].lower() if "." in rel else ""
            kind = "photo" if ext in IMG else "video" if ext in VID else "file"
        return rel, kind
    return None, None

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--export-dir", required=True)
    ap.add_argument("--work", required=True)
    ap.add_argument("--friend-id", required=True)
    ap.add_argument("--self-id", type=int, default=int(_SELF_ID) if _SELF_ID else None, required=not _SELF_ID)
    ap.add_argument("--self-name", default="Deleted Account")
    a = ap.parse_args()

    os.makedirs(os.path.join(a.work, "messages"), exist_ok=True)
    mediadir = os.path.join(a.work, "media"); os.makedirs(mediadir, exist_ok=True)

    out, last_sender, seen = [], "", set()
    copied = missing = n_self = n_friend = 0
    for f in htmlfiles(a.export_dir):
        H = open(f, encoding="utf-8", errors="replace").read()
        for m in MSG.finditer(H):
            cls, mid_s, body = m.group(1), m.group(2), m.group(3)
            if "service" in cls:
                continue
            mid = int(mid_s)
            if mid in seen:
                continue
            seen.add(mid)
            fn = FROM.search(body)
            sender = (fn.group(1).strip() if fn else "") or last_sender
            last_sender = sender
            is_self = sender.startswith(a.self_name)
            n_self += is_self; n_friend += (not is_self)
            dm = DATE.search(body); date = parse_date(dm.group(1) if dm else "")
            tm = TEXT.search(body); text = plain_text(tm.group(1)) if tm else ""
            rel, kind = media_of(body)
            out.append({"id": mid, "date": date, "text": text,
                        "raw": {"Out": (not is_self),
                                "FromID": {"UserID": (a.self_id if is_self else int(a.friend_id))},
                                "Media": (synth(kind, mid) if kind else {})}})
            if rel:
                src = os.path.join(a.export_dir, rel)
                if os.path.isfile(src):
                    dst = os.path.join(mediadir, f"{a.self_id}_{mid}_{os.path.basename(rel)}")
                    if not os.path.exists(dst):
                        shutil.copy2(src, dst)
                    copied += 1
                else:
                    missing += 1
    json.dump({"id": a.self_id, "messages": out},
              open(os.path.join(a.work, "messages", "export.json"), "w"))
    sys.stderr.write(f"parsed {len(out)} messages (self={n_self}, friend={n_friend}); "
                     f"media copied={copied}, missing={missing}\n")

if __name__ == "__main__":
    main()
