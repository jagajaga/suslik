# SPDX-License-Identifier: AGPL-3.0-only
"""graph-tools/identity.py: one canonical_id per real thing across namespaces (invented names)."""
import identity as I


def key(name):
    return " ".join(sorted(name.casefold().split()))


PEOPLE = I.People(
    owner_pid="p_owner", owner_keys={"ada sample"}, owner_words={"ada", "sample"},
    person_keys={"bob stone", "lin march"}, person_words={"bob", "lin"},
    partner_words={"tg_bob": {"bob", "stone"}, "tg_lin": {"lin", "march", "ada"}})


def ents(*rows):
    return [{"uuid": f"u{i}", "g": g, "name": n, "pid": pid, "cid": cid} for i, (g, n, pid, cid) in enumerate(rows)]


def changes(rows):
    return dict(I.plan(rows, PEOPLE, key))


def test_the_owner_is_one_id_whatever_the_namespace():
    rows = ents(("tg_bob", "Ada Sample", None, None), ("gmail_x", "Sample Ada", None, None),
                ("tg_z", "Someone", "p_owner", None), ("tg_bob", "Ada", None, None))
    assert set(changes(rows).values()) == {"owner"} and len(changes(rows)) == 4


def test_a_bare_first_name_is_the_owner_only_in_a_one_to_one_chat_whose_partner_does_not_share_it():
    rows = ents(("tg_lin", "Ada", None, None),          # Lin's chat, and Lin is also called Ada: not the owner
                ("tgchat_group", "Ada", None, None))    # a group: anyone could be Ada
    assert changes(rows) == {}


def test_registry_people_keep_their_person_id():
    rows = ents(("tg_bob", "Bob", "p_bob", None), ("gmail_b", "Bob Stone", "p_bob", None))
    assert changes(rows) == {"u0": "person:p_bob", "u1": "person:p_bob"}


def test_a_place_in_several_namespaces_is_one_id_but_a_given_name_is_not():
    rows = ents(("tg_a", "Varmond", None, None), ("wa_b", "varmond", None, None), ("tg_c", "Kelmar", None, None),
                ("tg_a", "Bob", None, None), ("wa_b", "Bob", None, None),             # someone's given name
                ("tg_a", "Bob Stone", None, None), ("wa_b", "Bob Stone", None, None))  # a person's full name
    got = changes(rows)
    assert got == {"u0": "name:varmond", "u1": "name:varmond"}            # Kelmar is in one namespace only


def test_it_is_idempotent_and_clears_a_stale_id():
    rows = ents(("tg_a", "Varmond", None, "name:varmond"), ("wa_b", "Varmond", None, "name:varmond"),
                ("tg_c", "Gone", None, "name:gone"))
    assert changes(rows) == {"u2": None}


def test_summary_counts():
    rows = ents(("tg_a", "Varmond", None, None), ("wa_b", "Varmond", None, None), ("tg_bob", "Ada Sample", None, None))
    s = I.summary(rows, I.plan(rows, PEOPLE, key))
    assert (s["owner"], s["name"], s["name_ids"], s["changed"]) == (1, 2, 1, 3)
