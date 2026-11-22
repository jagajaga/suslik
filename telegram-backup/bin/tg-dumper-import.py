#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Convert a tg_history_dumper per-chat JSONL dump (one TL_message per line, from the
xelaj-style MTProto lib) into the intermediate format build-vault.py consumes:
  <work>/messages/export.json  ->  {"messages":[{id,date,text,file,raw}, ...]}

The dump's raw struct is *close* to tdl/gotd --raw but uses a few different field
names (MIMEType vs MimeType, etc.). We pass the original object through as `raw` and
normalise the handful of names build-vault reads so its classifier works unchanged.
Media files are NOT in this dump (metadata only) — they are re-fetched live by msgid.
"""
import json, os, argparse

def norm_doc(doc):
    if not isinstance(doc, dict):
        return
    if "MimeType" not in doc and "MIMEType" in doc:
        doc["MimeType"] = doc["MIMEType"]

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dump", required=True, help="the per-chat JSONL file")
    ap.add_argument("--work", required=True)
    args = ap.parse_args()
    os.makedirs(os.path.join(args.work, "messages"), exist_ok=True)

    out = []
    for line in open(args.dump, encoding="utf-8"):
        line = line.strip()
        if not line:
            continue
        r = json.loads(line)
        if r.get("_") != "TL_message":
            continue
        text = r.get("Message") or ""
        media = r.get("Media")
        if isinstance(media, dict):
            kind = media.get("_")
            if kind == "TL_messageMediaDocument":
                norm_doc(media.get("Document"))
            elif kind == "TL_messageMediaContact":
                # build-vault looks for media.get("Contact"); synthesize it + readable text
                fn = " ".join(x for x in [media.get("FirstName"), media.get("LastName")] if x).strip()
                ph = media.get("PhoneNumber") or ""
                media["Contact"] = {"FirstName": media.get("FirstName"), "LastName": media.get("LastName"),
                                    "PhoneNumber": ph}
                c = "👤 Contact: " + (fn or "?") + (f" ({ph})" if ph else "")
                text = (text + "\n" + c).strip() if text else c
        out.append({
            "id": int(r["ID"]),
            "date": int(r["Date"]) if r.get("Date") else 0,
            "text": text,
            "file": "",
            "raw": r,
        })
    json.dump({"messages": out}, open(os.path.join(args.work, "messages", "export.json"), "w"),
              ensure_ascii=False)
    print(f"converted {len(out)} messages -> {args.work}/messages/export.json")

main()
