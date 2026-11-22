#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Telegram control bot for the backup system. Long-polling, stdlib only,
locked to a single owner. Lets you pick groups/channels (DMs always on),
trigger a run, and see status."""
import os, sys, json, time, subprocess, urllib.request, urllib.parse, urllib.error, traceback, datetime
from pathlib import Path

sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or str(Path(__file__).resolve().parents[2] / "config"))
import instance_settings as settings  # noqa: E402

TOKEN = os.environ["TG_BOT_TOKEN"]
# Owner and data home: the unit's env (TG_BOT_OWNER / TG_BACKUP_ROOT) wins, else config/instance.env.
_OWNER = os.environ.get("TG_BOT_OWNER") or settings.get("TELEGRAM_OWNER_ID")
ROOT  = os.environ.get("TG_BACKUP_ROOT") or settings.get("TELEGRAM_BACKUP_DIR")
if not _OWNER or not ROOT:
    sys.exit("telegram-bot: TELEGRAM_OWNER_ID and TELEGRAM_BACKUP_DIR must be set in config/instance.env")
OWNER = int(_OWNER)
BIN   = os.path.dirname(os.path.abspath(__file__))   # code (this dir); ROOT is the data home
API   = f"https://api.telegram.org/bot{TOKEN}"
META, CHATS, STATE = f"{ROOT}/config/chats-meta.json", f"{ROOT}/config/chats.json", f"{ROOT}/config/state.json"
MEDIA = f"{ROOT}/vault/Telegram/media"
LOCK  = f"{ROOT}/config/.daily.lock"
STATS = f"{ROOT}/config/media-stats.json"  # cached {size,files,ts}
CONTACTS_STATS = f"{ROOT}/config/contacts-stats.json"  # {created,appended,skipped,ts} from the contacts sync
S3_ENV = f"{ROOT}/config/s3.env"           # present => media lives in S3, not on disk
STATS_TTL = 600  # recompute disk size at most this often (s)
RUN_HOUR = 12  # daily cron hour (server-local)
PAGE = 8

def call(method, **params):
    body = urllib.parse.urlencode({k:(json.dumps(v) if isinstance(v,(dict,list)) else v) for k,v in params.items()}).encode()
    try:
        with urllib.request.urlopen(f"{API}/{method}", data=body, timeout=80) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        try: return json.load(e)            # Telegram returns a JSON error body even on 4xx
        except Exception: return {"ok": False, "description": f"HTTP {e.code}"}
    except Exception as e:
        return {"ok": False, "error": str(e)}

def load(path, default):
    try: return json.load(open(path))
    except Exception: return default

def groups_channels():
    return [c for c in load(META, []) if c.get("type") in ("group","channel")]

def picked_ids():
    return set(c["id"] for c in load(CHATS, {}).get("picked", []))

def save_picks(ids):
    meta = {c["id"]: c for c in load(META, [])}
    picked = [{"id":i, "type":meta.get(i,{}).get("type","group"),
               "name":meta.get(i,{}).get("visible_name",""),
               "username":meta.get(i,{}).get("username","")} for i in sorted(ids)]
    cfg = load(CHATS, {}); cfg["private_dms_auto"]=True; cfg["picked"]=picked
    # F-010: atomic write (temp + os.replace) so a crash / concurrent /pick callback can't corrupt chats.json
    tmp = CHATS + ".tmp"
    with open(tmp, "w", encoding="utf-8") as _fh:
        json.dump(cfg, _fh, ensure_ascii=False, indent=2)
    os.replace(tmp, CHATS)

def kb(page):
    gc = sorted(groups_channels(), key=lambda c:(c["type"], (c.get("visible_name") or "").lower()))
    pk = picked_ids(); pages = max(1,(len(gc)+PAGE-1)//PAGE); page=max(0,min(page,pages-1))
    rows=[]
    for c in gc[page*PAGE:page*PAGE+PAGE]:
        mark = "✅" if c["id"] in pk else "⬜"; icon = "📢" if c["type"]=="channel" else "👥"
        rows.append([{"text":f"{mark} {icon} {(c.get('visible_name') or str(c['id']))[:32]}","callback_data":f"t:{c['id']}:{page}"}])
    nav=[]
    if page>0: nav.append({"text":"◀","callback_data":f"p:{page-1}"})
    nav.append({"text":f"{page+1}/{pages}","callback_data":"noop"})
    if page<pages-1: nav.append({"text":"▶","callback_data":f"p:{page+1}"})
    rows.append(nav); rows.append([{"text":"✔ Done","callback_data":"done"}])
    return {"inline_keyboard": rows}

def human(n):
    n = float(n)
    for u in ("B","KB","MB","GB","TB"):
        if n < 1024 or u == "TB":
            return f"{n:.0f} {u}" if u == "B" else f"{n:.1f} {u}"
        n /= 1024

def media_stats():
    """Return (size_bytes, file_count, asof_ts). Cached to avoid walking the
    whole media tree on every /status — and never walk while a sync holds the
    lock (the disk is busy and the bot would block)."""
    cache = load(STATS, {})
    if os.path.exists(S3_ENV):
        # S3 mode: media isn't on local disk; trust the cache daily.sh writes from S3.
        return cache.get("size", 0), cache.get("files", 0), cache.get("ts", 0)
    fresh = cache and (time.time() - cache.get("ts", 0) < STATS_TTL)
    if fresh or (cache and os.path.isdir(LOCK)):
        return cache.get("size", 0), cache.get("files", 0), cache.get("ts", 0)
    try:
        out = subprocess.run(["find", MEDIA, "-type", "f", "-printf", "%s\n"],
                             capture_output=True, text=True, timeout=25).stdout
        sizes = [int(x) for x in out.split() if x]
        size, n, ts = sum(sizes), len(sizes), time.time()
        try: json.dump({"size": size, "files": n, "ts": ts}, open(STATS, "w"))
        except Exception: pass
        return size, n, ts
    except Exception:
        return cache.get("size", 0), cache.get("files", 0), cache.get("ts", 0)

def next_run_str():
    now = datetime.datetime.now()
    nxt = now.replace(hour=RUN_HOUR, minute=0, second=0, microsecond=0)
    if now >= nxt: nxt += datetime.timedelta(days=1)
    d = nxt - now; h = d.seconds // 3600; m = (d.seconds % 3600) // 60
    when = "today" if nxt.date() == now.date() else "tomorrow"
    return f"{when} {RUN_HOUR:02d}:00 {time.strftime('%Z')} (in {h}h {m}m)"

def fmt_iso(iso):
    try:
        return datetime.datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").strftime("%Y-%m-%d %H:%M UTC")
    except Exception:
        return iso or "never"

def status_text():
    st = load(STATE, {})
    last = max((v.get("last_run","") for v in st.values()), default="")
    size, nfiles, asof = media_stats()
    running = os.path.isdir(LOCK)
    age = ""
    if asof and time.time() - asof > 90:
        mins = int((time.time() - asof) // 60)
        age = f" _(as of {mins} min ago)_" if mins < 120 else f" _(as of {mins//60}h ago)_"
    # Google Contacts sync line (only if the contacts sync has ever run)
    cs = load(CONTACTS_STATS, {})
    contacts_line = ""
    if cs:
        cage = ""
        if cs.get("ts") and time.time() - cs["ts"] > 90:
            m = int((time.time() - cs["ts"]) // 60)
            cage = f" _(as of {m} min ago)_" if m < 120 else f" _(as of {m//60}h ago)_"
        contacts_line = (f"• Google Contacts: +{cs.get('created',0)} new"
                         f", {cs.get('appended',0)} numbers updated{cage}\n")
    return ("📊 *Backup status*\n"
            f"• State: {'⏳ running now' if running else '✅ idle'}\n"
            f"• Chats tracked: {len(st)}\n"
            f"• Groups/channels selected: {len(picked_ids())} (DMs always on)\n"
            f"• {'Media in S3+Dropbox' if os.path.exists(S3_ENV) else 'Media on disk'}: {human(size)} ({nfiles:,} files){age}\n"
            f"{contacts_line}"
            f"• Last run: {fmt_iso(last)}\n"
            f"• Next run: {next_run_str()}")

def log(*a): print(*a, flush=True)
def send(text, **kw): call("sendMessage", chat_id=OWNER, text=text, parse_mode="Markdown", **kw)

def on_message(m):
    frm = m.get("from",{}).get("id")
    if frm != OWNER: log("ignored msg from", frm); return
    t = (m.get("text") or "").strip()
    if t in ("/start","/help"):
        send("🤖 *Telegram Backup control*\n\n/chats – pick groups/channels (DMs always on)\n/status – last run + config\n/run – run a backup now")
    elif t == "/chats":
        send("Toggle groups/channels to back up:", reply_markup=kb(0))
    elif t == "/status":
        send(status_text())
    elif t == "/run":
        send("▶️ Starting full backup run (export → media → Obsidian → Dropbox)… check /status after.")
        subprocess.Popen(["bash", f"{BIN}/daily.sh"], stdout=open(f"{ROOT}/logs/bot-run.log","a"), stderr=subprocess.STDOUT)
    else:
        send("Unknown command. /help")

def edit_ok(r):
    # "message is not modified" just means the view is already what we wanted.
    return bool(r.get("ok")) or "not modified" in (r.get("description") or "")

def show_kb(chat_id, mid, page):
    r = call("editMessageReplyMarkup", chat_id=chat_id, message_id=mid, reply_markup=kb(page))
    if not edit_ok(r):
        log(f"edit kb(p{page}) FAIL:", r.get("description") or r.get("error") or "?")

def on_callback(cq):
    frm = cq.get("from",{}).get("id")
    data = cq.get("data","")
    call("answerCallbackQuery", callback_query_id=cq["id"])  # clear the spinner immediately
    if frm != OWNER:
        return
    msg = cq.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id", OWNER); mid = msg.get("message_id")
    if mid is None:
        log("  no message on callback; ignoring"); return
    if data.startswith("t:"):
        _, cid, page = data.split(":"); cid=int(cid)
        pk = picked_ids(); pk.discard(cid) if cid in pk else pk.add(cid); save_picks(pk)
        show_kb(chat_id, mid, int(page))
    elif data.startswith("p:"):
        show_kb(chat_id, mid, int(data.split(":")[1]))
    elif data == "done":
        r = call("editMessageText", chat_id=chat_id, message_id=mid,
                 text=f"✅ Saved — {len(picked_ids())} groups/channels selected (DMs always on).")
        if not edit_ok(r):
            log("edit done FAIL:", r.get("description") or r.get("error") or "?")

def main():
    # no startup message (systemd may restart us; avoid spam). Use /help to check.
    offset=None
    while True:
        r = call("getUpdates", offset=offset, timeout=60)
        if not r.get("ok"): time.sleep(5); continue
        for u in r.get("result", []):
            offset = u["update_id"]+1
            try:
                if "message" in u: on_message(u["message"])
                elif "callback_query" in u: on_callback(u["callback_query"])
            except Exception as e:
                log("handler error:", repr(e), "\n", traceback.format_exc())

if __name__ == "__main__":
    main()
