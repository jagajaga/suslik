# SPDX-License-Identifier: AGPL-3.0-only
"""A meeting's people from the owner's Telegram groups (app/groups.py) and matching to them (app/match.py)."""

from app import groups, match

FV = {"id": 100000900, "title": "Rust Reading Group", "members": [
    {"id": 100000001, "name": "Alex R", "username": "alex_rivera_example", "emails": []},
    {"id": 100000002, "name": "Том", "username": "tb_wave", "emails": []},
    {"id": 100000003, "name": "Сэм Окафор", "username": "sam_okafor_example", "emails": ["skyfrog@example.com"]},
    {"id": 100000004, "name": "Иван Новак", "username": "QuietMatrix", "emails": ["quietmatrix@example.org"]},
    {"id": 100000005, "name": "Иван Курсы", "username": "IvanPetrov", "emails": []},
    {"id": 100000006, "name": "Прия Наир", "username": "pnair", "emails": []},
]}
OTHER = {"id": 1, "title": "Family", "members": [{"id": 2, "name": "Мама", "username": "", "emails": []}]}
ATTENDEES = [
    {"name": "Skyfrog", "email": "skyfrog@example.com"},
    {"name": "Quietmatrix", "email": "quietmatrix@example.org"},
    {"name": "Ivan Petrov", "email": "ivan.petrov@example.com"},
    {"name": "Priya Nair", "email": "priya@example.com"},
    {"name": "Tom Becker", "email": "tom@example.org"},
]
OWNER = {"alex", "alex r", "alex_rivera_example"}


def test_the_meetings_group_by_title_with_evidence_ties():
    d = groups.directory([FV, OTHER], "Rust Reading Group — созвон", ATTENDEES, OWNER)
    assert d.groups == ["Rust Reading Group"]
    by = {m.name: m for m in d.members}
    assert "Alex R" not in by and "Мама" not in by
    assert by["Сэм Окафор"].invitee == "Skyfrog"            # the email he posted
    assert by["Иван Новак"].invitee == "Quietmatrix"                 # the email he posted, not his username
    assert "posted quietmatrix@example.org" in by["Иван Новак"].why
    assert by["Иван Курсы"].invitee == "Ivan Petrov"                # the surname in @IvanPetrov
    assert by["Прия Наир"].invitee == "Priya Nair"                   # the same name in Cyrillic
    assert by["Том"].invitee == ""                                    # a first name alone is no evidence


def test_a_group_counts_with_two_invitees_even_without_its_name():
    assert groups.directory([FV], "Weekly call", ATTENDEES, OWNER).groups == ["Rust Reading Group"]
    assert groups.directory([FV], "Weekly call", ATTENDEES[:1], OWNER).groups == []


def test_a_large_group_is_not_a_directory():
    big = {"id": 9, "title": "Rust Reading Group", "members": [{"id": i, "name": f"P{i}", "username": "", "emails": []} for i in range(100)]}
    assert groups.directory([big], "Rust Reading Group", ATTENDEES, OWNER).groups == []


REG = {100000005: ("p_ip", "Иван Петров Курсы", ["Иван"], []),
       100000002: ("p_tom", "Том", ["Том", "Tom Becker", "tb_wave"], []),
       100000004: ("p_nov", "Иван Новак", ["Иван"], ["i.novak@example.com"])}


def test_the_telegram_name_shows_and_the_registry_person_is_attached():
    d = groups.with_registry(groups.directory([FV], "Rust Reading Group", ATTENDEES, OWNER), REG.get, ATTENDEES)
    m = next(m for m in d.members if m.id == 100000005)
    assert (m.person_id, m.label) == ("p_ip", "Иван Курсы")


def test_the_registry_ties_invitees_by_name_or_email_only_when_one_member_fits():
    d = groups.with_registry(groups.directory([FV], "Rust Reading Group", ATTENDEES, OWNER), REG.get,
                             ATTENDEES + [{"name": "Ivan", "email": ""}, {"name": "Novak I.", "email": "i.novak@example.com"}])
    by = {m.id: m for m in d.members}
    assert by[100000002].invitee == "Tom Becker" and "registry knows them" in by[100000002].why
    assert by[100000004].invitee == "Quietmatrix"           # tied by the group already: the registry does not move it
    assert not any(m.invitee == "Ivan" for m in d.members)  # two members go by Иван: no tie


def test_matches_take_the_members_name_person_and_contact():
    d = groups.with_registry(groups.directory([FV], "Rust Reading Group", ATTENDEES, OWNER),
                             lambda tg: ("p_nov", "Иван Новак", [], []) if tg == 100000004 else None)
    user = match.request([{"speaker": 9, "name": "Ваня Новак", "role": "", "evidence": "«Новак»"}], {9}, [a["name"] for a in ATTENDEES],
                         [], "Alex", OWNER, d.members)
    assert "Иван Новак [Telegram: Иван Новак, @QuietMatrix; calendar invitee \"Quietmatrix\"" in user
    raw = {"matches": [
        {"speaker": 9, "name": "Иван Новак", "invitee": "Quietmatrix", "confidence": 0.9, "evidence": "«Новак»"},
        {"speaker": 7, "name": "Skyfrog", "invitee": "Skyfrog", "confidence": 0.8, "evidence": "«Окафор был первый»"},
        {"speaker": 5, "name": "Иван Новак", "invitee": "", "confidence": 0.8, "evidence": "«Ваня»"},
    ]}
    out = match.clean(raw, {5, 7, 9}, [a["name"] for a in ATTENDEES], OWNER, d.members)
    assert out[9]["name"] == "Иван Новак" and out[9]["person_id"] == "p_nov" and out[9]["invitee"]
    assert out[9]["telegram"] == {"id": 100000004, "name": "Иван Новак", "username": "QuietMatrix"}
    assert out[7]["name"] == "Сэм Окафор" and out[7]["calendar"]["invitee"] == "Skyfrog"   # the invitee's member
    assert 5 not in out                                     # the same person again: half of 0.8, not shown
    assert "_key" not in out[9]
