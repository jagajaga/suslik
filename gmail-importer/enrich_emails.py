#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Backfill the counterparty email address into already-journaled Gmail sections.

The original run did not store sender/participant addresses, so the notes have no
`email:` property. This re-fetches ONLY the From/To/Cc headers (format=metadata —
tiny, no bodies, no attachments) for records that lack email, derives the address
exactly as thread_target would, and rewrites the journal in place. Idempotent:
records that already carry email are left untouched.

    python3 enrich_emails.py [label ...]
"""
import sys, os, json, tempfile
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gmail_backup as gb

META = "?format=metadata&metadataHeaders=From&metadataHeaders=To&metadataHeaders=Cc"


def enrich(label):
    sec = os.path.join(gb.CKPT_DIR, f"sections.{label}.jsonl")
    if not os.path.exists(sec):
        print(f"{label}: no journal", flush=True)
        return
    acct = gb.ACCOUNTS[label][1]
    recs, have, fetched, failed = [], 0, 0, 0
    for line in open(sec, encoding="utf-8"):
        line = line.strip()
        if not line:
            continue
        try:
            r = json.loads(line)
        except json.JSONDecodeError:
            continue
        if r.get("email") or r.get("emails"):        # already enriched -> keep as-is
            have += 1
            recs.append(r)
            continue
        try:
            th = gb.api(label, f"/threads/{r['tid']}{META}")
            email, emails = gb.thread_emails(th.get("messages", []), acct, r.get("kind", "person"))
            r["email"], r["emails"] = email, emails
            fetched += 1
        except Exception as e:
            r.setdefault("email", ""); r.setdefault("emails", [])
            failed += 1
            print(f"  {label} {r.get('tid')}: enrich fail: {e}", file=sys.stderr, flush=True)
        recs.append(r)
        if fetched and fetched % 200 == 0:
            print(f"  {label}: enriched {fetched} (of {len(recs)} seen)...", flush=True)
    fd, tmp = tempfile.mkstemp(dir=gb.CKPT_DIR, prefix=f".{label}-enrich.", suffix=".jsonl")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        for r in recs:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    os.replace(tmp, sec)
    print(f"{label}: {len(recs)} records — {have} already had email, {fetched} fetched, {failed} failed",
          flush=True)


if __name__ == "__main__":
    for lbl in sys.argv[1:] or list(gb.ACCOUNTS):
        enrich(lbl)
