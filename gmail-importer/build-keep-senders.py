#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Auto-build the Gmail keep-senders allowlist from who you ACTUALLY correspond with.

Signals (the strongest Gmail has for "this is a real person I deal with"):
  1. SENT recipients — every address you put in To/Cc of a message you sent, across all accounts.
     If you chose to email someone, their mail must never be dropped.
  2. Saved Google contacts (whatsapp-importer/data/google-contacts.json `by_email`).

Excludes your own addresses, opaque machine ids, and addresses the sender-kind verdict (one batched,
cached LLM judgement per address, shared with gmail_backup.py) calls automated — so the allowlist
stays a list of PEOPLE. The backup's classify_thread treats every listed address as
ALWAYS-KEEP (bypasses heuristics), so any thread from a real correspondent is kept even if that single
thread looks transactional or one-sided. Idempotent / re-runnable — run before each backfill to refresh.

  python3 gmail-importer/build-keep-senders.py [--dry] [--max-per-account N]
"""
import argparse
import os
import re
import sys
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from email.utils import getaddresses

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gmail_backup as gb   # reuse: ACCOUNTS, api(), load_contacts(), CKPT_DIR, _KEEP_FILE, sender kinds

OWN = {addr.lower() for _suf, addr in gb.ACCOUNTS.values()}
ADDR_RE = re.compile(r"[\w.+%-]+@[\w.-]+\.\w+")
is_opaque_id = gb.is_opaque_id


def is_role(addr: str) -> bool:
    """An address that is not a person: an opaque machine id, or one the sender-kind verdict (the
    importer's batched, cached LLM judgement) calls automated. No role-word or domain lists."""
    lp, _, _dom = addr.partition("@")
    return is_opaque_id(lp) or gb._kinds.get(addr.lower()) == "automated"


def _fetch_recipients(label: str, mid: str) -> list:
    """(address, display name, subject) for each To/Cc of one sent message (metadata-only).
    [] on error — one bad message can't kill it."""
    try:
        md = gb.api(label, f"/messages/{mid}?format=metadata&metadataHeaders=To&metadataHeaders=Cc"
                           "&metadataHeaders=Subject")
    except Exception:  # noqa: BLE001
        return []
    hs = md.get("payload", {}).get("headers", [])
    subj = next((h.get("value", "") for h in hs if h.get("name", "").lower() == "subject"), "")
    out = []
    for nm, addr in getaddresses([h.get("value", "") for h in hs if h.get("name", "").lower() in ("to", "cc")]):
        if ADDR_RE.fullmatch(addr or ""):
            out.append((addr, nm, subj))
    return out


def sent_recipients(label: str, cap=None, workers: int = 12, profiles: dict | None = None) -> dict:
    """addr -> count over this account's Sent. Metadata To/Cc headers fetched CONCURRENTLY (per page).
    `profiles` (optional) collects addr -> {name, subjects} for the sender-kind judgement."""
    seen: dict[str, int] = {}
    page, n = None, 0
    with ThreadPoolExecutor(max_workers=workers) as ex:
        while True:
            q = "/messages?maxResults=500&q=" + urllib.parse.quote("in:sent")
            if page:
                q += "&pageToken=" + page
            d = gb.api(label, q)
            ids = [m["id"] for m in d.get("messages", [])]
            for addrs in ex.map(lambda mid: _fetch_recipients(label, mid), ids):
                for a, nm, subj in addrs:
                    a = a.lower()
                    seen[a] = seen.get(a, 0) + 1
                    if profiles is not None:
                        p = profiles.setdefault(a, {"name": "", "subjects": []})
                        if nm and not p["name"]:
                            p["name"] = nm
                        if subj and subj not in p["subjects"] and len(p["subjects"]) < 4:
                            p["subjects"].append(subj[:120])
                n += 1
                if n % 500 == 0:
                    print(f"  [{label}] scanned {n} sent · {len(seen)} distinct addrs", flush=True)
                if cap and n >= cap:
                    return seen
            page = d.get("nextPageToken")
            if not page:
                break
    print(f"  [{label}] done: {n} sent messages · {len(seen)} distinct addrs", flush=True)
    return seen


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="build-keep-senders")
    ap.add_argument("--dry", action="store_true", help="report only; don't write the file")
    ap.add_argument("--max-per-account", type=int, default=None, help="cap sent messages scanned per account")
    args = ap.parse_args(argv)

    counts: dict[str, int] = {}
    profiles: dict[str, dict] = {}
    for label in gb.ACCOUNTS:
        print(f"=== {label}: crawling Sent ===", flush=True)
        for addr, c in sent_recipients(label, args.max_per_account, profiles=profiles).items():
            counts[addr] = counts.get(addr, 0) + c

    contacts = (gb.load_contacts() or {}).get("by_email", {})
    contact_addrs = {k.lower() for k in contacts if "@" in k}

    # Hand-curated seeds (inbound-only correspondents the sent-crawl can't see) — ALWAYS kept, never
    # clobbered. They live in their own file so re-running the auto-build can't lose them.
    manual_file = os.path.join(os.path.dirname(gb._KEEP_FILE), "keep-senders.manual.txt")
    manual = set()
    if os.path.exists(manual_file):
        for ln in open(manual_file, encoding="utf-8"):
            ln = ln.split("#", 1)[0].strip().lower()
            if ln and "@" in ln:
                manual.add(ln)

    # Every recipient that is not a saved contact gets a sender-kind verdict (batched LLM, cached in
    # sender-kinds.json — the same verdicts the backup uses). Saved contacts are the owner's own choice.
    judge = {a: {**profiles.get(a, {}), "sent": counts[a], "owner_wrote_to": True} for a in counts
             if a not in OWN and a not in contact_addrs and "@" in a
             and not is_opaque_id(a.split("@", 1)[0]) and a.lower() not in gb._kinds}
    if judge:
        print(f"judging {len(judge)} new recipient address(es)…", flush=True)
        gb.judge_addresses(judge)
    previous = gb._load_keep()
    unjudged = {a for a in judge if a.lower() not in gb._kinds}
    # An address the LLM could not judge (provider down) keeps the place it had in the previous list
    # and is not newly added: a failed call must not change who is protected.
    # An "automated" verdict only removes an address the owner wrote to once (an unsubscribe request,
    # a reply to a no-reply): someone the owner keeps writing to stays protected whatever the verdict.
    cand = {a for a in (set(counts) | contact_addrs) if "@" in a and a not in OWN
            and not is_opaque_id(a.split("@", 1)[0]) and not (is_role(a) and counts.get(a, 0) <= 1)}
    auto = (cand - unjudged) | (cand & unjudged & previous)
    keep = sorted(auto | manual)            # manual seeds bypass the role filter (intentional)
    if unjudged:
        print(f"{len(unjudged)} address(es) not judged (LLM unavailable): kept as before, retried next run")

    print(f"\nsent recipients: {len(counts)} | saved contacts: {len(contact_addrs)} | manual seeds: "
          f"{len(manual)} | role/own filtered out: {len(set(counts)|contact_addrs) - len(auto)} | "
          f"KEEP: {len(keep)}", flush=True)
    if args.dry:
        for a in sorted(keep, key=lambda x: -counts.get(x, 0))[:25]:
            tag = f"sent {counts[a]}" if a in counts else ("manual" if a in manual else "contact")
            print(f"  {a}  ({tag})")
        print(f"DRY — would write {len(keep)} addresses to {gb._KEEP_FILE}")
        return 0

    header = ("# AUTO-GENERATED by build-keep-senders.py — do not hand-edit (re-run to refresh).\n"
              "# Sources: Gmail sent-recipients + saved contacts + keep-senders.manual.txt seeds.\n"
              f"# {len(auto)} auto + {len(manual)} manual = {len(keep)} always-keep addresses.\n")
    os.makedirs(os.path.dirname(gb._KEEP_FILE), exist_ok=True)
    with open(gb._KEEP_FILE, "w", encoding="utf-8") as f:
        f.write(header + "\n".join(keep) + "\n")
    print(f"wrote {len(keep)} always-keep addresses -> {gb._KEEP_FILE}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
