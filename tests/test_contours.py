# SPDX-License-Identifier: AGPL-3.0-only
"""graph-tools/contours.py: what an item's labels add up to (docs/CIRCLES.md §5, §16.1). Invented contours only.

The guarantees phase 1 must keep, as tests: strictest wins; unsorted, "names someone else", never_out and a deleted
contour release nothing under any policy; adding a label or removing an allowed contour never releases more; the owner's
own labels never go below a floor and never clear "names someone else"; a delete never weakens an item."""
import itertools
import random

import contours as C

IDS = ["ct_aaaaaaaa", "ct_bbbbbbbb", "ct_cccccccc", "ct_dddddddd"]
A, B, X, D = IDS


def defs(**kw):
    raw = {
        "seq": 10,
        "contours": [
            {"id": A, "name": "Errands", "version": 1, "created_seq": 1, "origin": "proposal"},
            {"id": B, "name": "Hobbies", "version": 2, "created_seq": 2, "origin": "proposal", "quotable_ok": True},
            {"id": X, "name": "Clinic", "version": 1, "created_seq": 3, "origin": "proposal", "never_out": True},
            {"id": D, "name": "Paperwork", "version": 1, "created_seq": 4, "origin": "proposal"},
        ],
        "floors": {"chats": [], "groups": [D], "notes": []},
    }
    raw.update(kw)
    return C.defs_from(raw)


def row(contours, kind="episode", key="e1", source="chats", sha="s1", known=4, versions=None, **kw):
    return C.Row(kind=kind, key=key, sha256=sha, contours=[list(c) for c in contours],
                 contour_v=versions or {A: 1, B: 2, X: 1, D: 1}, known_seq=known, source=source, **kw)


ALL = set(IDS)


def test_a_sure_label_is_sorted_and_releasable_only_where_allowed():
    d = defs()
    e = C.own(row([(A, 0.9)]), d)
    assert not e.unsorted and e.contours == {A} and e.by == "model"
    assert C.releasable(e, {A}) and not C.releasable(e, {B})


def test_strictest_wins_floor_and_episodes_join_a_facts_labels():
    d = defs()
    ep = row([(B, 0.95)], key="ep", source="groups")
    fact = row([(A, 0.9)], kind="edge", key="f", source="groups", episodes=["ep"])
    e = C.effective(fact, d, {"ep": ep})
    assert e.contours == {A, B, D}
    assert not C.releasable(e, {A, B}) and C.releasable(e, {A, B, D})


def test_a_fact_whose_conversation_has_no_label_is_unsorted():
    d = defs()
    fact = row([(A, 0.9)], kind="edge", key="f", episodes=["missing"])
    assert C.effective(fact, d, {}).unsorted


def test_unsure_between_low_and_threshold_is_unsorted_and_kept():
    d = defs()
    e = C.own(row([(A, 0.9), (B, 0.5)]), d)
    assert e.unsorted and C.UNSURE in e.why and e.unsure == ((B, 0.5),) and B in e.contours
    assert not C.releasable(e, ALL)


def test_below_low_is_dropped_and_an_empty_set_is_unsorted():
    d = defs()
    e = C.own(row([(A, 0.1)]), d)
    assert e.unsorted and e.why == (C.EMPTY,) and not e.contours


def test_only_the_floor_is_sorted_by_the_floor():
    d = defs()
    e = C.own(row([], source="groups"), d)
    assert not e.unsorted and e.contours == {D} and e.by == "floor"


def test_no_confirmed_floor_releases_nothing():
    d = defs()
    e = C.own(row([(A, 0.99)], source="mail"), d)
    assert e.unsorted and C.NO_FLOOR in e.why and not C.releasable(e, ALL)


def test_a_new_description_makes_its_items_unsorted_until_labelled_again():
    d = defs(contours=[{"id": A, "name": "Errands", "version": 2, "created_seq": 1, "origin": "proposal"}])
    r = row([(A, 0.9)], versions={A: 1})
    assert C.own(r, d).unsorted and C.needs_label(r, d, "s1")


def test_an_added_contour_makes_every_item_unsorted_but_a_splits_children_do_not():
    base = defs().contours
    raw = [vars(c) for c in base.values()] + [{"id": "ct_new00000", "name": "New", "created_seq": 9, "origin": "add"}]
    d = C.defs_from({"contours": raw, "floors": {"chats": []}})
    r = row([(A, 0.9)])
    assert C.own(r, d).unsorted and C.needs_label(r, d, "s1")
    raw[-1]["origin"] = "split"
    d = C.defs_from({"contours": raw, "floors": {"chats": []}})
    assert not C.own(r, d).unsorted and not C.needs_label(r, d, "s1")


def test_a_deleted_contour_makes_its_carriers_unsorted_even_with_other_labels():
    raw = [vars(c) for c in defs().contours.values()]
    next(c for c in raw if c["id"] == B)["deleted"] = True
    d = C.defs_from({"contours": raw, "floors": {"chats": []}})
    e = C.own(row([(A, 0.95), (B, 0.95)]), d)
    assert e.unsorted and C.DELETED in e.why and not C.releasable(e, ALL)


def test_a_merge_gives_the_items_the_target_without_relabelling():
    raw = [vars(c) for c in defs().contours.values()]
    a = next(c for c in raw if c["id"] == A)
    a["deleted"], a["merged_into"] = True, B
    d = C.defs_from({"contours": raw, "floors": {"chats": []}})
    r = row([(A, 0.9)])
    e = C.own(r, d)
    assert not e.unsorted and e.contours == {B} and not C.needs_label(r, d, "s1")


def test_a_floor_naming_a_deleted_contour_is_unconfirmed_again():
    raw = [vars(c) for c in defs().contours.values()]
    next(c for c in raw if c["id"] == D)["deleted"] = True
    d = C.defs_from({"contours": raw, "floors": {"groups": [D]}})
    assert d.floor("groups") == (False, frozenset())
    assert C.own(row([(A, 0.9)], source="groups"), d).unsorted


def test_mentions_others_and_never_out_release_nothing():
    d = defs()
    assert not C.releasable(C.own(row([(A, 0.9)], mentions_others=True), d), ALL)
    e = C.own(row([(A, 0.9), (X, 0.9)]), d)
    assert e.never_out and not C.releasable(e, ALL)


def test_a_changed_text_is_unsorted_and_queued():
    d = defs()
    r = row([(A, 0.9)])
    assert C.own(r, d, current_sha="other").unsorted and C.needs_label(r, d, "other")


def test_the_owners_labels_replace_the_models_but_keep_the_floor_and_the_flag():
    r = row([(A, 0.5)], source="groups", mentions_others=True)
    d = defs(overrides=[{"kind": "episode", "key": "e1", "sha256": "s1", "contours": [B]}])
    e = C.own(r, d)
    assert e.by == "owner" and not e.unsorted and e.contours == {B, D} and e.mentions_others
    assert not C.releasable(e, ALL) and not C.needs_label(r, d, "s1")


def test_the_owners_labels_for_an_old_text_do_not_apply_to_a_new_one():
    d = defs(overrides=[{"kind": "episode", "key": "e1", "sha256": "old", "contours": [B]}])
    assert C.own(row([(A, 0.5)]), d).unsorted


def test_quotable_needs_every_contour_quotable_ok_and_nothing_about_others():
    d = defs()
    assert C.quotable(C.own(row([(B, 0.9)]), d), d) == (True, None)
    assert C.quotable(C.own(row([(B, 0.9), (A, 0.9)]), d), d)[0] is False
    assert C.quotable(C.own(row([(B, 0.9)], mentions_others=True), d), d) == (False, "mentions_others")
    assert C.quotable(C.own(row([(B, 0.5)]), d), d) == (False, "unsorted")


def test_a_merge_cycle_resolves_to_nothing():
    d = C.defs_from({"contours": [{"id": A, "deleted": True, "merged_into": B},
                                  {"id": B, "deleted": True, "merged_into": A}]})
    assert d.resolve(A) is None


# ── properties over random items ──────────────────────────────────────────────────────────────────────────────────

def random_rows(rng, n=400):
    for _ in range(n):
        k = rng.randint(0, 3)
        cs = [(c, rng.choice([0.1, 0.3, 0.69, 0.7, 0.9, 1.0])) for c in rng.sample(IDS, k)]
        yield row(cs, source=rng.choice(["chats", "groups", "notes", "mail"]), mentions_others=rng.random() < 0.2)


def test_property_adding_a_label_never_releases_more():
    """For a sorted item, one more label never widens where it may go (an unsorted one goes nowhere anyway)."""
    rng, d = random.Random(7), defs()
    for r in random_rows(rng):
        if C.own(r, d).unsorted:
            continue
        more = row(list(r.contours) + [(rng.choice(IDS), rng.choice([0.3, 0.9]))], source=r.source,
                   mentions_others=r.mentions_others)
        for allowed in itertools.chain.from_iterable(itertools.combinations(IDS, k) for k in range(5)):
            assert not (C.releasable(C.own(more, d), allowed) and not C.releasable(C.own(r, d), allowed))


def test_property_removing_an_allowed_contour_never_releases_more():
    rng, d = random.Random(11), defs()
    for r in random_rows(rng):
        e = C.own(r, d)
        for allowed in itertools.chain.from_iterable(itertools.combinations(IDS, k) for k in range(1, 5)):
            for drop in allowed:
                smaller = set(allowed) - {drop}
                assert not (C.releasable(e, smaller) and not C.releasable(e, allowed))


def test_property_fail_closed_under_every_policy():
    rng, d = random.Random(13), defs()
    for r in random_rows(rng, 1000):
        e = C.own(r, d)
        if e.unsorted or e.mentions_others or e.never_out or not e.contours:
            assert not C.releasable(e, ALL)


def test_property_a_delete_never_weakens_an_item():
    rng = random.Random(17)
    for r in random_rows(rng):
        for gone in IDS:
            raw = [dict(vars(c)) for c in defs().contours.values()]
            next(c for c in raw if c["id"] == gone)["deleted"] = True
            after = C.defs_from({"contours": raw, "floors": defs().floors})
            before_e, after_e = C.own(r, defs()), C.own(r, after)
            for allowed in itertools.chain.from_iterable(itertools.combinations(IDS, k) for k in range(5)):
                assert not (C.releasable(after_e, allowed) and not C.releasable(before_e, allowed))


def test_property_join_is_at_least_as_strict_as_each_part():
    rng, d = random.Random(19), defs()
    rows = list(random_rows(rng, 200))
    for a, b in zip(rows, rows[1:]):
        j = C.join(C.own(a, d), C.own(b, d))
        for allowed in itertools.chain.from_iterable(itertools.combinations(IDS, k) for k in range(5)):
            if C.releasable(j, allowed):
                assert C.releasable(C.own(a, d), allowed) and C.releasable(C.own(b, d), allowed)
