#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""People registry CLI - used by the bot skill and host jobs. One line per result; failures start with ⚠️.

  people.py find <name|email|phone>          people.py show <who>
  people.py same <who> <who>                 people.py different <who> <who>
  people.py alias <who> <alias>              people.py rename <who> <new name>
  people.py add <who> email|phone|tg <value> people.py split email|phone|tg <value> [name]
  people.py queue [n]                        people.py answer q<id> same|different|skip [letters]
  people.py accept-exact                     people.py stats
  people.py refresh                          (host: re-seed from all sources + suggest)
<who> is a person id (p_…) or any name/email/phone that identifies exactly one person.
"""
import json
import sys

import people_match as M
from people_registry import Registry

SOURCES = {"telegram": "Telegram", "google-contacts": "Contacts", "calendar": "Calendar", "voice": "Voice",
           "conversations": "Telegram", "aliases": "Telegram", "owner": "you", "user": "you"}


def label(reg, pid: str) -> str:
    c = reg.card(pid)
    srcs = sorted({SOURCES.get(r["source"], r["source"]) for r in reg.db.execute("SELECT source FROM alias WHERE person_id=?", (pid,))})
    hints = []
    for i in c["identifiers"]:
        if i["kind"] == "email":
            hints.append(i["value"].split("@")[-1])
        elif i["kind"] in ("phone", "wa"):
            hints.append("…" + i["value"][-4:])
    return f"{c['name']} ({', '.join(srcs)}{'; ' + ', '.join(sorted(set(hints))[:2]) if hints else ''})"


def who(reg, arg: str) -> str:
    if arg.startswith("p_") and reg.person(arg):
        return reg.resolve(arg)
    rows = reg.find(arg)
    if len(rows) == 1:
        return rows[0]["id"]
    if not rows:
        raise SystemExit(f"⚠️ nobody matches «{arg}»")
    raise SystemExit("⚠️ «%s» matches several people: %s" % (arg, "; ".join(f"{label(reg, r['id'])} = {r['id']}" for r in rows[:6])))


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 1
    reg = Registry()
    cmd, args = argv[0], argv[1:]
    if cmd == "find":
        rows = reg.find(" ".join(args))
        print("\n".join(f"- {label(reg, r['id'])} = {r['id']}" for r in rows) or "Nobody found.")
    elif cmd == "show":
        c = reg.card(who(reg, " ".join(args)))
        print(f"{c['name']}{' (you)' if c['owner'] else ''} = {c['id']}")
        print("  also known as: " + ", ".join(a for a in c["aliases"] if a != c["name"]) if len(c["aliases"]) > 1 else "  no other names")
        for i in c["identifiers"]:
            print(f"  {i['kind']}: {i['value']}  ({i['source']}{', confirmed' if i['verified'] else ''})")
    elif cmd == "same":
        a, b = who(reg, args[0]), who(reg, args[1])
        pid = reg.merge(a, b, reason="user")
        print(f"✅ Merged: {label(reg, pid)} = {pid}")
    elif cmd == "different":
        reg.mark_not_same(who(reg, args[0]), who(reg, args[1]))
        print("✅ Noted: different people; I won't suggest them again.")
    elif cmd == "alias":
        pid = who(reg, args[0]); reg.add_alias(pid, " ".join(args[1:]), "user")
        print(f"✅ {reg.card(pid)['name']} is also «{' '.join(args[1:])}».")
    elif cmd == "rename":
        pid = who(reg, args[0]); reg.rename(pid, " ".join(args[1:]))
        print(f"✅ Renamed to {' '.join(args[1:])}.")
    elif cmd == "add":
        pid, kind, value = who(reg, args[0]), args[1], args[2]
        before = reg.by_identifier(kind, value)
        pid = reg.add_identifier(pid, kind, value, "user", verified=True)
        print(f"✅ {kind} {value} → {label(reg, pid)}" + (" (merged with the person who already had it)" if before and before != pid else ""))
    elif cmd == "split":
        new = reg.split_identifier(args[0], args[1], " ".join(args[2:]) or None)
        print(f"✅ {args[0]} {args[1]} now belongs to a separate person = {new}")
    elif cmd == "queue":
        for i, g in enumerate(M.groups(reg, int(args[0]) if args else 5), 1):
            print(f"{i}) " + "  ↔  ".join(label(reg, m) for m in g["members"]) + f"  · {g['rule'].replace('_', ' ')}")
        print(f"{reg.stats()['pending']} pairs pending in total.")
    elif cmd == "answer":
        qid = int(args[0].lstrip("qQ"))
        picks = [ord(x.lower()) - ord("a") for x in "".join(args[2:]).replace(",", "") if x.isalpha()]
        pid = M.answer(reg, qid, args[1], picks or None)
        print(f"✅ q{qid}: " + (f"one person now: {label(reg, pid)}" if pid else args[1]))
    elif cmd == "accept-exact":
        print(f"✅ Merged {M.accept_rule(reg, 'full_name')} exact full-name matches.")
    elif cmd == "stats":
        print(json.dumps(reg.stats()))
    elif cmd == "refresh":
        import people_seed
        print(json.dumps({"seeded": people_seed.seed(reg), "new_candidates": M.suggest(reg), **reg.stats()}))
    else:
        print(f"⚠️ unknown command {cmd}")
        return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except KeyError as e:
        print(f"⚠️ not found: {e}")
        sys.exit(1)
