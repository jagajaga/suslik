#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Convert human-readable Telegram text-log export(s) into build-vault's intermediate
format. Handles the format:
  # Conversation with <Name> (@user <id>)
  [DD.MM.YYYY, HH:MM:SS] <Sender> (@user <id>): <text / <прикреплено:..> / <ссылка:..> / <событие:..>>
Multiple input files (same chat across a migration) are merged + de-duplicated.
Media are cloud-IDs only (no files) -> rendered as clean inline markers in the text.
Outputs <work>/messages/export.json and <work>/senders.json (id->name).
"""
import re, os, json, argparse, calendar, datetime
import sys
from pathlib import Path

sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or str(Path(__file__).resolve().parents[2] / "config"))
import instance_settings as settings  # noqa: E402

_SELF_ID = settings.get("TELEGRAM_EXPORT_SELF_ID")  # the owner's id inside the export

MSG = re.compile(r'^\[(\d{2})\.(\d{2})\.(\d{4}), (\d{2}):(\d{2}):(\d{2})\] (.+?) \((?:@(\S+) )?(\d+)\): (.*)$')

EXT_MARK = {
    "webp":"🔖 sticker","tgs":"🔖 sticker",
    "gif":"🎞 GIF",
    "mp4":"🎥","mov":"🎥","webm":"🎥","m4v":"🎥","avi":"🎥",
    "jpg":"🖼","jpeg":"🖼","png":"🖼","heic":"🖼",
    "mp3":"🎵","m4a":"🎵","wav":"🎵","ogg":"🎤 voice","oga":"🎤 voice","opus":"🎤 voice",
}

def doc_marker(m):
    rest = m.group(1).strip()
    # rest may be "<docid-ignored already> filename.ext" -> we capture filename group only
    fn = rest
    ext = fn.rsplit(".",1)[-1].lower() if "." in fn else ""
    mk = EXT_MARK.get(ext)
    if mk is None:
        return f"📎 {fn}" if fn else "📎 attachment"
    if mk in ("🔖 sticker","🎞 GIF","🎤 voice"):
        return mk
    return f"{mk} {fn}"

def convert_markers(text):
    text = re.sub(r'<прикреплено: telegram-cloud-photo[^>]*>', '🖼 photo', text)
    text = re.sub(r'<прикреплено: telegram-cloud-document-\d+-\d+ ([^>]+)>', doc_marker, text)
    text = re.sub(r'<прикреплено: telegram-cloud-document-\d+-\d+>', '📎 attachment', text)
    text = re.sub(r'<прикреплено:[^>]*>', '📎 attachment', text)
    text = re.sub(r'<ссылка: ([^>]+)>', r'\1', text)
    text = re.sub(r'<событие: Type\.phoneCall[^>]*>', '📞 Call', text)
    text = re.sub(r'<событие: Type\.joinedByLink[^>]*>', '👋 joined', text)
    text = re.sub(r'<событие: Type\.pinnedMessageUpdated[^>]*>', '📌 pinned a message', text)
    text = re.sub(r'<событие: Type\.(\w+)[^>]*>', r'• \1', text)
    text = re.sub(r'<событие:[^>]*>', '• event', text)
    return text

def parse_file(path, self_id, msgs, senders):
    cur = None
    def flush():
        if cur is not None:
            cur["text"] = convert_markers(cur["_raw_text"].rstrip("\n"))
            del cur["_raw_text"]
            msgs.append(cur)
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.rstrip("\n")
            if line.startswith("#"):
                continue
            m = MSG.match(line)
            if m:
                flush()
                dd,mm,yy,H,M,S,sname,suser,sid,content = m.groups()
                sid = int(sid)
                if sid != self_id:
                    senders[str(sid)] = sname
                dt = datetime.datetime(int(yy),int(mm),int(dd),int(H),int(M),int(S))
                cur_local = {
                    "date": calendar.timegm(dt.timetuple()),
                    "_raw_text": content,
                    "raw": {"Out": sid==self_id, "FromID": {"UserID": sid}, "Post": False, "Media": None},
                }
                cur = cur_local
            else:
                if cur is not None:
                    cur["_raw_text"] += "\n" + line
    flush()

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--inputs", nargs="+", required=True)
    ap.add_argument("--work", required=True)
    ap.add_argument("--self-id", type=int, default=int(_SELF_ID) if _SELF_ID else None, required=not _SELF_ID)
    a = ap.parse_args()
    os.makedirs(os.path.join(a.work,"messages"), exist_ok=True)
    msgs, senders = [], {}
    for p in a.inputs:
        parse_file(p, a.self_id, msgs, senders)
    # merge-dedup by (date, sender, text); assign sequential ids after sorting by date
    seen=set(); uniq=[]
    for m in sorted(msgs, key=lambda x: x["date"]):
        k=(m["date"], m["raw"]["FromID"]["UserID"], m["text"])
        if k in seen: continue
        seen.add(k); uniq.append(m)
    for i,m in enumerate(uniq, 1):
        m["id"]=i; m["file"]=""
    json.dump({"messages":uniq}, open(os.path.join(a.work,"messages","export.json"),"w"), ensure_ascii=False)
    json.dump(senders, open(os.path.join(a.work,"senders.json"),"w"), ensure_ascii=False)
    print(f"converted {len(uniq)} msgs ({len(msgs)-len(uniq)} dup dropped), {len(senders)} senders -> {a.work}")

main()
