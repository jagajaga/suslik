# SPDX-License-Identifier: AGPL-3.0-only
"""Every guarantee of contours can fail: each mutant breaks one rule in a copy of graph-tools/contours.py,
contour_label.py or trip_detect.py, and the tests that hold that rule must then fail (docs/CIRCLES.md §16.1)."""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
GT = ROOT / "graph-tools"

# (what breaks, file, text, replacement, the test file that must fail)
MUTANTS = [
    ("unsure items count as sorted", "contours.py", "        if unsure:\n            why.append(UNSURE)\n", "", "test_contours.py"),
    ("a deleted contour beside others is ignored", "contours.py",
     "            if c is None or live is None:\n                why.append(DELETED)\n                continue",
     "            if c is None or live is None:\n                continue", "test_contours.py"),
    ("an old description still counts", "contours.py",
     "            if int(row.contour_v.get(cid, -1)) != c.version:\n                why.append(STALE)\n", "", "test_contours.py"),
    ("an added contour queues nothing", "contours.py", "        if row.known_seq < newest:\n            why.append(STALE)\n",
     "", "test_contours.py"),
    ("an unconfirmed floor is fine", "contours.py", "    if not confirmed:\n        why.append(NO_FLOOR)\n", "",
     "test_contours.py"),
    ("never_out releases", "contours.py", "not eff.mentions_others and not eff.never_out and",
     "not eff.mentions_others and", "test_contours.py"),
    ("someone else's facts release", "contours.py", "(not eff.unsorted and not eff.mentions_others and",
     "(not eff.unsorted and", "test_contours.py"),
    ("the owner's labels drop the floor", "contours.py", "    out, unsure, by = set(floor), [], \"floor\"",
     "    out, unsure, by = (set() if chosen is not None else set(floor)), [], \"floor\"", "test_contours.py"),
    ("the owner's labels clear names-someone-else", "contours.py",
     "tuple(dict.fromkeys(why)), bool(row.mentions_others), never, by,",
     "tuple(dict.fromkeys(why)), bool(row.mentions_others) and chosen is None, never, by,", "test_contours.py"),
    ("a fact ignores its conversations", "contours.py",
     "    return join(mine, *(own(episodes.get(u), defs) for u in row.episodes))", "    return mine", "test_contours.py"),
    ("a floor with a deleted contour stays confirmed", "contours.py",
     "            if live is None:\n                return False, frozenset()", "            if live is None:\n                continue",
     "test_contours.py"),
    ("a quote of a fact about someone else", "contours.py",
     "    if eff.mentions_others:\n        return False, \"mentions_others\"\n", "", "test_contours.py"),
    ("many items in one call", "contour_label.py", 'f"<item>\\n{part}\\n</item>"', 'f"<item>\\n{part}\\n</item>" * 2',
     "test_contour_label.py"),
    ("a source without a floor is sent", "contour_label.py", "todo = [i for i in items if defs.floor(i.source)[0]]",
     "todo = list(items)", "test_contour_label.py"),
    ("the budget is ignored", "contour_label.py",
     "spent + estimate_one(None, self.model) * (len(pending) + 1) <= budget", "True", "test_contour_label.py"),
    ("a missing flag reads as no one else", "contour_label.py", 'return [[k, round(v, 3)] for k, v in sorted(best.items())], mo is not False, sd is not False',
     'return [[k, round(v, 3)] for k, v in sorted(best.items())], bool(mo), bool(sd)', "test_contour_label.py"),
    ("the graph never flags someone else", "contour_label.py", "    if not owner:\n        return True\n", "    if not owner:\n        return False\n",
     "test_contour_label.py"),
    # ---- graph-tools/trip_detect.py: found trips (the owner's decisions of 2026-12-19; review of #247)
    ("a found trip names no source", "trip_detect.py",
     '    return [name for name, items in (("calendar", t["events"]), ("notes", t["facts"])) if items]',
     "    return []", "test_trip_detect.py"),
    ("a found trip names both sources whatever it rests on", "trip_detect.py",
     '    return [name for name, items in (("calendar", t["events"]), ("notes", t["facts"])) if items]',
     '    return ["calendar", "notes"]', "test_trip_detect.py"),
    ("someone else's event is read", "trip_detect.py",
     '"own": (e.get("organizer_me") is True or e.get("creator_me") is True)\n', '"own": (True)\n',
     "test_trip_detect.py"),
    ("someone else's event is read by the calendar's self flag", "trip_detect.py",
     '"own": (e.get("organizer_me") is True or e.get("creator_me") is True)\n',
     '"own": (e.get("organizer_self") is True)\n', "test_trip_detect.py"),
    ("an event from mail is read", "trip_detect.py", '                    and e.get("event_type") != "fromGmail",',
     "                    ,", "test_trip_detect.py"),
    ("a declined event is read", "trip_detect.py", 'or "declined" in (e.get("self_response"), e.get("my_response")):',
     "or False:", "test_trip_detect.py"),
    ("an event he declined on someone else's copy is read", "trip_detect.py",
     'or "declined" in (e.get("self_response"), e.get("my_response")):', 'or "declined" in (e.get("self_response"),):',
     "test_trip_detect.py"),
    ("an event without a label is shown", "trip_detect.py", 'if e["own"] and shown(elabs.get(e["id"]))][:MAX_EVENTS]',
     'if e["own"]][:MAX_EVENTS]', "test_trip_detect.py"),
    ("an event's label is read as a fact's", "trip_detect.py", 'for e in cal], self.circles, "event")',
     'for e in cal], self.circles)', "test_trip_detect.py"),
    ("a hidden event on its days holds nothing", "trip_detect.py",
     ' + \\\n            [(e["from"], e["to"]) for e in cal if not shown(elabs.get(e["id"]))]', "",
     "test_trip_detect.py"),
    ("a hidden fact is shown", "trip_detect.py", 'facts = [f for f in every if shown(effs.get(f["key"]))]',
     "facts = list(every)", "test_trip_detect.py"),
    ("a never_out fact is shown", "trip_detect.py", "not eff.mentions_others and not eff.never_out", "not eff.mentions_others",
     "test_trip_detect.py"),
    ("someone else's fact is shown", "trip_detect.py", "not eff.unsorted and not eff.mentions_others and",
     "not eff.unsorted and", "test_trip_detect.py"),
    ("an unsorted fact is shown", "trip_detect.py", "eff is not None and not eff.unsorted and", "eff is not None and", "test_trip_detect.py"),
    ("a hidden item on its days holds nothing", "trip_detect.py", " or any(x <= b and y >= a for x, y in hidden)", "",
     "test_trip_detect.py"),
    ("a hidden item on its first day holds nothing", "trip_detect.py", "any(x <= b and y >= a for x, y in hidden)",
     "any(x <= b and y > a for x, y in hidden)", "test_trip_detect.py"),
    ("a hidden item on its last day holds nothing", "trip_detect.py", "any(x <= b and y >= a for x, y in hidden)",
     "any(x < b and y >= a for x, y in hidden)", "test_trip_detect.py"),
    ("every day asks again", "trip_detect.py", "json.dumps([PROMPT, items])", "json.dumps([today.isoformat(), items])", "test_trip_detect.py"),
    ("a trip over since is listed", "trip_detect.py", "            if b < today:\n                continue",
     "            if False:\n                continue", "test_trip_detect.py"),
    ("an item can write a tag", "trip_detect.py", '.replace("<", "\\\\u003c")', "", "test_trip_detect.py"),
    ("an item is text, not JSON", "trip_detect.py", 'json.dumps(i, ensure_ascii=False)', "str(i)", "test_trip_detect.py"),
    ("any city goes", "trip_detect.py", '"city": city if city_ok(city) else None,', '"city": city or None,', "test_trip_detect.py"),
    ("a city of many words goes", "trip_detect.py", "and len(city.split()) <= CITY_WORDS \\", "and True \\", "test_trip_detect.py"),
    ("a long city goes", "trip_detect.py", "isinstance(city, str) and len(city) <= CITY_CHARS and",
     "isinstance(city, str) and", "test_trip_detect.py"),
    ("a city with digits or commas goes", "trip_detect.py", "        and CITY.fullmatch(city) is not None",
     "        and bool(city)", "test_trip_detect.py"),
    ("a trip past the window", "trip_detect.py", "today <= b and a <= last and a <= b", "today <= b and a <= b", "test_trip_detect.py"),
    ("a trip that cites what it was not given", "trip_detect.py", "len(ev) + len(fa) == cited", "True", "test_trip_detect.py"),
    ("a trip of any length", "trip_detect.py", "(b - a).days <= FOUND_MAX_DAYS", "True", "test_trip_detect.py"),
    ("a trip's facts lend it no contours", "trip_detect.py", 'set().union(*(effs[k].contours for k in t["facts"]',
     'set().union(*(() for k in t["facts"]', "test_trip_detect.py"),
    ("a fact labelled before the tier was asked is not labelled again", "contours.py",
     '    if row.kind == "edge" and (row.tier is None or row.never is None):\n        return True', "",
     "test_contour_label.py"),
    ("a missing tier reads as the least detailed", "contour_label.py",
     "    tier = tier if tier in TIERS and not isinstance(tier, bool) else TIERS[-1]",
     "    tier = tier if tier in TIERS and not isinstance(tier, bool) else TIERS[0]", "test_contour_label.py"),
    ("a missing never list reads as none", "contour_label.py",
     "        isinstance(c, str) for c in never) else sorted(NEVER_IDS)",
     "        isinstance(c, str) for c in never) else []", "test_contour_label.py"),
    ("a long item keeps its last part's tier", "contour_label.py",
     "max(tier, t), never | set(nv)", "t, never | set(nv)", "test_contour_label.py"),
    # each part's suggested kind, from its name and description alone (contour_label.py), for the proposed circles
    ("a part's kind is asked again every pass", "contour_label.py",
     '        return [c for c in defs.live() if (have.get(c.id) or {}).get("for") != kind_key(c)]',
     "        return list(defs.live())", "test_contour_label.py"),
    ("a new part is never given a kind", "contour_label.py",
     '        return [c for c in defs.live() if (have.get(c.id) or {}).get("for") != kind_key(c)]',
     '        return [c for c in defs.live() if c.id in have and have[c.id].get("for") != kind_key(c)]',
     "test_contour_label.py"),
    ("the kinds call carries the owner's name", "contour_label.py", "self.model.call(KINDS_PROMPT, ",
     "self.model.call(KINDS_PROMPT + self.owner, ", "test_contour_label.py"),
    ("the kinds call carries more than the parts", "contour_label.py", 'f"<parts>\\n{text}\\n</parts>"',
     'f"<parts>\\n{text}\\n</parts>" + str(self.sources)', "test_contour_label.py"),
    ("a part's description goes out whole", "contour_label.py",
     'd = " ".join(c.description.split())[:DESCRIPTION_CHARS]', 'd = " ".join(c.description.split())',
     "test_contour_label.py"),
    ("a refused kinds call marks every part as of no kind", "contour_label.py",
     '                log(f"kind suggestions failed: {e!r}")\n                break',
     '                answer = {x: "none" for x in ids}', "test_contour_label.py"),
    ("the kinds ignore the day's budget", "contour_label.py",
     "            if self.work.spent_today() + self.model.usage.usd >= self.day_usd:", "            if False:",
     "test_contour_label.py"),
    ("a renamed part keeps the kind guessed from its old name", "contour_label.py",
     ' if x.get("for") == live[cid]}})', "}})", "test_contour_label.py"),
    # the people a part's facts name, for the circles Suslik proposes (circles_api.py)
    ("part people come from facts only unsure of the part", "circles_api.py",
     "            if eff is not None and not eff.unsorted:", "            if eff is not None:", "test_circles_api.py"),
    ("part people keep the owner", "circles_api.py",
     "            if p is not None and not p.owner and (owner is None or p.id != owner.id):",
     "            if p is not None:", "test_circles_api.py"),
    ("part people keep a merged id apart", "circles_api.py", "                out[pid] = p.id",
     "                out[pid] = pid", "test_circles_api.py"),
    ("part people answer for a part that is not his", "circles_api.py",
     "isinstance(c, str) and defs.resolve(c) == c}", "isinstance(c, str)}", "test_circles_api.py"),
]


def run_copy(tmp_path, tests):
    shutil.copy(ROOT / "tests" / tests, tmp_path / tests)
    env = {**{k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")},     # not the gate's own files
           "PYTHONPATH": str(tmp_path), "PYTHONDONTWRITEBYTECODE": "1"}
    return subprocess.run([sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", "--rootdir",
                           str(tmp_path), "-c", os.devnull, str(tmp_path / tests)], cwd=tmp_path, env=env,
                          capture_output=True, text=True, timeout=300)


@pytest.mark.parametrize("tests", ["test_contours.py", "test_contour_label.py", "test_trip_detect.py",
                                   "test_circles_api.py"])
def test_the_unbroken_copy_passes(tmp_path, tests):
    """The harness itself: the same copy without a mutant passes, so a failing mutant run means the mutant."""
    for f in ("contours.py", "contour_label.py", "circles_api.py", "rawindex.py", "trip_detect.py"):
        shutil.copy(GT / f, tmp_path / f)
    r = run_copy(tmp_path, tests)
    assert r.returncode == 0, r.stdout[-2000:]


@pytest.mark.parametrize("what, file, text, repl, tests", MUTANTS, ids=[m[0] for m in MUTANTS])
def test_mutant_is_caught(tmp_path, what, file, text, repl, tests):
    for f in ("contours.py", "contour_label.py", "circles_api.py", "rawindex.py", "trip_detect.py"):
        shutil.copy(GT / f, tmp_path / f)
    src = (tmp_path / file).read_text(encoding="utf-8")
    assert src.count(text) == 1, f"the mutant's text is in {file} once: {text!r}"
    (tmp_path / file).write_text(src.replace(text, repl), encoding="utf-8")
    r = run_copy(tmp_path, tests)
    assert r.returncode == 1 and " failed" in r.stdout, f"no test caught the mutant: {what}\n{r.stdout[-2000:]}"
