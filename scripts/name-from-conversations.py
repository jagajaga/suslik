#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Derive each person's NAME from the CONVERSATION itself (not the chat-title label).

Reads the full Telegram VAULT markdown (covers all chats, unlike the pruned store), builds a
two-speaker transcript per chat, and reuses infer-aliases' Haiku inference to extract the OTHER
person's real name + diminutives from how they're addressed in the messages. Writes
data/conv-names.json keyed by the graph namespace's user_id.

    python3 scripts/name-from-conversations.py
"""
import sys, os, re, json, importlib.util
from concurrent.futures import ThreadPoolExecutor, as_completed

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("ia", os.path.join(ROOT, "scripts", "infer-aliases.py"))
ia = importlib.util.module_from_spec(spec); spec.loader.exec_module(ia)

sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config"))
import instance_settings as settings  # noqa: E402  (docs/PACKAGING.md)
VAULT = os.path.join(settings.get("VAULT_HOST_DIR"), "Telegram")
NS_NAMES = "/tmp/ns_names.txt"          # graph namespace -> sample Episodic.name (built earlier)
OUT = os.path.join(ROOT, "data", "conv-names.json")
SELF = os.environ.get("FEEDER_SELF_NAME") or settings.get("OWNER_NAME")
HDR = re.compile(r"^\*\*.*·\s*(.+?)\*\*")
CONCURRENCY = 8


def norm(s): return re.sub(r"\s+", " ", (s or "").lower().replace("_", " ")).strip()


def folder_index():
    idx = {}
    for d in os.listdir(VAULT):
        if os.path.isdir(os.path.join(VAULT, d)):
            idx.setdefault(norm(d), d)
    return idx


def namespaces():
    """[(user_id, title, group_id)] from the graph namespace dump."""
    out = []
    for ln in open(NS_NAMES, encoding="utf-8"):
        if "," not in ln:
            continue
        gid = ln.split(",", 1)[0].strip().strip('"')
        nm = ln.split(",", 1)[1].strip().strip('"')
        if not gid.startswith(("tg_", "tgchat_")):
            continue
        m = re.search(r"·\s*(.+?)\s*·", nm)
        title = (m.group(1).strip() if m else nm)
        out.append((gid.split("_", 1)[1], title, gid))
    return out


def transcript(folder):
    """Two-speaker vocative-biased sample: 'M:'=owner, 'T:'=other."""
    msgs, sender = [], None
    path = os.path.join(VAULT, folder)
    for fn in sorted(os.listdir(path)):
        if not fn.endswith(".md"):
            continue
        try:
            for ln in open(os.path.join(path, fn), encoding="utf-8", errors="ignore"):
                m = HDR.match(ln)
                if m:
                    sender = m.group(1).strip(); continue
                s = ln.strip()
                if sender and s and not s.startswith("#"):
                    msgs.append(("M" if sender == SELF else "T", s[:200]))
        except OSError:
            continue
    if not msgs:
        return ""
    idx = sorted(range(len(msgs)), key=lambda i: ia._cue_score(msgs[i][1]), reverse=True)[:ia.MAX_MSGS]
    chosen = [msgs[i] for i in sorted(idx)]
    return "\n".join(f"{w}: {t}" for w, t in chosen)[:ia.MAX_CHARS]


def main():
    key = ia.load_key()
    fidx = folder_index()
    ns = namespaces()
    work = []
    for uid, title, gid in ns:
        folder = fidx.get(norm(title))
        if folder:
            work.append((uid, title, gid, folder))
    print(f"{len(ns)} namespaces; {len(work)} matched to a vault folder; inferring names from conversations "
          f"({ia.MODEL}, concurrency {CONCURRENCY})", flush=True)
    results = {}

    def run(item):
        uid, title, gid, folder = item
        try:
            t = transcript(folder)
            r = ia.infer(title, t, key)
            r.update({"title": title, "group_id": gid, "folder": folder})
            return uid, r
        except Exception as e:
            return uid, {"title": title, "group_id": gid, "error": str(e)[:160]}

    done = 0
    with ThreadPoolExecutor(max_workers=CONCURRENCY) as ex:
        futs = {ex.submit(run, w): w for w in work}
        for fut in as_completed(futs):
            uid, r = fut.result()
            results[uid] = r
            done += 1
            if done % 40 == 0:
                print(f"  {done}/{len(work)}…", flush=True)
            if not r.get("error") and r.get("real_name") and not r.get("is_group"):
                pass
    json.dump(results, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    named = sum(1 for r in results.values() if r.get("real_name") and not r.get("is_group") and not r.get("error"))
    groups = sum(1 for r in results.values() if r.get("is_group"))
    errs = sum(1 for r in results.values() if r.get("error"))
    print(f"DONE: {len(results)} inferred -> {OUT} | {named} real names, {groups} groups, {errs} errors", flush=True)


if __name__ == "__main__":
    main()
