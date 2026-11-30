#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Render a Telegram chat backup (--raw JSON + media) into the Obsidian vault.

  <vault>/Telegram/<slug>/<slug>.md            (single file; small chats)
  <vault>/Telegram/<slug>/<slug> (YYYY).md     (per-year; chats over --split-threshold)
  <media-stage>/<slug>/<type>/<file>           (media sorted by type, ALWAYS staged
                                                OUTSIDE the vault -> uploaded to S3/Dropbox)

Notes are newest-first. Media are plain links (no embed). Re-running regenerates
notes from JSON, so the year-split adapts automatically as a chat grows.

--account <label> (default: TB_ACCOUNT, set by _common.sh) renders for one of the owner's extra accounts:
its media keys and links are Telegram/media/_<label>/<slug>/..., as daily.sh uploads them, and its notes
say `telegram_account: <label>`. daily.sh publishes those notes under Telegram/_<label>/. Without it
(the default account) the output is what it always was.
"""
import sys, os, re, json, glob, shutil, argparse, fnmatch, hashlib, hmac, base64, unicodedata
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or str(Path(__file__).resolve().parents[2] / "config"))
import instance_settings as settings  # noqa: E402

TYPE_DIR={"voice":"voice","video_message":"video_messages","video":"videos","audio":"audio",
          "photo":"photos","sticker":"stickers","gif":"gifs","file":"documents","other":"other"}
TYPE_LABEL={"voice":"🎤 Voice message","video_message":"⭕ Video message","video":"🎬 Video",
            "audio":"🎵 Audio","photo":"🖼 Photo","sticker":"🩷 Sticker","gif":"🎞 GIF","other":"📎 Media"}

# Extensions the publish pipeline (and Obsidian) render inline via ![](url) embeds.
IMG_EXT={"jpg","jpeg","png","gif","webp","svg","avif"}
VID_EXT={"mp4","webm","mov","m4v","ogv"}
AUD_EXT={"mp3","wav","ogg","m4a","opus","aac","flac"}
INLINE_EXT=IMG_EXT|VID_EXT|AUD_EXT
# Browsers play these, but the pipeline doesn't auto-detect them -> raw <audio>.
RAW_AUDIO_EXT={"oga"}

# Your own identity: outgoing messages (raw.Out) and this user id both render as your name.
# TELEGRAM_EXPORT_SELF_ID / OWNER_NAME in config/instance.env.
SELF_NAME=settings.get("OWNER_NAME")
_SELF_ID=settings.get("TELEGRAM_EXPORT_SELF_ID")
if not SELF_NAME or not _SELF_ID.isdigit():
    sys.exit("build-vault: OWNER_NAME and TELEGRAM_EXPORT_SELF_ID (numeric) must be set in config/instance.env")
SELF_ID=int(_SELF_ID)

# Encrypted-media proxy mode (env-driven). When MEDIA_PROXY_BASE + an HMAC secret are set, media
# links point at the decrypting proxy with a per-object capability token instead of a public S3 URL.
# key = NFC("Telegram/media/<slug>/<type>/<file>"); must match the crypt remote path and the proxy's
# unquote+NFC canonicalization. See docs/MEDIA_ENCRYPTION_PROXY_SPEC.md.
MEDIA_PROXY_BASE=os.environ.get("MEDIA_PROXY_BASE","").rstrip("/")
_SECRET_FILE=os.environ.get("MEDIA_HMAC_SECRET_FILE","")
MEDIA_HMAC_SECRET=b""
if _SECRET_FILE and os.path.exists(_SECRET_FILE):
    MEDIA_HMAC_SECRET=open(_SECRET_FILE,"rb").read().strip()
PROXY_MODE=bool(MEDIA_PROXY_BASE and MEDIA_HMAC_SECRET)

def proxy_url(slug,rel,ns=()):
    parts=["Telegram","media",*ns,slug]+rel.split("/")
    key=unicodedata.normalize("NFC","/".join(parts))
    tok=base64.urlsafe_b64encode(hmac.new(MEDIA_HMAC_SECRET,key.encode(),hashlib.sha256).digest()).decode().rstrip("=")
    return MEDIA_PROXY_BASE+"/m/"+"/".join(quote(s,safe="") for s in parts)+"?t="+tok

def fmt_dur(d):
    if not d: return ""
    d=int(round(float(d))); m,s=divmod(d,60)
    return f"{m//60}:{m%60:02d}:{s:02d}" if m>=60 else f"{m}:{s:02d}"

def classify(msg):
    media=((msg.get("raw") or {}).get("Media")) or {}
    if not media: return None
    if media.get("Photo"): return ("photo",None,None)
    doc=media.get("Document")
    if doc:
        attrs=doc.get("Attributes") or []; mime=doc.get("MimeType") or ""
        dur=title=perf=None; v=r=vid=aud=st=False
        for at in attrs:
            if "Voice" in at:
                dur=at.get("Duration",dur); title=at.get("Title"); perf=at.get("Performer")
                v=v or bool(at.get("Voice")); aud=aud or (not at.get("Voice"))
            if "RoundMessage" in at:
                dur=at.get("Duration",dur); r=r or bool(at.get("RoundMessage")); vid=vid or (not at.get("RoundMessage"))
            if "Stickerset" in at: st=True
        if v: return ("voice",dur,None)
        if r: return ("video_message",dur,None)
        if st: return ("sticker",None,None)
        if aud: return ("audio",dur,(perf,title))
        if vid: return ("video",dur,None)
        if mime=="image/gif": return ("gif",None,None)
        return ("file",None,None)
    if media.get("Geo") or media.get("GeoPoint"): return ("other",None,"📍 Location")
    if media.get("Poll"): return ("other",None,"📊 Poll")
    if media.get("Contact"): return ("other",None,"👤 Contact")
    if media.get("Webpage"): return None
    return ("other",None,None)

def label(kind,dur,extra,fn):
    if kind=="file": return f"📎 {fn or 'File'}"
    if kind=="other" and extra: return extra
    base=TYPE_LABEL.get(kind,"📎 Media")
    if kind=="audio" and extra:
        parts=[p for p in extra if p]
        if parts: base+=" · "+" – ".join(parts)
    if dur: base+=f" · {fmt_dur(dur)}"
    return base

def main():
    ap=argparse.ArgumentParser()
    ap.add_argument("--msgdir",required=True)
    ap.add_argument("--mediadir",required=True)
    ap.add_argument("--vault",required=True)
    ap.add_argument("--slug",required=True)
    ap.add_argument("--name",required=True)
    ap.add_argument("--ctype",required=True)
    ap.add_argument("--users",default=None)
    ap.add_argument("--media-base-url",default=None,
                    help="If set, link media as <base>/Telegram/media/<slug>/<type>/<file> "
                         "(e.g. a public S3 URL) instead of a relative vault path.")
    ap.add_argument("--media-manifest",default=None,
                    help="Text file of 'slug/type/filename' lines (e.g. an S3 listing). Lets the "
                         "renderer resolve media links without the files being on local disk.")
    ap.add_argument("--split-threshold",type=int,default=10000)
    ap.add_argument("--move",action="store_true")
    ap.add_argument("--suffix",default="",
                    help='Append to note filenames/titles, e.g. "-Restored" -> <slug>-Restored.md, '
                         'so a restored chat can coexist with the normal <slug>.md in the same folder.')
    ap.add_argument("--peer-self",action="store_true",
                    help="Export taken from the chat PARTNER's account: render INCOMING messages "
                         "(from the peer = you) as SELF_NAME, and OUTGOING messages as the chat name "
                         "(the friend). Used by the restore flow.")
    ap.add_argument("--media-stage",default=None,
                    help="Organize/move media into <dir>/<slug>/... instead of <vault>/Telegram/media/<slug>. "
                         "Keeps the vault notes-only and lets concurrent runs use isolated media dirs.")
    ap.add_argument("--chat-id",default=None,
                    help="Override the chat_id frontmatter (else derived from the msgdir name).")
    ap.add_argument("--account",default=os.environ.get("TB_ACCOUNT",""),
                    help="Extra account label: media under Telegram/media/_<label>/, notes tagged with it.")
    ap.add_argument("--missing-suffix",default=" _(missing)_",
                    help="Text appended after a media label when the file is not on disk/manifest. "
                         "Empty string for text-only imports where media was never archived.")
    a=ap.parse_args()
    if a.account=="main": a.account=""
    if a.account and not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,31}",a.account):
        sys.exit(f"build-vault: account label {a.account!r} is not lowercase letters, digits and -, at most 32")
    # The media of an extra account lives one level down, under _<label>/ (docs/modules/telegram.md).
    ns=[f"_{a.account}"] if a.account else []

    users={}
    if a.users and os.path.exists(a.users):
        users={int(k):v for k,v in json.load(open(a.users)).items() if v}
    msgs={}
    for f in sorted(glob.glob(os.path.join(a.msgdir,"*.json"))):
        for m in json.load(open(f)).get("messages",[]): msgs[m["id"]]=m
    allm=sorted(msgs.values(),key=lambda m:m.get("date",0))   # oldest first (full-second ts)
    if not allm:
        sys.stderr.write(f"{a.slug}: 0 messages, skipped\n"); return
    chat_id=a.chat_id or os.path.basename(a.msgdir.rstrip("/")).split("__")[0]

    note_dir=os.path.join(a.vault,"Telegram",a.slug)
    # Media is NEVER written inside the vault (vault is notes-only). Callers pass
    # --media-stage; if omitted, default to a transient "media-stage" dir BESIDE the
    # vault rather than within it, so no code path can drop media into the vault.
    stage_root=a.media_stage or os.path.join(os.path.dirname(os.path.abspath(a.vault.rstrip("/"))),"media-stage")
    media_root=os.path.join(stage_root, a.slug)
    os.makedirs(note_dir,exist_ok=True)
    # (stale-note cleanup runs AFTER writing — see end of main — so unchanged notes keep their mtime
    # and a normal render never clobbers a "-Restored" note, and vice versa.)

    def sender_of(m):
        raw=m.get("raw") or {}
        uid=(raw.get("FromID") or {}).get("UserID")
        if a.peer_self:                          # export from the chat partner's account
            return SELF_NAME if not raw.get("Out") else a.name
        if raw.get("Out") or uid==SELF_ID: return SELF_NAME
        if uid and uid in users: return users[uid]
        if a.ctype=="private": return a.name
        if raw.get("Post"): return a.name
        return f"User {uid}" if uid else a.name

    # media manifest (e.g. an S3 listing) lets us emit links when the media files
    # are no longer on local disk. Load only THIS chat's entries.
    man_files=[]          # ["type/filename", ...]
    man_idx={}            # "msgid" -> "type/filename"
    if a.media_manifest and os.path.exists(a.media_manifest):
        pre=a.slug+"/"
        for line in open(a.media_manifest,encoding="utf-8"):
            line=line.strip()
            if not line.startswith(pre): continue
            rel=line[len(pre):]                       # "type/filename"
            man_files.append(rel)
            toks=rel.rsplit("/",1)[-1].split("_")     # tdl: <chatid>_<msgid>_<...>
            if len(toks)>=2 and toks[1].isdigit(): man_idx.setdefault(toks[1],rel)
            if toks and toks[0].isdigit(): man_idx.setdefault(toks[0],rel)

    def manifest_lookup(msgid):
        s=str(msgid)
        if s in man_idx: return man_idx[s]
        pats=(f"*_{s}_*",f"{s}_*",f"*_{s}.*")
        for rel in man_files:
            bn=rel.rsplit("/",1)[-1]
            if any(fnmatch.fnmatch(bn,p) for p in pats): return rel
        return None

    counts=defaultdict(int)
    def block(m):
        text=(m.get("text") or "").strip()
        cls=classify(m)
        if not text and not cls: return None
        # F-019: MTProto date is a UTC epoch — render in UTC (was naive LOCAL, which the feeder then
        # relabels as UTC -> ~offset error in valid_at). Matches whatsapp-render.py.
        ts=datetime.fromtimestamp(m.get("date",0), timezone.utc).strftime("%Y-%m-%d %H:%M")
        b=f"**{ts} · {sender_of(m)}**  \n"
        if cls:
            kind,dur,extra=cls; counts[kind]+=1
            tdir=TYPE_DIR.get(kind,"other"); dd=os.path.join(media_root,tdir)
            pats=(f"*_{m['id']}_*",f"{m['id']}_*",f"*_{m['id']}.*")
            src=next((h[0] for pat in pats for h in [glob.glob(os.path.join(a.mediadir,pat))] if h), None)
            existing=next((h[0] for pat in pats for h in [glob.glob(os.path.join(dd,pat))] if h), None)
            fn=existing or src
            rel=None                                   # path under media/<slug>/ : "type/filename"
            if fn:
                bn=os.path.basename(fn)
                if src and not existing:               # newly seen -> place into type folder
                    os.makedirs(dd,exist_ok=True)
                    dest=os.path.join(dd,bn)
                    if not os.path.exists(dest):
                        (shutil.move if a.move else shutil.copy2)(src,dest)
                rel=f"{tdir}/{bn}"
            else:                                       # not on disk -> resolve via manifest (S3)
                rel=manifest_lookup(m['id'])
            if rel:
                bn=rel.rsplit("/",1)[-1]
                lbl=label(kind,dur,extra,bn)
                if PROXY_MODE:                         # encrypted media via the decrypting proxy
                    url=proxy_url(a.slug,rel,ns)
                elif a.media_base_url:
                    url=a.media_base_url.rstrip("/")+"/Telegram/media/"+"/".join(
                        quote(s,safe="") for s in ns+[a.slug]+rel.split("/"))
                else:                                  # the note is one folder deeper in an extra account
                    url="../"*(1+len(ns))+"media/"+"/".join(quote(s,safe="") for s in ns+[a.slug]+rel.split("/"))
                ext=bn.rsplit(".",1)[-1].lower() if "." in bn else ""
                if ext in IMG_EXT and ext!="svg":      # raster image -> inline embed
                    b+=f"![{lbl}]({url})\n"
                elif ext in VID_EXT:                   # video -> inline player
                    b+=f"{lbl}  \n<video controls preload=\"none\" src=\"{url}\"></video>\n"
                elif ext in AUD_EXT or ext in RAW_AUDIO_EXT:   # audio / .oga voice -> inline player
                    b+=f"{lbl}  \n<audio controls preload=\"none\" src=\"{url}\"></audio>\n"
                else:                                  # svg / documents / unsupported -> text link
                    b+=f"[{lbl}]({url})\n"
            else:
                b+=f"{label(kind,dur,extra,None)}{a.missing_suffix}\n"
        if text: b+=("\n" if cls else "")+text+"\n"
        return b

    written=set()
    def write_note(path,title,messages):
        out=["---","tags: [telegram]",
             f'aliases: ["{a.name}"]',f"chat_id: {chat_id}",
             *([f"telegram_account: {a.account}"] if a.account else []),"---","",
             f"# {title}",f"\n> Telegram · {a.ctype} · {len(messages)} messages · oldest first\n"]
        for m in messages:
            bl=block(m)
            if bl: out.append(bl)
        content="\n".join(out)
        written.add(path)
        try:
            if open(path,encoding="utf-8").read()==content: return   # unchanged -> skip (LiveSync-friendly)
        except FileNotFoundError: pass
        # F-009: force UTF-8 (default encoding is ASCII under LANG=C in cron/systemd -> Cyrillic/emoji
        # crash) and write atomically (temp + os.replace) so a crash can't leave a truncated note.
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as _fh:
            _fh.write(content)
        os.replace(tmp, path)

    tsuffix=" (restored)" if a.suffix else ""
    if len(allm)>a.split_threshold:
        by_year=defaultdict(list)
        for m in allm: by_year[datetime.fromtimestamp(m.get("date",0), timezone.utc).year].append(m)  # F-019: UTC
        for y in sorted(by_year):
            write_note(os.path.join(note_dir,f"{a.slug}{a.suffix} ({y}).md"), f"{a.name}{tsuffix} ({y})", by_year[y])
        split=f"split by year ({min(by_year)}-{max(by_year)})"
    else:
        write_note(os.path.join(note_dir,f"{a.slug}{a.suffix}.md"), f"{a.name}{tsuffix}", allm)
        split="single file"
    # remove ONLY this render's own STALE notes (slug+suffix) not written this run (e.g. after a
    # year-split change), so unchanged notes keep their mtime and "-Restored" notes are untouched.
    _b=glob.escape(f"{a.slug}{a.suffix}")
    for old in glob.glob(os.path.join(note_dir,_b+".md"))+glob.glob(os.path.join(note_dir,_b+" (*).md")):
        if old not in written: os.remove(old)
    sys.stderr.write(f"{a.slug}: {len(allm)} msgs · {split} · media={json.dumps(dict(counts),ensure_ascii=False)}\n")

main()
