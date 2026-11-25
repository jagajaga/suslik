#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Recover threads the OLD over-aggressive filter dropped, under the new keep-biased filter.

The first run discarded huge amounts of real personal mail (short notes, old correspondence) because
the LLM judged it "generic". The filter has since been rewritten to keep all person-to-person mail.
This pass re-fetches every previously-DROPPED thread, re-decides it under the new filter, and journals
the ones now kept (rendering + encrypting attachments like the main importer). It NEVER re-touches
already-kept threads, so it only does the work needed to recover what was lost.

Resumable: tracks which dropped tids it has rechecked in recover.<label>.json, so a kill/restart
continues instead of starting over. Set RECOVER_LIMIT=N to cap per-account (for a smoke test).

    python3 recover_dropped.py [label ...]
"""
import sys, os, json
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gmail_backup as gb

LIMIT = int(os.environ.get("RECOVER_LIMIT", "0"))


def recover(label, vault):
    acct = gb.ACCOUNTS[label][1]
    contacts = gb.load_contacts()
    ck = os.path.join(gb.CKPT_DIR, f"{label}.json")
    jl = os.path.join(gb.CKPT_DIR, f"sections.{label}.jsonl")
    rck = os.path.join(gb.CKPT_DIR, f"recover.{label}.json")
    if not os.path.exists(ck):
        print(f"{label}: no checkpoint — skip", flush=True)
        return
    done = set(json.load(open(ck)).get("done", []))
    kept = set()
    if os.path.exists(jl):
        for line in open(jl, encoding="utf-8"):
            line = line.strip()
            if line:
                try:
                    kept.add(json.loads(line)["tid"])
                except Exception:
                    pass
    rechecked = set(json.load(open(rck)).get("rechecked", [])) if os.path.exists(rck) else set()
    dropped = [t for t in (done - kept) if t not in rechecked]
    if LIMIT:
        dropped = dropped[:LIMIT]
    print(f"{label}: {len(done)} seen, {len(kept)} kept, {len(dropped)} dropped to recheck"
          f"{' (LIMIT)' if LIMIT else ''}", flush=True)
    secf = open(jl, "a", encoding="utf-8")
    rec = n = 0
    for tid in dropped:
        try:
            th = gb.api(label, f"/threads/{tid}?format=full")
            keep, reason = gb.decide(th, acct, contacts)
            if keep is None:                 # a sender the LLM could not judge: recheck next run
                n += 1
                continue
            if keep:
                secf.write(json.dumps(gb.render_section(label, acct, th, contacts),
                                      ensure_ascii=False) + "\n")
                secf.flush()
                rec += 1
        except Exception as e:
            print(f"  {label} {tid}: {e}", file=sys.stderr, flush=True)
        rechecked.add(tid)
        n += 1
        if n % 200 == 0:
            json.dump({"rechecked": list(rechecked)}, open(rck, "w"))
            print(f"  {label}: {n}/{len(dropped)} rechecked, {rec} recovered", flush=True)
    secf.close()
    json.dump({"rechecked": list(rechecked)}, open(rck, "w"))
    wrote = gb.assemble(label, vault, jl)
    print(f"{label}: RECOVERY DONE — {rec} recovered of {len(dropped)} rechecked, assembled {wrote} notes",
          flush=True)


if __name__ == "__main__":
    V = gb.VAULT_DEFAULT
    for lbl in (sys.argv[1:] or list(gb.ACCOUNTS)):
        recover(lbl, V)
