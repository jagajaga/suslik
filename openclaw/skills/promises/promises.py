#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""The owner's promises: what they said they'd do (and what others owe them).

  promises.py list [--all] [--theirs] [--limit N]   open ones; --all adds what others owe
  promises.py with <name|p_id>                      open promises involving one person
  promises.py show <id>
  promises.py done <id> [<id>...]
  promises.py drop <id> [<id>...]                   not a real promise / no longer relevant
  promises.py reopen <id>
  promises.py due <id> <YYYY-MM-DD|none>
  promises.py add "<text>" [--to <name>] [--due YYYY-MM-DD] [--theirs]
"""
import argparse
import hashlib
import re
import sys
import time
from datetime import date
from pathlib import Path

import promises_store as S

HERE = Path(__file__).resolve().parent


def registry():
    """The people registry, if available (sibling skill)."""
    try:
        sys.path.insert(0, str(HERE.parent / "people-registry"))
        from people_registry import Registry
        return Registry()
    except Exception:
        return None


def local_today() -> str:
    """Today in the owner's time zone (resolved by the host jobs into runtime.json)."""
    try:
        import json
        from datetime import datetime
        from zoneinfo import ZoneInfo
        tz = json.loads((S.state_dir() / "runtime.json").read_text(encoding="utf-8")).get("tz")
        return datetime.now(ZoneInfo(tz)).date().isoformat()
    except Exception:
        return date.today().isoformat()


def fmt_due(due: str, today: str) -> str:
    if not due:
        return ""
    if due < today:
        return " — overdue since " + due
    if due == today:
        return " — due today"
    return " — by " + due


def source(r) -> str:
    kind = {"meeting": "meeting", "telegram": "Telegram", "whatsapp": "WhatsApp", "manual": "added by you"}
    s = kind.get(r["source_kind"], r["source_kind"])
    if r["source_title"]:
        s += " «" + r["source_title"] + "»"
    if r["source_date"]:
        s += " " + r["source_date"]
    return s


def line(r, today: str, with_source: bool = True) -> str:
    who = r["person_name"] or ""
    if r["direction"] == "they_owe":
        head = (who or "someone") + " owes you: " + r["text"]
    else:
        head = r["text"] + ((" (to " + who + ")") if who else "")
    out = "#" + str(r["id"]) + " " + head + fmt_due(r["due"], today)
    if with_source:
        out += "\n   ↳ " + source(r)
        if r["source_link"]:
            out += " · " + r["source_link"]
    return out


def resolve_person(name: str):
    reg = registry()
    if not reg:
        return None, name
    rows = reg.find(name)
    if len(rows) == 1:
        return rows[0]["id"], rows[0]["display_name"]
    if len(rows) > 1:
        raise ValueError("several people match " + repr(name) + ": " +
                         "; ".join(r["display_name"] + " (" + r["id"] + ")" for r in rows[:6]) +
                         " — ask which one and pass the id")
    return None, name


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(add_help=True)
    ap.add_argument("cmd")
    ap.add_argument("args", nargs="*")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--theirs", action="store_true")
    ap.add_argument("--limit", type=int, default=15)
    ap.add_argument("--to", default="")
    ap.add_argument("--due", default="")
    a = ap.parse_args(argv)
    st = S.Store()
    today = local_today()
    try:
        if a.cmd == "list":
            if a.theirs:
                rows = st.open("they_owe", limit=a.limit)
            elif a.all:
                rows = st.open(limit=a.limit)
            else:
                rows = st.open("i_owe", limit=a.limit)
            if not rows:
                print("No open promises.")
            for r in rows:
                print(line(r, today))
        elif a.cmd == "with":
            q = " ".join(a.args)
            pid, name = (q, q) if q.startswith("p_") else resolve_person(q)
            rows = st.open(person_ids=[pid]) if pid else [
                r for r in st.open() if name.lower() in (r["person_name"] or "").lower()]
            print("\n".join(line(r, today) for r in rows) or "Nothing open with " + name + ".")
        elif a.cmd == "show":
            r = st.get(a.args[0].lstrip("#"))
            if not r:
                raise ValueError("no promise #" + a.args[0])
            print(line(r, today) + "\n   status: " + r["status"] + (("\n   quote: " + r["quote"]) if r["quote"] else ""))
        elif a.cmd in ("done", "drop", "reopen"):
            status = {"done": "done", "drop": "dismissed", "reopen": "open"}[a.cmd]
            ids = [x.lstrip("#") for x in " ".join(a.args).replace(",", " ").split()]
            if not ids:
                raise ValueError("which promise? give its #id")
            for i in ids:
                r = st.get(i)
                if not r:
                    print("⚠️ no promise #" + i)
                    continue
                st.set_status(i, status)
                print({"done": "✓ done", "dismissed": "✗ dropped", "open": "↺ reopened"}[status] + ": #" + i + " " + r["text"])
        elif a.cmd == "due":
            i, d = a.args[0].lstrip("#"), (a.args[1] if len(a.args) > 1 else "")
            d = "" if d.lower() in ("none", "-", "") else d
            if d and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", d):
                raise ValueError("due date must be YYYY-MM-DD")
            if not st.set_due(i, d):
                raise ValueError("no promise #" + i)
            print("#" + i + (" due " + d if d else " has no due date") + ".")
        elif a.cmd == "add":
            text = " ".join(a.args).strip()
            if not text:
                raise ValueError("what was promised?")
            if a.due and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", a.due):
                raise ValueError("due date must be YYYY-MM-DD")
            pid, name = resolve_person(a.to) if a.to else (None, "")
            key = hashlib.sha1((text + str(time.time())).encode()).hexdigest()[:16]
            new_id, _ = st.add(text=text, source_kind="manual", source_key=key, person_id=pid, person_name=name or None,
                               due=a.due, direction="they_owe" if a.theirs else "i_owe", source_date=today)
            print("Added #" + str(new_id) + ": " + text)
        else:
            raise ValueError("unknown command " + repr(a.cmd))
    except (ValueError, IndexError) as e:
        print("⚠️ " + str(e))
        return 1
    finally:
        st.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
