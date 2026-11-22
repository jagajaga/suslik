#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Convert a Telegram Desktop chat export (result.json + media folders) into a tdl-style
export.json + media dir that build-vault.py can render — so a friend's manual Desktop
export of their dialog with the old SELF account becomes a -Restored note like the website
restores. Media is taken straight from the export (no Telegram session needed).

  tg-desktop-import.py --export-dir <ChatExport_dir> --work <workdir> --friend-id <id> [--self-id <id>]

Output: <work>/messages/export.json  and  <work>/media/<self_id>_<msgid>_<origname>
"""
import sys, os, json, shutil, argparse, datetime
from pathlib import Path

sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or str(Path(__file__).resolve().parents[2] / "config"))
import instance_settings as settings  # noqa: E402

_SELF_ID = settings.get("TELEGRAM_EXPORT_SELF_ID")  # the owner's id inside the export

def text_of(m):
    te = m.get("text_entities")
    if isinstance(te, list) and te:
        return "".join(e.get("text", "") for e in te if isinstance(e, dict))
    t = m.get("text")
    if isinstance(t, str):
        return t
    if isinstance(t, list):
        return "".join(x if isinstance(x, str) else (x.get("text", "") if isinstance(x, dict) else "") for x in t)
    return ""

def synth(m, mid):
    """Return (raw_media|None, rel_path|None) shaped so build-vault.classify() tags it right."""
    if m.get("photo"):
        return {"Photo": {"ID": mid}}, m.get("photo")          # non-empty dict -> truthy
    f = m.get("file")
    mt = m.get("media_type")
    placeholder = isinstance(f, str) and f.startswith("(File")  # export size cap -> no bytes
    rel = None if (not f or placeholder) else f
    dur = m.get("duration_seconds")
    if mt == "voice_message":
        doc = {"Attributes": [{"Voice": True, "Duration": dur}]}
    elif mt == "video_message":
        doc = {"Attributes": [{"RoundMessage": True, "Duration": dur}]}
    elif mt in ("video_file", "animation"):
        doc = {"Attributes": [{"RoundMessage": False, "Duration": dur}], "MimeType": m.get("mime_type", "video/mp4")}
    elif mt == "audio_file":
        doc = {"Attributes": [{"Voice": False, "Duration": dur, "Title": m.get("title"), "Performer": m.get("performer")}]}
    elif mt == "sticker":
        doc = {"Attributes": [{"Stickerset": {}}], "MimeType": m.get("mime_type", "")}
    elif f:  # generic document (pdf, vcard, …) — may be a placeholder (rel=None)
        doc = {"Attributes": [], "MimeType": m.get("mime_type", "")}
    else:
        return None, None
    return {"Document": doc}, rel

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--export-dir", required=True)
    ap.add_argument("--work", required=True)
    ap.add_argument("--friend-id", required=True)
    ap.add_argument("--self-id", type=int, default=int(_SELF_ID) if _SELF_ID else None, required=not _SELF_ID)
    a = ap.parse_args()

    rj = json.load(open(os.path.join(a.export_dir, "result.json")))
    msgs = rj.get("messages", [])
    os.makedirs(os.path.join(a.work, "messages"), exist_ok=True)
    mediadir = os.path.join(a.work, "media"); os.makedirs(mediadir, exist_ok=True)

    out, copied, missing, n_self, n_friend = [], 0, 0, 0, 0
    for m in msgs:
        if m.get("type") != "message":
            continue
        mid = m.get("id")
        fid = m.get("from_id", "")
        uid = None
        if isinstance(fid, str) and fid.startswith("user"):
            try: uid = int(fid[4:])
            except Exception: uid = None
        is_self = (uid == a.self_id)
        n_self += is_self; n_friend += (not is_self)
        media, rel = synth(m, mid)
        du = m.get("date_unixtime")
        try:
            date = int(du)
        except Exception:
            try: date = int(datetime.datetime.fromisoformat(m.get("date", "")).timestamp())
            except Exception: date = 0
        out.append({"id": mid, "date": date, "text": text_of(m),
                    "raw": {"Out": (not is_self), "FromID": {"UserID": uid}, "Media": media or {}}})
        if media is not None and rel:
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
    sys.stderr.write(f"converted {len(out)} messages (self={n_self}, friend={n_friend}); "
                     f"media copied={copied}, missing/oversized={missing}\n")

if __name__ == "__main__":
    main()
