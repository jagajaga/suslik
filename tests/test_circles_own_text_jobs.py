# SPDX-License-Identifier: AGPL-3.0-only
"""scripts/circles-jobs.sh dirty (docs/CIRCLES.md §7.4, §7.6), run as the scheduler runs it, with a stand-in for
scripts/stack that writes down which job it was asked for; desk-core and draft-check are the real ones. Invented
texts only."""
import os
import shutil
import subprocess

import pytest

import draftcheck as DC
from frontdesk_core_kit import Kit
from test_frontdesk_core import ready_ask

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STACK = '''#!/bin/sh
case "$1" in
  ps) echo 0123abcd ;;
  run) for j; do case "$j" in desk-export|draft-check) echo "$j" >> "%s" ;; esac; done ;;
esac
'''
NEWER = 'if [ "$f" -nt "$out" ] || [ "$f" -ot "$out" ]; then'


class Rig:
    """A copy of the script beside what it reads. The stand-in is the only scripts/stack here, so no test reaches
    Docker."""

    def __init__(self, tmp, broken=None):
        self.kit = Kit(tmp)
        self.root = tmp / "checkout"
        for rel in ("scripts/circles-jobs.sh", "config/instance_settings.sh", "config/instance_settings.py",
                    "frontdesk/dirty.py", "frontdesk/job_status.py"):
            (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(os.path.join(ROOT, rel), self.root / rel)
        self.started = tmp / "started"
        (self.root / "scripts" / "stack").write_text(STACK % self.started)
        (self.root / "scripts" / "stack").chmod(0o755)
        script = self.root / "scripts" / "circles-jobs.sh"
        text = script.read_text()
        assert text.count(NEWER) == 1
        script.write_text(text.replace(NEWER, broken) if broken else text)

    def minute(self):
        """One run of the script: whether it started draft-check."""
        self.started.unlink(missing_ok=True)
        env = {"HOME": str(self.root), "MODULES": "circles", "DATA_DIR": os.path.dirname(self.kit.dir), "PATH": "/usr/bin:/bin"}
        subprocess.run(["bash", str(self.root / "scripts" / "circles-jobs.sh"), "dirty"], env=env, check=True,
                       timeout=60)
        jobs = self.started.read_text().split() if self.started.exists() else []
        assert set(jobs) <= {"desk-export", "draft-check"} and jobs.count("draft-check") <= 1, jobs
        return "draft-check" in jobs


def own_texts(rig):
    """What the script did at each step: an own text waits, is checked, is edited and is checked again."""
    kit = rig.kit
    a = ready_ask(kit)
    kit.draft_check_ready()
    kit.draft_check()                       # its look at the accepted heads, which the script starts by itself
    seen = {"no text": rig.minute()}
    kit.ask_check(a, "Sorry, I am busy that day.")
    seen["a text"] = rig.minute()
    kit.draft_check()
    seen["its verdict, not collected yet"] = rig.minute()
    assert kit.check_state(a) == ("done", "proceed")
    seen["collected"] = rig.minute()
    kit.clock.t += 60_000
    kit.ask_check(a, "Sorry, that day does not work.")
    seen["an edited text"] = rig.minute()
    kit.draft_check()
    seen["the edited text's verdict"] = rig.minute()
    assert kit.check_state(a) == ("done", "proceed")
    return seen


WANT = {"no text": False, "a text": True, "its verdict, not collected yet": False, "collected": False,
        "an edited text": True, "the edited text's verdict": False}


def test_a_run_starts_for_each_own_text_and_only_while_it_has_no_verdict(tmp_path):
    assert own_texts(Rig(tmp_path)) == WANT


@pytest.mark.parametrize("broken", [
    'if [ ! -e "$out" ]; then',                      # an ask's second text starts nothing (the fault this replaced)
    "if true; then",                                 # a run every minute until desk-core has collected the verdict
], ids=["one verdict per ask", "a run every minute"])
def test_the_rule_can_fail(tmp_path, broken):
    assert own_texts(Rig(tmp_path, broken)) != WANT


def test_a_run_starts_for_a_text_sent_while_the_last_run_was_writing(tmp_path, monkeypatch):
    """The verdict's file is written after the second text's, yet answers the first: the script goes by the request a
    verdict answers, not by which file was written last."""
    rig = Rig(tmp_path)
    kit, real = rig.kit, DC.verdict
    a = ready_ask(kit)
    kit.draft_check_ready()
    kit.ask_check(a, "Sorry, I am busy that day.")

    def meanwhile(*args, **kw):
        kit.ask_check(a, "Sorry, that day does not work.")
        return real(*args, **kw)

    monkeypatch.setattr(DC, "verdict", meanwhile)
    assert kit.draft_check()["checked"] == 1
    monkeypatch.undo()
    assert rig.minute()
    assert kit.draft_check()["checked"] == 1 and kit.check_state(a) == ("done", "proceed")
