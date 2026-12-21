# SPDX-License-Identifier: AGPL-3.0-only
"""Every guard of the upcoming export's roles and addresses can fail: each mutant breaks one in a copy of
scripts/calendar-export.py, and tests/test_calendar_export_roles.py, run against that copy
(CALENDAR_EXPORT_UNDER_TEST), must fail on an assertion."""
import os
import subprocess
import sys

import pytest

from mutant_scope import wanted

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "scripts", "calendar-export.py")
TESTS = "tests/test_calendar_export_roles.py"

MUTANTS = [
    ("no send-as alias is his",
     "    out.update(a for _, tok, _ in listed for a in send_as(tok))\n", ""),
    ("his addresses keep their case",
     "    return frozenset(a.casefold() for a in out)", "    return frozenset(out)"),
    ("his addresses from the first account only",
     "    mine = his_addresses(listed) if upcoming_days else frozenset()",
     "    mine = his_addresses(listed[:1]) if upcoming_days else frozenset()"),
    ("the upcoming records do not look for him by address",
     "upcoming += [upcoming_record(label, name, e, mine) for e in up]",
     "upcoming += [upcoming_record(label, name, e) for e in up]"),
    ("his answer is the self attendee's",
     "    his = next((a for a in ev.get(\"attendees\", []) if not a.get(\"resource\")\n"
     "                and str(a.get(\"email\") or \"\").casefold() in mine), {})",
     "    his = next((a for a in ev.get(\"attendees\", []) if not a.get(\"resource\")\n"
     "                and a.get(\"self\")), {})"),
    ("a room under his address is his answer",
     "if not a.get(\"resource\")\n                and str(", "if True\n                and str("),
    ("he never organised anything",
     "\"organizer_me\": str((ev.get(\"organizer\") or {}).get(\"email\") or \"\").casefold() in mine",
     "\"organizer_me\": False"),
    ("the creator's address is not read",
     "\"creator_me\": str((ev.get(\"creator\") or {}).get(\"email\") or \"\").casefold() in mine",
     "\"creator_me\": str((ev.get(\"organizer\") or {}).get(\"email\") or \"\").casefold() in mine"),
    ("no calendar's role is exported",
     "                roles.append(calendar_role(label, name, cal))\n", ""),
    ("a role is named by the calendar's id",
     "return {\"account\": account, \"calendar\": name,", "return {\"account\": account, \"calendar\": cal.get(\"id\"),"),
    ("a role has no access role",
     "\"calendar\": name, \"access_role\": cal.get(\"accessRole\", \"\"),", "\"calendar\": name, \"access_role\": \"\","),
    ("no calendar is primary",
     "\"primary\": cal.get(\"primary\") is True,", "\"primary\": False,"),
    ("a role has no data owner",
     "is True, \"data_owner\": cal.get(\"dataOwner\") or \"\"}", "is True, \"data_owner\": \"\"}"),
    ("no account's address is written",
     "\"addresses\": addresses,", "\"addresses\": {},"),
    ("an alias counts as the account's own address",
     "    addresses.update({label: c[\"id\"] for label, _, cals in listed for c in cals if c.get(\"primary\") is True",
     "    addresses.update({label: sorted(his_addresses(listed))[0] for label, _, cals in listed for c in cals\n"
     "                      if c.get(\"primary\") is True"),
    ("a refused Gmail stops the export",
     "    except (RuntimeError, OSError, ValueError):\n        return []",
     "    except (OSError, ValueError):\n        return []"),
    ("Gmail's entries are taken unchecked",
     "for a in got.get(\"sendAs\") or [] if isinstance(a, dict) and a.get(\"sendAsEmail\")]",
     "for a in got.get(\"sendAs\") or [] if a]"),
]


def test_each_mutant_text_is_in_the_script_once():
    text = open(SCRIPT, encoding="utf-8").read()
    assert [name for name, old, _ in MUTANTS if text.count(old) != 1] == []


@pytest.mark.parametrize("name,old,new", MUTANTS, ids=[m[0] for m in MUTANTS])
def test_each_guard_can_fail(tmp_path, name, old, new):
    if not wanted(__file__, "scripts/calendar-export.py", tests=[TESTS]):
        pytest.skip("the change cannot reach this mutant")
    text = open(SCRIPT, encoding="utf-8").read()
    assert text.count(old) == 1, name
    copy = tmp_path / "calendar-export.py"
    copy.write_text(text.replace(old, new, 1), encoding="utf-8")
    # not CI's PYTEST_ADDOPTS, which names the mutant files themselves: the copy runs the roles tests alone
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    env.update(CALENDAR_EXPORT_UNDER_TEST=str(copy), SUSLIK_MUTANT_SCOPE="")
    run = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                          os.path.join(ROOT, TESTS)], cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
    out = run.stdout + run.stderr
    assert run.returncode == 1 and "AssertionError" in out and " error" not in out.splitlines()[-1], \
        f"mutant survived or broke the run ({name}):\n{out[-3000:]}"
