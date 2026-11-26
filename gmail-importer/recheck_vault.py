#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Re-check the Gmail threads already in the vault (and the graph) under today's filter.

The sync checkpoints every thread it has seen, so a stricter rule only ever reaches new mail: what an
older rule let in (bills, receipts, notices) stays in the vault and in the graph. This finds the kept
threads today's rules drop, says how much of the vault and the graph they are, and takes them out
only when asked to, reversibly.

    recheck_vault.py fetch   --account L         slim copies of every thread in the vault (headers,
                                                 labels, snippets, calendar METHOD; no bodies) ->
                                                 <gmail data>/recheck/L.slim.jsonl. Read-only, resumable.
    recheck_vault.py judge   --account L [--yes] the sender and thread verdicts the decisions need:
                                                 prints the number of LLM requests, asks only with --yes
    recheck_vault.py report  --account L         what would go: counts by reason, example subjects, and
                                                 the graph episodes made from it -> recheck/L.flips.jsonl
    recheck_vault.py prune   --account L [--apply]   take it out of the vault and the graph. Dry run
                                                 unless --apply; --apply keeps everything it removes
                                                 under <gmail data>/pruned/<stamp>/
    recheck_vault.py restore <gmail data>/pruned/<stamp> [--apply]   put back what that prune removed

What prune does, per account:
  - vault: the threads leave sections.L.jsonl (the journal the notes are assembled from), their
    notes are re-assembled, a note left with no thread is moved to the backup; each thread is logged
    to dropped.L.jsonl with its reason, so the apps and unfilter.py see it like any other drop;
  - graph: the Gmail episodes made only from those threads (one per correspondent and day) are
    exported to the backup with the entities and facts only they produced, then deleted
    (graph-tools/prune_episodes.py, run in the graph-tools container). An episode that also holds
    mail that stays is listed and left alone.
The checkpoint is not touched: the threads stay "done", so the sync does not fetch them again.

Stdlib only (the graph step runs in the graph-tools container, which has the Bolt driver).
"""
import argparse
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gmail_backup as gb  # noqa: E402

RECHECK_DIR = os.path.join(gb.CKPT_DIR, "recheck")
PRUNED_DIR = os.path.join(gb.CKPT_DIR, "pruned")
GRAPH_TOOL = os.path.join(gb.ROOT, "graph-tools", "prune_episodes.py")
_MSG_RE = re.compile(r"^\*\*(\d{4}-\d\d-\d\d) \d\d:\d\d · ", re.M)    # a message block in a note
_AUTHOR_RE = re.compile(r"^\*\*\d{4}-\d\d-\d\d \d\d:\d\d · (.+?)\*\*", re.M)
_EMAIL_FM_RE = re.compile(r"^email:\s*(.+?)\s*$", re.M)


def _jsonl(path):
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    yield json.loads(line)
                except json.JSONDecodeError:
                    continue


def load_sections(label):
    """tid -> the last section record of the vault journal (what assemble() writes notes from)."""
    return {r["tid"]: r for r in _jsonl(os.path.join(gb.CKPT_DIR, f"sections.{label}.jsonl")) if "tid" in r}


# ---------- fetch: slim copies ----------
def _slim_payload(p):
    out = {"mimeType": p.get("mimeType", ""), "filename": p.get("filename", ""),
           "headers": [{"name": h["name"], "value": h["value"][:400]} for h in p.get("headers", [])]}
    mt, fn = (p.get("mimeType") or "").lower(), (p.get("filename") or "").lower()
    if mt in ("text/calendar", "application/ics") or fn.endswith(".ics"):
        ics = gb.b64d((p.get("body") or {}).get("data", "")).decode("utf-8", "replace")
        mm = re.search(r"(?im)^METHOD:\s*([A-Z-]+)", ics)
        out["body"] = {"data": base64.urlsafe_b64encode(f"METHOD:{mm.group(1)}\n".encode()).decode() if mm else ""}
    parts = [sp for sp in (_slim_payload(x) for x in p.get("parts", []) or []) if "body" in sp or sp.get("parts")]
    for sp in parts:
        sp["headers"] = []
    if parts:
        out["parts"] = parts
    return out


def slim(th):
    """What the classifier reads of a thread: headers, labels, snippets, calendar METHODs. No bodies."""
    return {"id": th["id"], "messages": [
        {"id": m.get("id"), "threadId": m.get("threadId") or th["id"], "labelIds": m.get("labelIds", []),
         "internalDate": m.get("internalDate"), "snippet": m.get("snippet", ""),
         "payload": _slim_payload(m.get("payload", {}))} for m in th.get("messages", [])]}


def fetch(label, workers=2):
    """Slim copies of every vault thread. Gmail's per-minute quota is the limit, so few workers;
    a thread that failed is fetched again next time, one Gmail no longer has (404) is not."""
    os.makedirs(RECHECK_DIR, exist_ok=True)
    path = os.path.join(RECHECK_DIR, f"{label}.slim.jsonl")
    have = {r["id"] for r in _jsonl(path) if "messages" in r or "404" in r.get("error", "")}
    sections = load_sections(label)
    owner = {n.lower() for n in gb.ME_NAMES} | {(gb.settings.get("OWNER_NAME") or "").lower()}
    tids = [t for t in sections if t not in have]
    # threads the owner wrote in stay whatever their senders are: fetch the others first
    tids.sort(key=lambda t: any(a.strip().lower() in owner for a in _AUTHOR_RE.findall(sections[t].get("md", ""))))
    print(f"{label}: {len(have)} fetched before, {len(tids)} to fetch", flush=True)

    def one(t):
        try:
            if sections[t].get("n") == 1:             # a thread's id is its first message's: half the quota
                try:
                    return slim({"id": t, "messages": [gb.api(label, f"/messages/{t}?format=full")]})
                except urllib.error.HTTPError as e:
                    if e.code != 404:                 # that first message is gone: ask for the thread
                        raise
            return slim(gb.api(label, f"/threads/{t}?format=full"))
        except Exception as e:  # noqa: BLE001 — recorded, fetched again next run
            return {"id": t, "error": str(e)[:200]}
    with open(path, "a", encoding="utf-8") as f, ThreadPoolExecutor(workers) as ex:
        for n, rec in enumerate(ex.map(one, tids), 1):
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            if n % 200 == 0:
                f.flush()
                print(f"  {label}: {n}/{len(tids)}", flush=True)
    print(f"{label}: fetched {len(tids)}", flush=True)


def load_slim(label):
    """tid -> slim thread (the last good copy)."""
    out = {}
    for r in _jsonl(os.path.join(RECHECK_DIR, f"{label}.slim.jsonl")):
        if "messages" in r:
            out[r["id"]] = r
    return out


# ---------- judge: the verdicts the decisions need ----------
def _verdict_matters(msgs, acct, unknown):
    """True when the senders' missing verdicts could change the thread's fate (keep vs drop)."""
    outcomes = set()
    for kind in gb.SENDER_KINDS:
        for a in unknown:
            gb._kinds[a] = kind
        keep, reason = gb.classify_thread(msgs, acct, CONTACTS)
        outcomes.add("thread" if reason == gb.NOT_JUDGED else keep)
    for a in unknown:
        gb._kinds.pop(a, None)
    return len(outcomes) > 1


def senders_needed(label, slim_threads):
    acct = gb.ACCOUNTS[label][1]
    need, threads = set(), []
    for th in slim_threads.values():
        th = gb.without_spam_trash(th)
        msgs = th.get("messages", [])
        unknown = gb.addresses_to_judge(msgs, acct, CONTACTS)
        if unknown and _verdict_matters(msgs, acct, unknown):
            need |= set(unknown)
            threads.append(th)
    return need, threads


def judge(label, yes=False):
    acct = gb.ACCOUNTS[label][1]
    slim_threads = load_slim(label)
    need, threads = senders_needed(label, slim_threads)
    prof = gb._sender_profiles(threads, acct, CONTACTS, need)
    sender_req = -(-len(need) // 40)
    print(f"{label}: {len(slim_threads)} threads; {len(need)} senders need a verdict ({sender_req} requests "
          f"of up to 40)", flush=True)
    if need and yes:
        got = gb.judge_addresses(prof, need=need)
        print(f"  judged {got}/{len(need)} senders", flush=True)
    todo = gb.threads_to_judge([gb.without_spam_trash(t) for t in slim_threads.values()], acct, CONTACTS)
    print(f"{label}: {len(todo)} organisation threads need a verdict ({-(-len(todo) // 25)} requests of up "
          f"to 25){'' if yes else ' — run with --yes to ask'}", flush=True)
    if todo and yes:
        got = gb.judge_threads(todo, acct, CONTACTS)
        print(f"  judged {got}/{len(todo)} threads", flush=True)


# ---------- report: what today's rules drop ----------
def _days(md):
    return sorted(set(_MSG_RE.findall(md or "")))


def _note_email(vault, path):
    """The address the graph feeder files this note's correspondent under (the first year-note's
    frontmatter email, as gmail_feeder.read_correspondent reads it)."""
    d = os.path.dirname(os.path.join(vault, path))
    try:
        names = sorted(n for n in os.listdir(d) if n.endswith(".md"))
    except OSError:
        return ""
    for n in names:
        try:
            head = open(os.path.join(d, n), encoding="utf-8", errors="ignore").read(4000)
        except OSError:
            continue
        m = _EMAIL_FM_RE.search(head.split("\n---", 2)[0] if head.startswith("---") else "")
        if m:
            return m.group(1).strip()
    return os.path.basename(d)


def verdict(th, acct):
    th = gb.without_spam_trash(th)
    if not th.get("messages"):
        return False, "spam or trash"
    return gb.classify_thread(th["messages"], acct, CONTACTS)


def recheck(label, vault):
    """(flips, stats): the vault threads today's rules drop, with what the graph holds of them."""
    acct = gb.ACCOUNTS[label][1]
    sections = load_sections(label)
    slim_threads = load_slim(label)
    flips, stats = [], Counter()
    for tid, rec in sections.items():
        th = slim_threads.get(tid)
        if th is None:
            stats["not fetched"] += 1
            continue
        keep, reason = verdict(th, acct)
        if keep is None:
            stats["undecided"] += 1
        elif keep:
            stats["kept"] += 1
        else:
            stats["dropped"] += 1
            flips.append({"tid": tid, "account": label, "reason": reason, "path": rec["path"], "kind": rec["kind"],
                          "subject": rec.get("subject", ""), "people": rec.get("people", ""), "ts": rec.get("ts", 0),
                          "days": _days(rec.get("md", "")),
                          "from": gb.headers(sorted(th["messages"], key=gb.msg_dt)[0]).get("from", "")[:140]})
    # the graph holds per-person notes only, one episode per correspondent and day: an episode goes
    # when every thread of that note on that day goes, and is left (listed) when some of it stays
    gone = {f["tid"] for f in flips}
    stay_days = defaultdict(set)
    for tid, rec in sections.items():
        if rec["kind"] == "person" and tid not in gone:
            stay_days[os.path.dirname(rec["path"])].update(_days(rec.get("md", "")))
    emails = {}
    for f in flips:
        if f["kind"] != "person":
            continue
        d = os.path.dirname(f["path"])
        if d not in emails:
            emails[d] = _note_email(vault, f["path"])
        f["graph_email"] = emails[d]
        f["episodes_alone"] = [x for x in f["days"] if x not in stay_days[d]]
        f["episodes_shared"] = [x for x in f["days"] if x in stay_days[d]]
    return flips, stats


def episode_keys(flips, label):
    """{(group_id, day, account email)} of the episodes only these threads made, and of shared ones."""
    acct = gb.ACCOUNTS[label][1]
    ns = lambda e: "gmail_" + re.sub(r"[^A-Za-z0-9]+", "_", e).strip("_")  # noqa: E731 — gmail_feeder.namespace_for
    alone = {(ns(f["graph_email"]), d, acct) for f in flips if f.get("graph_email") for d in f["episodes_alone"]}
    shared = {(ns(f["graph_email"]), d, acct) for f in flips if f.get("graph_email") for d in f["episodes_shared"]}
    return alone, shared


def _graph_container():
    out = subprocess.run(["docker", "ps", "-q", "--filter", "label=com.docker.compose.service=graph-tools"],
                         capture_output=True, text=True, check=True).stdout.split()
    if not out:
        raise SystemExit("graph-tools is not running: the graph step needs it")
    return out[0]


def graph_tool(args, plan=None):
    """Run graph-tools/prune_episodes.py in the graph-tools container (it has the Bolt driver and the
    graph's credentials). `plan` goes in as /tmp/prune-plan.json. Returns its JSON answer."""
    ctr = _graph_container()
    subprocess.run(["docker", "cp", GRAPH_TOOL, f"{ctr}:/tmp/prune_episodes.py"], check=True)
    if plan is not None:
        tmp = os.path.join(RECHECK_DIR, "prune-plan.json")
        json.dump(plan, open(tmp, "w", encoding="utf-8"))
        subprocess.run(["docker", "cp", tmp, f"{ctr}:/tmp/prune-plan.json"], check=True)
    p = subprocess.run(["docker", "exec", ctr, "python", "/tmp/prune_episodes.py", *args],
                       capture_output=True, text=True)
    if p.returncode != 0:
        raise SystemExit(f"prune_episodes failed: {p.stderr[-800:]}")
    return json.loads(p.stdout.strip().splitlines()[-1])


def _plan(keys):
    return [{"group_id": g, "day": d, "account": a} for g, d, a in sorted(keys)]


def report(label, vault, graph=True):
    flips, stats = recheck(label, vault)
    os.makedirs(RECHECK_DIR, exist_ok=True)
    with open(os.path.join(RECHECK_DIR, f"{label}.flips.jsonl"), "w", encoding="utf-8") as f:
        for r in flips:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    print(f"\n=== {label}: {sum(stats.values())} threads in the vault — {stats['kept']} stay, "
          f"{stats['dropped']} would go, {stats['undecided']} undecided (no verdict yet), "
          f"{stats['not fetched']} not fetched")
    for reason, n in Counter(r["reason"] for r in flips).most_common():
        print(f"  {n:6}  {reason}")
    notes = Counter(r["path"] for r in flips)
    print(f"  notes touched: {len(notes)} (person threads {sum(r['kind'] == 'person' for r in flips)}, "
          f"group threads {sum(r['kind'] == 'group' for r in flips)})")
    alone, shared = episode_keys(flips, label)
    out = {"account": label, "stats": dict(stats), "by_reason": dict(Counter(r["reason"] for r in flips)),
           "episode_days_alone": len(alone), "episode_days_shared": len(shared)}
    if graph and (alone or shared):
        g = graph_tool(["count", "--plan", "/tmp/prune-plan.json"],
                       plan={"alone": _plan(alone), "shared": _plan(shared)})
        out.update(g)
        print(f"  graph: {g.get('alone', 0)} episodes made only from these threads (would go), "
              f"{g.get('shared', 0)} also holding mail that stays (left)")
    for r in sorted(flips, key=lambda r: -r["ts"])[:12]:
        print(f"    {r['reason']:28} {r['from'][:40]:40} | {r['subject'][:70]}")
    return out


# ---------- prune / restore ----------
def _rewrite_jsonl(path, keep_line):
    tmp = path + ".tmp"
    with open(path, encoding="utf-8", errors="replace") as src, open(tmp, "w", encoding="utf-8") as dst:
        for line in src:
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                dst.write(line)
                continue
            if keep_line(r):
                dst.write(line)
    os.replace(tmp, path)


def prune(label, vault, apply=False, graph=True):
    flips, stats = recheck(label, vault)
    gone = {r["tid"] for r in flips}
    alone, shared = episode_keys(flips, label)
    print(f"{label}: {len(gone)} threads would leave the vault "
          f"({', '.join(f'{n} {k}' for k, n in Counter(r['reason'] for r in flips).most_common())}); "
          f"{len(alone)} correspondent-days of graph episodes go, {len(shared)} shared ones stay")
    if not apply:
        if graph and alone:
            g = graph_tool(["count", "--plan", "/tmp/prune-plan.json"], plan={"alone": _plan(alone), "shared": []})
            print(f"  graph: {g.get('alone', 0)} episodes would be exported and deleted")
        print("  dry run: nothing changed (--apply to do it)")
        return
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    bak = os.path.join(PRUNED_DIR, f"{stamp}-{label}")
    os.makedirs(bak)
    sec_path = os.path.join(gb.CKPT_DIR, f"sections.{label}.jsonl")
    drop_path = os.path.join(gb.CKPT_DIR, f"dropped.{label}.jsonl")
    shutil.copy2(sec_path, os.path.join(bak, "sections.before.jsonl"))   # restore puts it back in order
    json.dump({"account": label, "stamp": stamp, "vault": vault, "tids": sorted(gone)},
              open(os.path.join(bak, "manifest.json"), "w", encoding="utf-8"))
    # 1. the vault: out of the journal, into the drop log, notes re-assembled
    _rewrite_jsonl(sec_path, lambda r: r.get("tid") not in gone)
    with open(drop_path, "a", encoding="utf-8") as f:
        for r in flips:
            f.write(json.dumps({"tid": r["tid"], "ts": r["ts"], "from": r["from"], "subject": r["subject"][:180],
                                "reason": r["reason"], "pruned": stamp}, ensure_ascii=False) + "\n")
    left = {r["path"] for r in load_sections(label).values()}
    for path in sorted({r["path"] for r in flips} - left):          # a note with no thread left
        src = os.path.join(vault, path)
        if os.path.exists(src):
            dst = os.path.join(bak, "notes", path)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.move(src, dst)
    print(f"  vault: {len(gone)} threads out, {gb.assemble(label, vault, sec_path)} notes re-assembled, "
          f"{gb.assemble_dropped(label, vault, drop_path)} in the filtered list")
    # 2. the graph: export, then delete, the episodes only these threads made
    if graph and alone:
        g = graph_tool(["delete", "--plan", "/tmp/prune-plan.json", "--backup", f"/tmp/prune-{stamp}.jsonl"],
                       plan={"alone": _plan(alone), "shared": []})
        subprocess.run(["docker", "cp", f"{_graph_container()}:/tmp/prune-{stamp}.jsonl",
                        os.path.join(bak, "graph.jsonl")], check=True)
        print(f"  graph: {g.get('episodes', 0)} episodes, {g.get('entities', 0)} entities and "
              f"{g.get('facts', 0)} facts exported to the backup and deleted")
    print(f"  backup: {bak}  (restore: recheck_vault.py restore {bak} --apply)")


def restore(bak, apply=False):
    man = json.load(open(os.path.join(bak, "manifest.json"), encoding="utf-8"))
    label, vault, stamp, tids = man["account"], man["vault"], man["stamp"], set(man["tids"])
    graph_file = os.path.join(bak, "graph.jsonl")
    print(f"{label}: puts back {len(tids)} threads"
          + (" and the graph's episodes" if os.path.exists(graph_file) else ""))
    if not apply:
        print("  dry run: nothing changed (--apply to do it)")
        return
    sec_path = os.path.join(gb.CKPT_DIR, f"sections.{label}.jsonl")
    drop_path = os.path.join(gb.CKPT_DIR, f"dropped.{label}.jsonl")
    # the journal as it was before the prune (its order names the notes), then what the sync added since
    before = open(os.path.join(bak, "sections.before.jsonl"), encoding="utf-8").read().splitlines(keepends=True)
    known = set(before)
    since = [ln for ln in open(sec_path, encoding="utf-8").read().splitlines(keepends=True) if ln not in known]
    tmp = sec_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.writelines(before + since)
    os.replace(tmp, sec_path)
    _rewrite_jsonl(drop_path, lambda r: not (r.get("pruned") == stamp and r.get("tid") in tids))
    notes = os.path.join(bak, "notes")
    print(f"  vault: {gb.assemble(label, vault, sec_path)} notes re-assembled "
          f"({'old copies kept in ' + notes if os.path.isdir(notes) else 'no note was removed'})")
    gb.assemble_dropped(label, vault, drop_path)
    if os.path.exists(graph_file):
        ctr = _graph_container()
        subprocess.run(["docker", "cp", graph_file, f"{ctr}:/tmp/prune-restore.jsonl"], check=True)
        g = graph_tool(["restore", "--backup", "/tmp/prune-restore.jsonl"])
        print(f"  graph: {g.get('nodes', 0)} nodes and {g.get('rels', 0)} relationships put back")


CONTACTS = {}


def main(argv=None):
    global CONTACTS
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("cmd", choices=["fetch", "judge", "report", "prune", "restore"])
    ap.add_argument("backup", nargs="?", help="restore: the backup directory a prune wrote")
    ap.add_argument("--account", action="append", help="account label (repeatable; default: all)")
    ap.add_argument("--vault", default=gb.VAULT_DEFAULT)
    ap.add_argument("--apply", action="store_true", help="prune/restore: change things (default: dry run)")
    ap.add_argument("--yes", action="store_true", help="judge: ask the LLM")
    ap.add_argument("--no-graph", action="store_true", help="leave the graph out")
    ap.add_argument("--workers", type=int, default=2)
    a = ap.parse_args(argv)
    CONTACTS = gb.load_contacts()
    if a.cmd == "restore":
        if not a.backup:
            ap.error("restore needs the backup directory")
        restore(a.backup, a.apply)
        return 0
    labels = a.account or list(gb.ACCOUNTS)
    results = []
    for label in labels:
        if a.cmd == "fetch":
            fetch(label, a.workers)
        elif a.cmd == "judge":
            judge(label, a.yes)
        elif a.cmd == "report":
            results.append(report(label, a.vault, graph=not a.no_graph))
        elif a.cmd == "prune":
            prune(label, a.vault, apply=a.apply, graph=not a.no_graph)
    if results:
        with open(os.path.join(RECHECK_DIR, "report.json"), "w", encoding="utf-8") as f:
            json.dump({"at": int(time.time()), "accounts": results}, f, indent=1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
