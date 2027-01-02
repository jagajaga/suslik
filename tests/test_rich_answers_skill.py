# SPDX-License-Identifier: AGPL-3.0-only
"""How the bot draws inside an answer (openclaw/skills/rich-answers). The suslik-cards plugin gives it to the turns an app
shows (suslik/test/drawings.test.js); these are the parts that must stay in the text, and that OpenClaw never lists it."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKILLS = ROOT / "openclaw" / "skills"
TEXT = (SKILLS / "rich-answers" / "SKILL.md").read_text(encoding="utf-8")
WIDGETS = " ".join((SKILLS / "suslik-widgets-rules" / "SKILL.md").read_text(encoding="utf-8").split())
PLUGIN = (ROOT / "suslik" / "openclaw-plugin" / "suslik-cards" / "index.js").read_text(encoding="utf-8")
HEAD, BODY = re.match(r"---\n(.*?)\n---\n(.*)", TEXT, re.S).groups()


def test_openclaw_never_lists_it():
    """A listed skill is read in every chat; Telegram and mail would show the code."""
    for line in ("name: rich-answers", "user-invocable: false", "disable-model-invocation: true"):
        assert line in HEAD.splitlines(), line


def test_it_stays_short_and_prescribes_no_form():
    """It is in the instructions of every app turn, and a list of forms is what the bot would then draw."""
    assert len(BODY) < 2600
    assert "```" not in BODY and "Nothing is prescribed" in BODY


def test_what_went_wrong_in_real_answers_is_ruled_out():
    for rule in ("one number or one fact gets a sentence and no view", "say in the view that they are schematic",
                 "Don't repeat in the text what the view already says", "leaves 8 units free on each side",
                 "Only true numbers", "his calendar, his trips, his people"):
        assert rule in BODY, rule


def test_a_picture_is_a_view_and_a_widget_is_for_what_he_works_with():
    """The widget rules and the tool name the section by its heading: where it is missing, a chart stays a widget."""
    title = re.search(r"^# (.+)$", BODY, re.M).group(1)
    assert f'"{title}"' in WIDGETS and f'"{title}"' in PLUGIN
    always, looks = WIDGETS.split("**Always use it**")[1].split("**A diagram or chart he only looks at**")
    assert "also where another rule says that what is visual is a widget" in BODY   # an owner's own AGENTS.md may say so
    assert "diagram" not in always and "Without that section, make it a widget" in looks
