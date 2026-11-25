#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Convert human-readable Telegram text-log export(s) into build-vault's intermediate
format. Handles the format:
  # Conversation with <Name> (@user <id>)
  [DD.MM.YYYY, HH:MM:SS] <Sender> (@user <id>): <text, with inline markers "<label: payload>">
The marker labels are words in the exporter's language; what a label means is learned from the
payloads it carries in the same input (telegram-cloud-* = an attachment, Type.* = an event, anything
an address = a link), so no label word is spelled out here. A label never seen with one of these
is left as it is.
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

# "<label: payload>": one word of the exporter's language, then what it refers to.
MARK = re.compile(r'<([^\W\d_]+): ?([^>]*)>')
ROLE_OF_PAYLOAD = (("attach", re.compile(r'telegram-cloud-')), ("event", re.compile(r'Type\.')),
                   ("link", re.compile(r'[a-z][\w+.-]*://|www\.|[\w-]+(?:\.[\w-]+)+(?:/|$)', re.I)))


def learn_roles(texts):
    """label word -> 'attach' | 'event' | 'link', from the payloads each label carries."""
    seen = {}
    for t in texts:
        for label, payload in MARK.findall(t):
            for role, rx in ROLE_OF_PAYLOAD:
                if rx.match(payload.strip()):
                    seen.setdefault(label, set()).add(role)
                    break
    return {label: next(iter(r)) for label, r in seen.items() if len(r) == 1}


def convert_markers(text, roles):
    def one(m):
        label, payload = m.group(1), m.group(2).strip()
        role = roles.get(label)
        if role is None:
            return m.group(0)
        if role == "attach":
            if payload.startswith("telegram-cloud-photo"):
                return "🖼 photo"
            d = re.match(r'telegram-cloud-document-\d+-\d+ (.+)$', payload)
            if d:
                return doc_marker(d)
            return "📎 attachment"
        if role == "event":
            e = re.match(r'Type\.(\w+)', payload)
            if not e:
                return "• event"
            return {"phoneCall": "📞 Call", "joinedByLink": "👋 joined",
                    "pinnedMessageUpdated": "📌 pinned a message"}.get(e.group(1), "• " + e.group(1))
        return payload
    return MARK.sub(one, text)


def parse_file(path, self_id, msgs, senders, roles):
    cur = None
    def flush():
        if cur is not None:
            cur["text"] = convert_markers(cur["_raw_text"].rstrip("\n"), roles)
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
    texts = []
    for p in a.inputs:
        with open(p, encoding="utf-8") as f:
            texts.append(f.read())
    roles = learn_roles(texts)
    for p in a.inputs:
        parse_file(p, a.self_id, msgs, senders, roles)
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

if __name__ == "__main__":
    main()
