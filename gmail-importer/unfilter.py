#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Re-open threads the classifier wrongly filtered, so a classifier fix can reach the PAST.

Why this is needed: gmail_backup.py checkpoints EVERY processed thread — `done.add(tid)` runs for
kept AND skipped threads alike. So improving the classifier only ever affects future mail: the
messages already dropped stay dropped forever, because the next run skips them as done. That is
pre-retrieval data loss, and no retrieval or data-model fix can reach a message that was never stored.

The drop is not silent, though: every skipped thread is logged to `dropped.<account>.jsonl` with its
`tid` and the `reason` it was dropped. So a misclassification is fully recoverable — remove exactly
those tids from the checkpoint's `done` list and the next sync re-fetches and re-classifies them
under the current rules.

Verified motivating losses (personal account): a doctor's appointment confirmation from a booking
service's no-reply address dropped as `app/service notification`, and a calendar notification of a
train dropped as `calendar` — the return leg of that day's trip. Neither ever
reached the vault or the graph.

Dry-run by default; `--apply` writes. The checkpoint is written atomically and backed up first.
Stdlib only.

    python3 unfilter.py --account <label>                      # report what would re-open
    python3 unfilter.py --account <label> --apply              # re-open them
    python3 unfilter.py --all-accounts --apply                 # every account
"""

import argparse
import json
import os
import shutil
import sys
from collections import Counter
from email.utils import parseaddr

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config"))
import instance_settings as settings  # noqa: E402  (docs/PACKAGING.md)

CKPT_DIR = os.path.join(settings.get("DATA_DIR"), "gmail")
ACCOUNTS = tuple(settings.get_map("GMAIL_ACCOUNTS"))

# Re-open ONLY what the current classifier would now keep, judged by the SENDER of the drop: the
# drop log records the From line, and the backup caches one verdict per sender (sender-kinds.json:
# person / organisation / automated / bookings). Re-opening a whole reason would be far too blunt: of
# thousands of "calendar" drops, only the schedule mail is worth recovering; the rest is RSVP churn.
#   - a "bookings" sender (appointments, reservations, tickets, calendar reminders): re-open every
#     drop except Gmail's promotions bucket — the same rule classify_thread applies;
#   - a person or organisation sender: re-open the drops the old word-list rules made (the reasons
#     below are the old classifier's own labels); the structural drops (calendar invites, bulk
#     headers, promotions/social) still apply to them.
# A sender with no verdict yet is left alone (counted): run a sync first, it judges new senders.
_WORDLIST_REASONS = ("app/service notification", "transactional (receipt/billing/no-reply)",
                     "machine noise (cron/alert/self-note)", "unsubscribe request")


def load_kinds() -> dict:
    try:
        return json.load(open(os.path.join(CKPT_DIR, "sender-kinds.json"), encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _should_reopen(rec: dict, kinds: dict) -> bool:
    """True when the current classifier would now KEEP this dropped thread."""
    reason = rec.get("reason", "")
    kind = kinds.get(parseaddr(rec.get("from", "") or "")[1].lower())
    if kind == "bookings":
        return reason != "promotions/social"
    return kind in ("person", "organisation") and reason in _WORDLIST_REASONS


def load_dropped(label: str) -> list[dict]:
    path = os.path.join(CKPT_DIR, f"dropped.{label}.jsonl")
    if not os.path.exists(path):
        return []
    out = []
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return out


def reopen(label: str, apply: bool) -> dict:
    """Remove the wrongly-dropped tids from the checkpoint so the next sync re-processes them."""
    ckpt_path = os.path.join(CKPT_DIR, f"{label}.json")
    if not os.path.exists(ckpt_path):
        return {"account": label, "error": "no checkpoint"}
    ck = json.load(open(ckpt_path, encoding="utf-8"))
    done = set(ck.get("done", []))

    dropped = load_dropped(label)
    kinds = load_kinds()
    by_reason = Counter(d.get("reason", "?") for d in dropped)
    hits = [d for d in dropped if d.get("tid") and _should_reopen(d, kinds)]
    unjudged = sum(1 for d in dropped if parseaddr(d.get("from", "") or "")[1].lower() not in kinds)
    targets = {d["tid"] for d in hits}
    reopening = targets & done

    result = {
        "account": label,
        "dropped_total": len(dropped),
        "by_reason": dict(by_reason.most_common()),
        "matched_reasons": len(targets),
        "unjudged_senders": unjudged,
        "reopening": len(reopening),
        "done_before": len(done),
        "samples": [f"{d.get('from','')[:42]} | {d.get('subject','')[:58]}" for d in hits[:5]],
    }
    if not apply:
        result["applied"] = False
        return result

    shutil.copy2(ckpt_path, ckpt_path + ".bak")            # rollback point
    ck["done"] = sorted(done - reopening)
    tmp = ckpt_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(ck, fh)
    os.replace(tmp, ckpt_path)                             # atomic
    result["done_after"] = len(ck["done"])
    result["applied"] = True
    return result


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="unfilter", description=__doc__.split("\n")[0])
    p.add_argument("--account", action="append", help="account label (repeatable)")
    p.add_argument("--all-accounts", action="store_true")
    p.add_argument("--apply", action="store_true", help="write (default: dry-run report)")
    a = p.parse_args(argv)

    labels = list(ACCOUNTS) if a.all_accounts else (a.account or [])
    if not labels:
        p.error("pass --account <label> or --all-accounts")

    print(f"mode: {'APPLY' if a.apply else 'dry-run'}  (re-opening only drops the fixed classifier now keeps)")
    for label in labels:
        r = reopen(label, a.apply)
        if r.get("error"):
            print(f"  {label}: {r['error']}", file=sys.stderr)
            continue
        print(f"\n  {label}: {r['dropped_total']} dropped threads logged")
        for reason, n in r["by_reason"].items():
            print(f"      {n:6d}  {reason}")
        if r.get("unjudged_senders"):
            print(f"      ({r['unjudged_senders']} drop(s) from senders with no verdict yet: left alone)")
        for smp in r.get("samples", []):
            print(f"      ↳ re-open: {smp}")
        print(f"    checkpoint: {r['done_before']} done → re-opening {r['reopening']} thread(s)"
              + (f", now {r['done_after']}" if r.get("applied") else " (dry-run)"))
    if a.apply:
        print("\nDone. Re-run the sync to re-fetch + re-classify the re-opened threads, e.g.:")
        print("  python3 gmail-importer/gmail_backup.py --account <label>")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
