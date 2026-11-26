#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Classify-only PREVIEW — shows what the filter would KEEP vs EXCLUDE for an account/date range.
NO vault writes, NO S3 uploads, NO attachment fetches. Just decide() over each thread, logged so you
can audit. Resumable.

    python3 gmail_dryrun.py run <label> 2018/01/01      # classify everything dated < 2018/01/01
    python3 gmail_dryrun.py summarize <label>           # print summary + write review files (any time)
"""
import sys, os, json
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gmail_backup as gb
from email.utils import parseaddr
from collections import Counter, defaultdict
from datetime import datetime, timezone

OUTDIR = os.path.join(gb.CKPT_DIR, "dryrun")


def run(label, before):
    acct = gb.ACCOUNTS[label][1]
    contacts = gb.load_contacts()
    os.makedirs(OUTDIR, exist_ok=True)
    res_path = os.path.join(OUTDIR, f"{label}.results.jsonl")
    ck_path = os.path.join(OUTDIR, f"{label}.done.json")
    done = set(json.load(open(ck_path)).get("done", [])) if os.path.exists(ck_path) else set()
    qmain = ("-in:spam -in:trash -category:promotions -category:social -category:forums "
             f"-category:updates before:{before}")
    qme = f"from:me -in:spam -in:trash before:{before}"
    seen, tids = set(), []
    for q in (qmain, qme):
        for tid in gb.iter_thread_ids(label, q):
            if tid not in seen:
                seen.add(tid)
                tids.append(tid)
    print(f"{label}: {len(tids)} candidates (<{before}); {len(done)} already classified", flush=True)
    resf = open(res_path, "a", encoding="utf-8")
    n = k = d = 0
    for tid in tids:
        if tid in done:
            continue
        try:
            th = gb.without_spam_trash(gb.api(label, f"/threads/{tid}?format=full"))
            keep, reason = gb.decide(th, acct, contacts)
            if keep is None:                 # a sender the LLM could not judge: retried next run
                continue
            msgs = sorted(th.get("messages", []), key=gb.msg_dt)
            h0 = gb.headers(msgs[0]) if msgs else {}
            last = gb.msg_dt(msgs[-1]) if msgs else gb.msg_dt({})
            nm, addr = parseaddr(h0.get("from", ""))
            rec = {"tid": tid, "ts": int(last.timestamp()), "year": last.year,
                   "from": (nm or addr)[:60], "addr": addr.lower(),
                   "subject": (h0.get("subject", "") or "")[:120],
                   "kept": bool(keep), "reason": reason, "n": len(msgs)}
            resf.write(json.dumps(rec, ensure_ascii=False) + "\n")
            resf.flush()
            k += keep
            d += (not keep)
        except Exception as e:
            print(f"  {tid}: {e}", file=sys.stderr, flush=True)
        done.add(tid)
        n += 1
        if n % 300 == 0:
            json.dump({"done": list(done)}, open(ck_path, "w"))
            print(f"  {label}: {n}/{len(tids)} ({k} keep, {d} drop)", flush=True)
    json.dump({"done": list(done)}, open(ck_path, "w"))
    resf.close()
    print(f"{label}: DRYRUN DONE — {n} classified ({k} keep, {d} drop)", flush=True)


def load(label):
    p = os.path.join(OUTDIR, f"{label}.results.jsonl")
    rows = {}
    if os.path.exists(p):
        for line in open(p, encoding="utf-8"):
            line = line.strip()
            if line:
                try:
                    r = json.loads(line)
                    rows[r["tid"]] = r
                except json.JSONDecodeError:
                    pass
    return list(rows.values())


def summarize(label):
    recs = load(label)
    kept = [r for r in recs if r["kept"]]
    drop = [r for r in recs if not r["kept"]]
    print(f"\n=== {label} dry-run: {len(recs)} classified — {len(kept)} KEEP / {len(drop)} EXCLUDE "
          f"({100*len(kept)//max(len(recs),1)}% kept) ===")
    print("\nby year (keep / exclude):")
    yrs = sorted({r["year"] for r in recs})
    for y in yrs:
        yk = sum(1 for r in kept if r["year"] == y)
        yd = sum(1 for r in drop if r["year"] == y)
        print(f"  {y}: {yk:5} keep / {yd:5} exclude")
    print("\nexcluded by reason:")
    for reason, c in Counter(r["reason"] for r in drop).most_common():
        print(f"  {c:6}  {reason}")
    print("\nkept by reason:")
    for reason, c in Counter(r["reason"] for r in kept).most_common():
        print(f"  {c:6}  {reason}")
    # ⚠️ senders judged persons that were EXCLUDED (likeliest mistakes)
    pers = defaultdict(int)
    for r in drop:
        if gb.is_personal_domain(r["addr"]):
            pers[r["addr"]] += 1
    if pers:
        print(f"\n⚠️ person senders EXCLUDED ({len(pers)} senders) — review:")
        for a, c in sorted(pers.items(), key=lambda kv: -kv[1])[:30]:
            print(f"  {c:4}  {a}")
    # write review files (NOT in the vault)
    def table(rows):
        rows = sorted(rows, key=lambda r: r["ts"], reverse=True)
        out = ["| Date | From | Subject | n | Reason |", "|---|---|---|--:|---|"]
        for r in rows:
            dt = datetime.fromtimestamp(r["ts"], timezone.utc).strftime("%Y-%m-%d")
            out.append(f"| {dt} | {r['from'].replace('|','')} | {r['subject'].replace('|','')[:70]} "
                       f"| {r['n']} | {r['reason']} |")
        return "\n".join(out)
    open(os.path.join(OUTDIR, f"{label}.KEPT.md"), "w", encoding="utf-8").write(
        f"# {label} — would be INCLUDED ({len(kept)})\n\n" + table(kept) + "\n")
    open(os.path.join(OUTDIR, f"{label}.EXCLUDED.md"), "w", encoding="utf-8").write(
        f"# {label} — would be EXCLUDED ({len(drop)})\n\n" + table(drop) + "\n")
    print(f"\nreview files: {OUTDIR}/{label}.KEPT.md  +  {label}.EXCLUDED.md")


if __name__ == "__main__":
    mode = sys.argv[1]
    if mode == "run":
        run(sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else "2018/01/01")
    elif mode == "summarize":
        summarize(sys.argv[2])
