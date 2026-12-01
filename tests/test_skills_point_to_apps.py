# SPDX-License-Identifier: AGPL-3.0-only
"""The owner's rule: an access, key, sign-in or setting the user can give is given in the Suslik app, so nothing the
assistant reads or says sends the user to the server's web panel. Its skills and tools name the app's page (and its
suslik:// link) instead."""
import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SKILLS = os.path.join(ROOT, "openclaw", "skills")
SERVER_ONLY = re.compile(r"secrets panel|/secure/secrets|in the panel|panel link", re.IGNORECASE)


def _files():
    for base, _, names in os.walk(SKILLS):
        for name in names:
            if name.endswith((".md", ".py")):
                yield os.path.join(base, name)


def test_no_skill_sends_the_user_to_the_servers_panel():
    found = []
    for path in _files():
        with open(path, encoding="utf-8") as f:
            for n, line in enumerate(f, 1):
                if SERVER_ONLY.search(line):
                    found.append(f"{os.path.relpath(path, ROOT)}:{n}: {line.strip()[:120]}")
    assert not found, "name the Suslik app's page instead:\n" + "\n".join(found)


def test_the_google_skills_link_the_apps_pages():
    for rel in ("gmail/SKILL.md", "google-actions/SKILL.md"):
        with open(os.path.join(SKILLS, rel), encoding="utf-8") as f:
            text = " ".join(f.read().split())
        assert "suslik://settings/google-setup" in text and "Settings ▸ Connections ▸ Google" in text, rel
    with open(os.path.join(SKILLS, "google-actions", "SKILL.md"), encoding="utf-8") as f:
        assert "suslik://settings/ext-google-drive" in f.read()


def test_a_missing_drive_access_is_answered_with_a_card_that_opens_the_app_page():
    """The google-actions skill's card for the refusal: buttons, a link button to the app page, and an answer."""
    import json
    with open(os.path.join(SKILLS, "google-actions", "SKILL.md"), encoding="utf-8") as f:
        text = f.read()
    card = json.loads(re.search(r"```json\n(.*?)```", text, re.S).group(1))
    assert card["kind"] == "buttons"
    links = [o for o in card["options"] if o.get("url")]
    assert [o["url"] for o in links] == ["suslik://settings/ext-google-drive"]
    assert any(not o.get("url") for o in card["options"]), "a card can't be only links (suslik/src/cards.js)"
    with open(os.path.join(SKILLS, "google-actions", "gactions.py"), encoding="utf-8") as f:
        assert "suslik://settings/ext-google-drive" in f.read(), "the refusal itself names the page"
