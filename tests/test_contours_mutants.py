# SPDX-License-Identifier: AGPL-3.0-only
"""Every guarantee of contours can fail: each mutant breaks one rule in a copy of graph-tools/contours.py,
contour_label.py, trip_detect.py or contour_parts.py, and the tests that hold that rule must then fail (docs/CIRCLES.md §16.1)."""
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
    # ---- graph-tools/contour_parts.py: the automatic parts (the owner, 2026-12-21)
    ('the never list is dropped', "contour_parts.py", '        out[n] = (tier, sorted(never))',
     '        out[n] = (tier, [])', 'test_contour_parts.py'),
    ('a fact left out of the answer counts as asked', "contour_parts.py", '            tier, never = checked.get(facts.shas[f], (None, None))',
     '            tier, never = checked.get(facts.shas[f], (1, []))', 'test_contour_parts.py'),
    ("the parts' budget is ignored", "contour_parts.py", 'spent + per_call * (len(pending) + 1) <= budget',
     'True', 'test_contour_parts.py'),
    ('an off-schema tier reads as general', "contour_parts.py", '        tier = tier if tier in L.TIERS and not isinstance(tier, bool) else L.TIERS[-1]',
     '        tier = tier if tier in L.TIERS and not isinstance(tier, bool) else L.TIERS[0]', 'test_contour_parts.py'),
    ('an off-schema never list reads as none', "contour_parts.py", '            isinstance(c, str) for c in never) else set(L.NEVER_IDS)',
     '            isinstance(c, str) for c in never) else set()', 'test_contour_parts.py'),
    ('a part he deleted comes back under a new id', "contour_parts.py",
     '        old = dict(self.work.db.execute("SELECT key, part FROM fact_part"))',
     '        old = {k: json.loads(r["contours"])[0][0] for (kind, k), r in rows.items() if r["by"] == AUTO}',
     'test_contour_parts.py'),
    ('a rerun makes new ids', "contour_parts.py", 'for i, c in votes[p].items() if 2 * c > had[p]),',
     'for i, c in votes[p].items() if False),', 'test_contour_parts.py'),
    ('a part is named again each run', "contour_parts.py",
     '            if self.model is None or (pid in named and named[pid].get("kind") in KIND_IDS) \\\n',
     '            if self.model is None \\\n', 'test_contour_parts.py'),
    ('a part is listed with no kind', "contour_parts.py", '                 if named.get(pid, {}).get("kind") in KIND_IDS]',
     '                 if pid in named]', 'test_contour_parts.py'),
    ('a part takes a kind off the registry', "contour_parts.py",
     '            if kind not in KIND_IDS:\n                continue', '            if not kind:\n                continue',
     'test_contour_parts.py'),
    ('a part named before kinds is renamed', "contour_parts.py",
     '            if pid in named:\n                named[pid] = {**named[pid], "kind": kind}\n                continue\n', '',
     'test_contour_parts.py'),
    ('a part he deleted takes facts', "contour_parts.py", '                target.append(defs.resolve(pid))',
     '                target.append(pid)', 'test_contour_parts.py'),
    ('his own labels are overwritten', "contour_parts.py", '            if cid is None or (r is not None and r["by"] != AUTO):',
     '            if cid is None:', 'test_contour_parts.py'),
    ('noise joins a part', "contour_parts.py", '        ok = sims[np.arange(len(best)), best] >= floor',
     '        ok = sims[np.arange(len(best)), best] >= -1.0', 'test_contour_parts.py'),
    ('unlike topics merge', "contour_parts.py", '        if not np.isfinite(score[i, j]) or score[i, j] < threshold:',
     '        if not np.isfinite(score[i, j]):', 'test_contour_parts.py'),
    ('a part grows past its share', "contour_parts.py", '        if sizes[i] + sizes[j] > cap:\n',
     '        if False:\n', 'test_contour_parts.py'),
    ('notes that are not mail are embedded', "contour_parts.py", '            if MAIL not in src.split("+"):\n                continue\n',
     '', 'test_contour_parts.py'),
    ('a unit is embedded again', "contour_parts.py", '        todo = [u for u in found if u[2] not in have][:UNITS_RUN]',
     '        todo = found[:UNITS_RUN]', 'test_contour_parts.py'),
    ('the questions go one fact a call', "contour_parts.py", '        batches = [todo[i:i + BATCH] for i in range(0, len(todo), BATCH)]',
     '        batches = [todo[i:i + 1] for i in range(len(todo))]', 'test_contour_parts.py'),
    # the subscription first, then DESK_LLM_API_KEY, only with CONTOUR_PARTS_KEY_FALLBACK=1 (the owner, 2026-12-22)
    ('the key is asked with the fallback off', "contour_parts.py", '        if not self.fallback:\n            raise Held(',
     '        if False:\n            raise Held(', 'test_contour_parts.py'),
    ('the key is read with the fallback off', "contour_parts.py",
     '    key = (env.get(KEY_NAME) or "").strip() if on else ""', '    key = (env.get(KEY_NAME) or "").strip()',
     'test_contour_parts.py'),
    ('a held subscription never reaches the key', "contour_parts.py",
     '            if why is None:\n                raise\n', '            if True:\n                raise\n',
     'test_contour_parts.py'),
    ('the key answers before the subscription', "contour_parts.py",
     '            got = self.sub.call(system, user, schema, max_tokens=max_tokens)',
     '            raise urllib.error.HTTPError("", 429, "", {}, None)', 'test_contour_parts.py'),
    ('any failure switches to the key', "contour_parts.py", '    return None\n\n\nclass Accounts:',
     '    return "failed"\n\n\nclass Accounts:', 'test_contour_parts.py'),
    ('the key spends past the dollars', "contour_parts.py", '        if self.usage.usd >= self.limit:',
     '        if False:', 'test_contour_parts.py'),
    ('a refused sorting loses the named parts', "contour_parts.py",
     '                        held = True\n                        self.notes.append(f"sorting waits: {e}")\n',
     '                        raise\n', 'test_contour_parts.py'),
    ('the parts wait for no AI_PROVIDER subscription', "contour_label.py",
     '    return "claude-subscription" if ai_too and ai == "claude-subscription" else "openai"',
     '    return "openai"', 'test_contour_parts.py'),
]


def run_copy(tmp_path, tests):
    shutil.copy(ROOT / "tests" / tests, tmp_path / tests)
    env = {**{k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")},     # not the gate's own files
           "PYTHONPATH": str(tmp_path), "PYTHONDONTWRITEBYTECODE": "1"}
    return subprocess.run([sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", "--rootdir",
                           str(tmp_path), "-c", os.devnull, str(tmp_path / tests)], cwd=tmp_path, env=env,
                          capture_output=True, text=True, timeout=300)


@pytest.mark.parametrize("tests", ["test_contours.py", "test_contour_label.py", "test_trip_detect.py",
                                   "test_circles_api.py", "test_contour_parts.py"])
def test_the_unbroken_copy_passes(tmp_path, tests):
    """The harness itself: the same copy without a mutant passes, so a failing mutant run means the mutant."""
    if tests == "test_contour_parts.py":
        pytest.importorskip("numpy")   # the Python 3.11 run has none (requirements-dev.in), and skips that file
    for f in ("contours.py", "contour_label.py", "circles_api.py", "rawindex.py", "trip_detect.py", "contour_parts.py"):
        shutil.copy(GT / f, tmp_path / f)
    r = run_copy(tmp_path, tests)
    assert r.returncode == 0, r.stdout[-2000:]


@pytest.mark.parametrize("what, file, text, repl, tests", MUTANTS, ids=[m[0] for m in MUTANTS])
def test_mutant_is_caught(tmp_path, what, file, text, repl, tests):
    if tests == "test_contour_parts.py":
        pytest.importorskip("numpy")   # the Python 3.11 run has none (requirements-dev.in), and skips that file
    for f in ("contours.py", "contour_label.py", "circles_api.py", "rawindex.py", "trip_detect.py", "contour_parts.py"):
        shutil.copy(GT / f, tmp_path / f)
    src = (tmp_path / file).read_text(encoding="utf-8")
    assert src.count(text) == 1, f"the mutant's text is in {file} once: {text!r}"
    (tmp_path / file).write_text(src.replace(text, repl), encoding="utf-8")
    r = run_copy(tmp_path, tests)
    assert r.returncode == 1 and " failed" in r.stdout, f"no test caught the mutant: {what}\n{r.stdout[-2000:]}"
