# SPDX-License-Identifier: AGPL-3.0-only
"""frontdesk/daysign.py, the day signer (docs/CIRCLES.md §7.4, §7.6; §16.1 "Calendar" and "Trips", §16.3 "Calendar"
and "Aggregation"): what the owner's calendar may say, to whom, and when a range must be flagged. Invented events,
calendars and places only."""
import datetime as dt
import json
import os
from pathlib import Path

import pytest

import canonical as CN
import chains as CH
import daysign as DS
import desk_digest as DG
import proto as P
import reader as RD
import sender as S
from release_world import HOUR, NOW, World, det

PERSON, OTHER, CIRCLE, CIRCLE2 = "pe_dana", "pe_eve", "tc_friends", "tc_work"
MINE, SHARED, NOTMINE, NEW = "cal-mine@example.test", "cal-family@example.test", "cal-club@example.test", \
    "cal-new@example.test"
TODAY = dt.date(2027, 1, 11)                       # NOW is 09:00 UTC on Monday 11 January 2027; home zone UTC


def ev(eid, start, end, cal=MINE, all_day=False, own=True, resp="accepted", transparency="opaque",
       event_type="default", updated="1", assistant=False, others=0, summary="Invented event", **by_address):
    """One copy as scripts/calendar-export.py --horizon writes it. `own` and `resp` are Google's self flags, about the
    calendar the copy is on; by default he is that calendar's owner, so his addresses say the same (`organizer_me`,
    `creator_me`, `my_response`), unless given apart (someone else's calendar)."""
    return {"account": "personal", "calendar_id": cal, "id": eid, "uid": eid, "start": start, "end": end,
            "all_day": all_day, "status": "confirmed", "organizer_self": own, "event_type": event_type,
            "transparency": transparency, "self_response": resp, "updated": updated, "assistant": assistant,
            "others": others, "summary": summary, "location": "", "time_zone": "UTC",
            **{"organizer_me": own, "creator_me": own, "my_response": resp, **by_address}}


class Cal:
    def __init__(self, tmp_path):
        self.w = w = World(str(tmp_path / "circles"))
        self.dir = w.dir
        self.state_dir = str(tmp_path / "state")
        w.commit("release", "owner.name", "owner.name", {"name": "Alex", "lang": "en"})
        w.commit("release", "contours.set", "contours", {"contours": [
            {"id": "ct_open", "version": 1, "never_out": False, "quotable_ok": False, "separate_storage": False,
             "deleted": False},
            {"id": "ct_never", "version": 1, "never_out": True, "quotable_ok": False, "separate_storage": False,
             "deleted": False}]})
        w.commit("release", "policy.set", f"policy:{CIRCLE}", {
            "circle": CIRCLE, "contours": ["ct_open"], "trip_lead_days": 3, "quotes_auto": False,
            "intents": {"availability": "segments", "whereabouts": "country"}})
        w.commit("release", "policy.set", f"policy:{CIRCLE2}", {
            "circle": CIRCLE2, "contours": ["ct_open"], "trip_lead_days": 3, "quotes_auto": False,
            "intents": {"availability": "free_busy_travel_day"}})
        w.commit("release", "circle.members", f"members:{CIRCLE}", {"circle": CIRCLE, "people": [PERSON]})
        w.commit("release", "circle.members", f"members:{CIRCLE2}", {"circle": CIRCLE2, "people": [OTHER]})
        w.commit("changes", "home.set", "home", {"sha": w.content(json.dumps({"tz": "UTC", "days": {}}))})
        self.cals = [{"account": "personal", "id": c, "name": n, "access_role": "owner"}
                     for c, n in ((MINE, "Mine"), (SHARED, "Family"), (NOTMINE, "Club"))]
        self.events = []

    def classify(self, cal, cls):
        h = DS.calendar_hash(cal)
        self.w.commit("changes", "calendar.classify", f"calendar:{h}", {"calendar": h, "class": cls})

    def ready(self):
        for c, cls in ((MINE, "mine"), (SHARED, "shared"), (NOTMINE, "not_mine")):
            self.classify(c, cls)

    def compute(self, labels=None, now=NOW, found=None):
        return DS.compute(self.w.state(), self.dir, self.cals, self.events, labels or {}, now,
                          until=(TODAY + dt.timedelta(days=120)).isoformat(), found=found)

    def day(self, out, person, date):
        return next(r for r in out["people"][person]["days"] if r["date"] == date)

    def write_calendar(self, now=NOW):
        d = os.path.join(self.dir, "calendar")
        RD.write_json(os.path.join(d, "calendars.json"), {"calendars": self.cals, "fetched_at": now,
                                                          "until": (TODAY + dt.timedelta(days=60)).isoformat()})
        CH.write_atomic(os.path.join(d, "events.jsonl"), "".join(json.dumps(e) + "\n" for e in self.events).encode())


@pytest.fixture
def cal(tmp_path):
    return Cal(tmp_path)


def segs(out, person, date):
    r = next(r for r in out["people"][person]["days"] if r["date"] == date)
    return r["segs"]


def test_rows_from_the_first_run_with_no_answer_of_his(cal):
    """The owner is never asked "Is this your calendar?" nor to look at what changed: the first run signs rows. The
    test calendars carry no data owner, so their own classes are ambiguous: every range is flagged (fail-closed)."""
    out = cal.compute()
    assert out["people"] and out["unclassified"]
    cal.ready()                                        # his word, where an older app signed it
    assert not cal.compute()["unclassified"]


def _asked(cal, now=NOW) -> list:
    """The kinds of the questions the day signer's digest holds after a run."""
    d = os.path.join(cal.dir, "digest", "horizon")
    return sorted(P.dcbor_decode(open(os.path.join(d, n), "rb").read())["obj"]["kind"]
                  for n in (os.listdir(d) if os.path.isdir(d) else []) if n != "head.cbor")


def test_a_run_asks_nothing_and_clears_what_an_older_run_asked(cal):
    """No question before any row, nor after: a question an older run left in his digest goes, and the run moves
    the signed mark."""
    cal.events = [ev("e1", "2027-01-12T08:00:00Z", "2027-01-12T13:00:00Z")]
    cal.write_calendar()
    _accept(cal)
    q = DG.question("seen", "old", "", [])
    DG.publish(cal.dir, DS.NAME, "horizon", cal.w.comp["day-signer"], cal.w.state(), [q], cal.state_dir, NOW)
    assert _asked(cal) == ["seen"]
    assert DS.run(cal.dir, NOW, state_dir=cal.state_dir)["people"]
    assert _asked(cal) == []
    mark = P.dcbor_decode(open(os.path.join(cal.dir, "marks", "day-signer", "mark.cbor"), "rb").read())
    assert mark["obj"]["heads"] == dict(cal.w.state().heads)


def test_without_a_home_zone_the_reason_is_the_zone_and_nothing_is_asked(cal):
    cal.w.commit("changes", "home.set", "home", {"sha": cal.w.content(json.dumps({"tz": "", "days": {}}))})
    cal.write_calendar()
    _accept(cal)
    with pytest.raises(RD.NotReady) as why:
        DS.run(cal.dir, NOW, state_dir=cal.state_dir)
    assert "home time zone" in str(why.value) and _asked(cal) == []


def test_the_segment_rule(cal):
    cal.ready()
    cal.events = [ev("e1", "2027-01-12T08:00:00Z", "2027-01-12T10:30:00Z"),          # own, half of the morning
                  ev("e2", "2027-01-12T13:00:00Z", "2027-01-12T15:00:00Z"),          # own, under half
                  ev("e3", "2027-01-12T22:50:00Z", "2027-01-12T23:00:00Z", own=False)]  # someone else's, 10 minutes
    out = cal.compute()
    assert segs(out, PERSON, "2027-01-12") == {"morning": "busy", "afternoon": "free", "evening": "busy"}
    assert cal.day(out, PERSON, "2027-01-12")["state"] == "busy"          # two of three segments


def test_all_day_out_of_office_transparent_declined(cal):
    cal.ready()
    cal.events = [ev("a", "2027-01-13", "2027-01-14", all_day=True, transparency="transparent"),
                  ev("b", "2027-01-14T08:00:00Z", "2027-01-14T23:00:00Z", transparency="transparent"),
                  ev("c", "2027-01-15T08:00:00Z", "2027-01-15T12:00:00Z", event_type="outOfOffice",
                     transparency="transparent"),
                  ev("d", "2027-01-16T08:00:00Z", "2027-01-16T23:00:00Z", own=False, resp="declined")]
    out = cal.compute()
    assert cal.day(out, PERSON, "2027-01-13")["state"] == "busy"
    assert cal.day(out, PERSON, "2027-01-14")["state"] == "free"
    assert segs(out, PERSON, "2027-01-15")["morning"] == "busy"
    assert cal.day(out, PERSON, "2027-01-16")["state"] == "free"


def test_past_days_are_never_released(cal):
    cal.ready()
    out = cal.compute()
    dates = [r["date"] for r in out["people"][PERSON]["days"]]
    assert dates[0] == TODAY.isoformat() and min(dates) == TODAY.isoformat()


def test_an_event_counts_as_the_calendar_is_now_and_a_change_holds_no_day(cal):
    """The owner no longer looks at what changed: an added event counts at once, a moved one where it is now, a
    deleted one not at all, and none of it flags a day."""
    cal.ready()
    meeting = ev("m", "2027-01-18T08:00:00Z", "2027-01-18T13:00:00Z")
    cal.events = [meeting]
    out = cal.compute()
    assert segs(out, PERSON, "2027-01-18")["morning"] == "busy" and not out["people"][PERSON]["block"]
    cal.events = [{**meeting, "start": "2027-01-19T08:00:00Z", "end": "2027-01-19T13:00:00Z", "updated": "2"}]
    out = cal.compute()
    assert segs(out, PERSON, "2027-01-18")["morning"] == "free" and segs(out, PERSON, "2027-01-19")["morning"] == "busy"
    assert not out["people"][PERSON]["block"]
    cal.events = []
    assert segs(cal.compute(), PERSON, "2027-01-19")["morning"] == "free"


@pytest.mark.parametrize("kw", [dict(own=False, resp="needsAction"), dict(event_type="fromGmail"),
                                dict(assistant=True), dict(own=False, resp="")],
                         ids=["a stranger's invitation", "made from mail", "made by the assistant", "unanswered"])
def test_events_others_made_on_his_calendar_count_at_once(cal, kw):
    """§16.3 Calendar: on his own calendar each is busy from the first run that reads it (busy tells nothing of
    what it is, and it never names a city: city_named)."""
    cal.ready()
    cal.events = [ev("x", "2027-01-20T08:00:00Z", "2027-01-20T23:00:00Z", **kw)]
    assert cal.day(cal.compute(), PERSON, "2027-01-20")["state"] == "busy"


def test_calendar_classes(cal):
    cal.classify(MINE, "mine")
    cal.classify(SHARED, "shared")
    cal.classify(NOTMINE, "not_mine")
    cal.events = [ev("club", "2027-01-21T08:00:00Z", "2027-01-21T23:00:00Z", cal=NOTMINE),
                  ev("kid", "2027-01-22T08:00:00Z", "2027-01-22T23:00:00Z", cal=SHARED, own=False, resp=""),
                  ev("call", "2027-01-25T08:00:00Z", "2027-01-25T13:00:00Z", cal=SHARED, own=False,
                     resp="needsAction"),
                  ev("dinner", "2027-01-23T18:00:00Z", "2027-01-23T19:00:00Z", cal=SHARED, own=True)]
    out = cal.compute()
    assert cal.day(out, PERSON, "2027-01-21")["state"] == "free"          # not mine: ignored
    assert cal.day(out, PERSON, "2027-01-22")["state"] == "free"          # someone else's appointment
    assert segs(out, PERSON, "2027-01-23")["evening"] == "busy"           # the owner's, on a shared calendar
    assert segs(out, PERSON, "2027-01-25")["morning"] == "busy"           # he is invited to it
    assert not out["unclassified"]
    cal.cals.append({"account": "personal", "id": NEW, "name": "New", "access_role": "writer"})
    cal.events.append(ev("n", "2027-01-24T08:00:00Z", "2027-01-24T09:00:00Z", cal=NEW))
    out = cal.compute()
    assert out["unclassified"] and segs(out, PERSON, "2027-01-24")["morning"] == "busy"


def test_whose_calendar_it_is_is_decided_from_the_fetch():
    """No one asks "Is this your calendar?": his primary calendar and one whose data owner is he are his, one he
    can write that someone else owns is shared, a generated one or one he can only read is not his, and where the
    fetch does not tell (a writable calendar with no data owner, no access role) it stays unclassified."""
    me = {"personal": "Dana@Example.test", "work": "dana@work.example"}

    def c(role="owner", **kw):
        return {"account": "personal", "id": "cal-x@example.test", "access_role": role} | kw

    assert DS.calendar_class(c(primary=True), me, {}) == "mine"
    assert DS.calendar_class(c("writer", data_owner="dana@example.TEST"), me, {}) == "mine"    # his, any case
    assert DS.calendar_class(c("writerWithoutPrivateAccess", data_owner="dana@example.test"), me, {}) == "mine"
    assert DS.calendar_class(c("writer", data_owner="dana@work.example"), me, {}) == "shared"   # other account's
    assert DS.calendar_class(c("writer", data_owner="kim@example.test"), me, {}) == "shared"
    assert DS.calendar_class(c("owner", data_owner="kim@example.test"), me, {}) == "shared"
    assert DS.calendar_class(c("reader", primary=True), me, {}) == "not_mine"
    assert DS.calendar_class(c("freeBusyReader"), me, {}) == "not_mine"
    assert DS.calendar_class(c(generated=True), me, {}) == "not_mine"
    assert DS.calendar_class(c(generated=True, primary=True), me, {}) == "not_mine"
    assert DS.calendar_class(c("writer"), me, {}) is None
    assert DS.calendar_class(c("writer", data_owner=""), me, {}) is None
    assert DS.calendar_class(c("owner"), me, {}) is None                     # owner, but whose: not said
    assert DS.calendar_class(c("", primary=True), me, {}) is None            # an older fetch: no access role
    assert DS.calendar_class(c("none", primary=True), me, {}) is None
    assert DS.calendar_class(c("writer", data_owner="dana@example.test"), {}, {}) is None   # his address unknown
    assert DS.calendar_class(c("writer", data_owner="kim@example.test"), {"personal": ""}, {}) is None
    said = {DS.calendar_hash("cal-x@example.test"): "not_mine"}
    assert DS.calendar_class(c(primary=True), me, said) == "not_mine"       # his signed word wins
    assert DS.calendar_class(c("reader"), me, {DS.calendar_hash("cal-x@example.test"): "mine"}) == "mine"
    assert DS.calendar_class(c("reader"), me, {DS.calendar_hash("cal-x@example.test"): "bogus"}) == "not_mine"
    cals = [{"account": "personal", "id": "dana@example.test", "access_role": "owner", "primary": True},
            {"account": "personal", "id": "cal-y@example.test", "access_role": "owner",
             "data_owner": "Dana@example.test"},
            {"account": "work", "id": "dana@work.example", "access_role": "owner", "primary": True},
            {"account": "work", "id": "cal-z@example.test", "access_role": "writer",
             "data_owner": "dana@example.test"}]
    assert DS.classes(cals, {"classes": {}}) == {"dana@example.test": "mine", "cal-y@example.test": "mine",
                                                 "dana@work.example": "mine", "cal-z@example.test": "shared"}
    # a copy whose ids are "account/name" (scripts/desk-inputs.py) names his address beside each calendar
    copy = [{"account": "personal", "id": "personal/Mine", "access_role": "owner", "primary": True,
             "account_address": "dana@example.test"},
            {"account": "personal", "id": "personal/Trips", "access_role": "owner", "data_owner": "DANA@example.test",
             "account_address": "dana@example.test"},
            {"account": "personal", "id": "personal/Family", "access_role": "writer", "data_owner": "kim@example.test",
             "account_address": "dana@example.test"},
            {"account": "work", "id": "work/Team", "access_role": "writer", "data_owner": "dana@example.test"}]
    assert DS.classes(copy, {"classes": {}}) == {"personal/Mine": "mine", "personal/Trips": "mine",
                                                 "personal/Family": "shared", "work/Team": None}


def test_on_a_shared_calendar_only_what_he_takes_part_in_counts():
    """Someone else's plans on a shared calendar are not his; what he organised or made, or is invited to (yes, maybe,
    not answered yet), by his address, is. On his own calendar every event counts, whoever made it."""
    for resp, own, kind, shared in (("", True, "default", True), ("", False, "default", False),
                                    ("accepted", False, "default", True), ("tentative", False, "default", True),
                                    ("needsAction", False, "default", True), ("declined", True, "default", False),
                                    ("", True, "fromGmail", False), ("accepted", True, "fromGmail", True)):
        e = ev("x", "2027-01-12T08:00:00Z", "2027-01-12T09:00:00Z", own=own, resp=resp, event_type=kind)
        assert DS.counts(e, "shared") is shared, (resp, own, kind)
        assert DS.counts(e, "mine") is (resp != "declined"), (resp, own, kind)
        assert DS.counts(e, None) is (resp != "declined"), (resp, own, kind)
        assert DS.counts(e, "not_mine") is False
    e = ev("x", "2027-01-12T08:00:00Z", "2027-01-12T09:00:00Z", own=False, resp="", creator_me=True)
    assert DS.counts(e, "shared") is True                                   # he made it there, Kim's calendar organises


def test_on_kims_calendar_her_self_flags_say_nothing_about_him(cal):
    """Google's organizer.self and attendees[].self are about the calendar a copy is on: on Kim's family calendar her
    own events, and her answers, read as "self". The reviewer's probes: Kim's all-day event, an event Kim accepted, and
    one Kim organised that HE declined, each made his day busy, unflagged. Only his address tells what is his."""
    cal.cals = [{"account": "personal", "id": MINE, "name": "Mine", "access_role": "owner", "primary": True},
                {"account": "personal", "id": SHARED, "name": "Family", "access_role": "writer",
                 "data_owner": "kim@example.test"}]
    kim = dict(cal=SHARED, own=True, resp="", organizer_me=False, creator_me=False, my_response="")
    cal.events = [ev("kim-day", "2027-01-21", "2027-01-22", all_day=True, **kim),
                  ev("kim-yes", "2027-01-22T08:00:00Z", "2027-01-22T23:00:00Z", **{**kim, "resp": "accepted"}),
                  # Kim organised it and invited him; he declined: his copy (on his primary) and hers
                  ev("no", "2027-01-25T08:00:00Z", "2027-01-25T23:00:00Z", own=False, resp="declined"),
                  ev("no", "2027-01-25T08:00:00Z", "2027-01-25T23:00:00Z",
                     **{**kim, "resp": "accepted", "my_response": "declined"}),
                  # Kim invited him and he said yes: his own answer, by his address, on her copy too
                  ev("yes", "2027-01-26T08:00:00Z", "2027-01-26T23:00:00Z",
                     **{**kim, "resp": "accepted", "my_response": "accepted"})]
    out = cal.compute()
    assert not out["unclassified"]
    for day in ("2027-01-21", "2027-01-22", "2027-01-25"):
        assert cal.day(out, PERSON, day)["state"] == "free", day
    assert cal.day(out, PERSON, "2027-01-26")["state"] == "busy"
    assert DS.counts(cal.events[1], "shared") is False and DS.counts(cal.events[3], "shared") is False
    assert DS.counts(cal.events[3], None) is False                           # his own no, on any calendar



def test_an_event_a_delegate_made_on_his_calendar_is_not_his_own(cal):
    """Google calls an event on his calendar "organised by self" whoever with write access put it there: an event
    someone else made (`creator_me` false) is not his own, so any overlap makes its segment busy, as an invitation does.
    An hour of his own in the morning is under half of it."""
    cal.ready()
    for creator, morning in ((True, "free"), (False, "busy")):
        cal.events = [ev("d", "2027-01-12T08:00:00Z", "2027-01-12T09:00:00Z", creator_me=creator)]
        assert segs(cal.compute({"d": SURE_OPEN}), PERSON, "2027-01-12")["morning"] == morning, creator


@pytest.mark.parametrize("missing", [("organizer_me", "creator_me", "my_response"), ("organizer_me",), ("creator_me",),
                                     ("my_response",)], ids=["all three", "organizer", "creator", "answer"])
def test_an_export_that_does_not_name_him_by_address_leaves_a_shared_calendar_unknown(cal, missing):
    """The host's hourly export may stay old after the container is new: a copy on a shared calendar that does not
    say by address whether it is his cannot be read by its self flags (Kim's). That calendar is unknown: its events
    plain busy, every range flagged, never a day signed free from it."""
    cal.cals = [{"account": "personal", "id": MINE, "name": "Mine", "access_role": "owner", "primary": True},
                {"account": "personal", "id": SHARED, "name": "Family", "access_role": "writer",
                 "data_owner": "kim@example.test"}]
    e = ev("kim", "2027-01-21T08:00:00Z", "2027-01-21T23:00:00Z", cal=SHARED, organizer_me=False, creator_me=False,
           my_response="")
    cal.events = [e]
    out = cal.compute()
    assert not out["unclassified"] and cal.day(out, PERSON, "2027-01-21")["state"] == "free"
    cal.events = [{k: v for k, v in e.items() if k not in missing}]
    out = cal.compute()
    assert out["unclassified"] and cal.day(out, PERSON, "2027-01-21")["state"] == "busy"
    assert DS.classes(cal.cals, {"classes": {}}, cal.events)[SHARED] is None
    assert DS.classes(cal.cals, {"classes": {}}, [{**cal.events[0], "calendar_id": MINE}])[MINE] == "mine"   # his own

@pytest.mark.parametrize("order", ["reader last", "reader first"])
def test_one_calendar_listed_under_two_accounts_is_his_if_any_listing_proves_it(order):
    """His personal primary, shared read-only into his work account: listed twice, once "mine" and once "not mine".
    Whichever comes last, it is his. Listings that disagree any other way leave it unknown (flagged)."""
    own = {"account": "personal", "id": "dana@example.test", "access_role": "owner", "primary": True}
    read = {"account": "work", "id": "dana@example.test", "access_role": "reader"}
    work = {"account": "work", "id": "dana@work.example", "access_role": "owner", "primary": True}
    cals = [own, read, work] if order == "reader last" else [read, work, own]
    assert DS.classes(cals, {"classes": {}})["dana@example.test"] == "mine"
    fam_w = {"account": "personal", "id": "f@example.test", "access_role": "writer", "data_owner": "kim@example.test"}
    fam_r = {"account": "work", "id": "f@example.test", "access_role": "reader"}
    for two in ([fam_w, fam_r], [fam_r, fam_w]):
        assert DS.classes([own, work, *two], {"classes": {}})["f@example.test"] is None
    assert DS.classes([own, work, fam_w, {**fam_w, "account": "work"}], {"classes": {}})["f@example.test"] == "shared"
    unknown = {"account": "work", "id": "f@example.test", "access_role": ""}
    for two in ([fam_r, unknown], [unknown, fam_r], [fam_r, unknown, fam_r]):
        assert DS.classes([own, work, *two], {"classes": {}})["f@example.test"] is None

def test_titles_places_and_attendees_never_reach_a_row(cal):
    cal.ready()
    cal.events = [ev("t", "2027-01-12T08:00:00Z", "2027-01-12T12:00:00Z", summary="Canary-7731 at the clinic",
                     others=3)]
    rows = json.dumps(cal.compute()["people"], default=str)
    assert "Canary-7731" not in rows and "clinic" not in rows


def test_hours_only_with_the_city_and_precision_per_person(cal):
    cal.w.commit("release", "policy.set", f"policy:{CIRCLE}", {
        "circle": CIRCLE, "contours": ["ct_open"], "trip_lead_days": 3, "quotes_auto": False,
        "intents": {"availability": "segments", "whereabouts": "city"}})
    cal.ready()
    out = cal.compute()
    d1 = cal.day(out, PERSON, "2027-01-12")
    assert d1["precision"] == "segments" and d1["times"]["morning"][0] == \
        int(dt.datetime(2027, 1, 12, 8, tzinfo=dt.timezone.utc).timestamp() * 1000)
    d2 = cal.day(out, OTHER, "2027-01-12")
    assert d2["precision"] == "free_busy_travel_day" and d2["segs"] is None and d2["times"] is None


def _trip(cal, frm, to, contours=("ct_open",)):
    sha = cal.w.content(json.dumps({"from": frm, "to": to, "country": "Freedonia", "city": "Fredville"}))
    return cal.w.commit("release", "trip.confirm", f"trip:tr_{frm}", {"trip": f"tr_{frm}", "sha": sha,
                                                                      "contours": list(contours), "deleted": False})


def test_trips_only_confirmed_allowed_and_outside_the_lead_time(cal):
    cal.ready()
    assert all(not p["trips"] for p in cal.compute()["people"].values())     # no trip without confirmation
    _trip(cal, "2027-01-25", "2027-01-27")
    _trip(cal, "2027-01-12", "2027-01-13")                                  # inside the 3-day lead time
    out = cal.compute()
    trips = out["people"][PERSON]["trips"]
    assert [t["from"] for t in trips] == ["2027-01-25"] and trips[0]["city"] is None
    assert cal.day(out, PERSON, "2027-01-26")["state"] == "travel"
    assert cal.day(out, PERSON, "2027-01-12")["state"] == "busy"            # under the lead time: plain busy
    assert not out["people"][OTHER]["trips"]                                # no whereabouts for this circle
    assert cal.day(out, OTHER, "2027-01-26")["state"] == "busy"             # its days are plain busy


def test_a_trip_overlapping_a_hidden_event_is_plain_busy(cal):
    cal.ready()
    cal.events = [ev("h", "2027-01-26T08:00:00Z", "2027-01-26T09:00:00Z")]
    _trip(cal, "2027-01-25", "2027-01-27")
    labels = {"h": {"contours": ["ct_never"], "conf": 0.9, "mentions_others": False}}
    out = cal.compute(labels)
    assert not out["people"][PERSON]["trips"]
    assert cal.day(out, PERSON, "2027-01-26")["state"] == "busy"
    labels = {"h": {"contours": ["ct_open"], "conf": 0.9, "mentions_others": False}}
    assert cal.compute(labels)["people"][PERSON]["trips"]


def test_a_trip_of_a_contour_the_policy_lacks_is_withheld(cal):
    cal.ready()
    _trip(cal, "2027-01-25", "2027-01-27", contours=("ct_never",))
    out = cal.compute()
    assert not out["people"][PERSON]["trips"] and cal.day(out, PERSON, "2027-01-26")["state"] == "busy"


# ------------------------------------------------------------------------------------------------ found trips
# graph-tools/trip_detect.py's candidates: he is never asked "Is this a trip?" (the owner's decisions, 2026-12-19)

FOUND = "tf_" + "1f" * 16
SURE_OPEN = {"contours": ["ct_open"], "conf": 0.9, "mentions_others": False, "by": "owner"}


def _found(cal, frm="2027-01-25", to="2027-01-27", tid=FOUND, country="DE", city="Fredburg", events=(),
           contours=("ct_open",), held=False, at=NOW, sources=None) -> list:
    """trips-found/candidates.json with one trip, as trip_detect writes it, read back as the day signer reads it
    (resting on a fact of his notes, and on its events where it cites some)."""
    sources = sources if sources is not None else ["calendar", "notes"] if events else ["notes"]
    RD.write_json(os.path.join(cal.dir, "trips-found", "candidates.json"), {"v": 1, "at": at, "trips": [
        {"id": tid, "from": frm, "to": to, "country": country, "city": city, "events": list(events),
         "contours": list(contours), "held": held, "sources": sources}]})
    return DS.load_found(cal.dir, NOW)


def _city_circle(cal):
    """This circle may hear his city from now on."""
    cal.w.commit("release", "policy.set", f"policy:{CIRCLE}", {
        "circle": CIRCLE, "contours": ["ct_open"], "trip_lead_days": 3, "quotes_auto": False,
        "intents": {"availability": "segments", "whereabouts": "city"}})


def test_a_found_trip_is_signed_with_its_id_and_from_his_notes_names_only_the_country(cal):
    cal.ready()
    _city_circle(cal)
    out = cal.compute(found=_found(cal))
    [t] = out["people"][PERSON]["trips"]
    assert t["detected"] == t["trip"] == FOUND and t["record"] is None and t["contours"] == ["ct_open"]
    assert (t["from"], t["to"], t["country"], t["city"]) == ("2027-01-25", "2027-01-27", "DE", None)
    assert t["id"] == f"t:{PERSON}:{FOUND}" and t["precision"] == "city"
    assert cal.day(out, PERSON, "2027-01-26")["state"] == "travel"
    assert not out["people"][OTHER]["trips"] and cal.day(out, OTHER, "2027-01-26")["state"] == "busy"


def test_a_found_trip_names_its_city_only_where_his_own_event_in_its_dates_names_it(cal):
    """The owner's rule: the city only where one of HIS OWN calendar events in those dates names it, and only one the
    trip rests on (his notes alone tell the country): its place's town part, refused where the place does not plainly
    say one (DS.city_part), never a venue or a street. An invitation
    from someone else, his event on another day, one the assistant made, one on a calendar that is not his, one he
    declined or cancelled, one someone else made on his calendar, a title, a longer name or an event the trip does not
    cite names nothing."""
    cal.ready()
    _city_circle(cal)
    invite = ev("inv", "2027-01-26T10:00:00Z", "2027-01-26T11:00:00Z", own=False)
    invite["location"] = "Hotel Ost, Fredburg, Germany"
    before = ev("pre", "2027-01-20T10:00:00Z", "2027-01-20T11:00:00Z")
    before["location"] = "Hotel Ost, Fredburg, Germany"
    mine = ev("own", "2027-01-26T10:00:00Z", "2027-01-26T11:00:00Z", summary="Talk")
    mine["location"] = "Old Town, FREDBURG, Germany"

    def city(events, cited=("inv", "pre", "own"), named="Fredburg"):
        cal.events = events
        labels = {e: SURE_OPEN for e in ("inv", "pre", "own")}
        found = _found(cal, events=[c for c in cited if c in {e["id"] for e in events}], city=named)
        [t] = cal.compute(labels, found=found)["people"][PERSON]["trips"]
        return t["city"]

    assert city([invite, before]) is None
    assert city([invite, before, {**mine, "assistant": True}]) is None         # the assistant made it, not he
    assert city([invite, before, {**mine, "creator_me": False}]) is None       # a delegate put it on his calendar
    assert city([invite, before, {**mine, "organizer_self": False}]) is None   # he made it, someone else organises it
    assert city([invite, before, {k: v for k, v in mine.items() if k != "creator_me"}]) is None   # an older fetch
    assert city([invite, before, mine]) == "Fredburg"
    assert city([invite, before, mine], cited=("inv", "pre")) is None           # his, but the trip does not rest on it
    assert city([mine], cited=()) is None                                       # from his notes alone: the country
    for place, named in (("Fredburgstadt, Germany", None), ("Hotel Ost, New Fredburg, Germany", None),
                         ("Fredburg office, Main St", None), ("Hotel Ost, Ring 7, 10117 Fredburg, DE", "Fredburg"),
                         ("Hotel Ost, Fredburg, Germany", "Fredburg"), ("Hotel Ost,  fredburg , DE", "Fredburg"),
                         ("Ring 7, 10117 Fredburg", "Fredburg"), ("Ring 7, 10117 Fredburg, Deutschland", "Fredburg"),
                         ("Ring 7, Fredburg", None), ("", None)):
        assert city([{**mine, "location": place}]) == named, place
    # the reviewer's round-3 probes: a place that names no town gives no city, whatever the candidate calls it;
    # a lone part or the first part never counts, nor a street (a part with a number) or a part nothing follows
    for place, named in (("Fredburg", "Fredburg"), ("  fredburg  ", "Fredburg"), ("Fredburg, Germany", "Fredburg"),
                         ("Fredburg 10117", "Fredburg"), ("10117 Fredburg, Germany", "Fredburg"),
                         ("Hotel Ost", "Hotel Ost"), ("Ring 77", "Ring"), ("Hotel Ost, Ring 77", "Ring"),
                         ("Hotel Ost, Ring", "Ring"), ("Hotel Ost, 1600 Ring, Fredburg", "Fredburg"),
                         ("Hotel Ost, 1600 Ring, Fredburg", "Ring"), ("Hotel Ost, Ring 77, Germany", "Ring"),
                         ("Hotel Ost, Ring 77, 10117, Germany", "Ring")):
        assert city([{**mine, "location": place}], named=named) is None, (place, named)
    # US order puts the ZIP with the state: the town is the part before them, never the state code
    for place in ("5 Main St, Fredburg, IL 62701, USA", "5 Main St, Fredburg, IL 62701-1234, United States"):
        assert city([{**mine, "location": place}]) == "Fredburg", place
        assert city([{**mine, "location": place}], named="IL") is None, place
    for place in ("Fredburg, IL 62701, USA", "Main St 5, IL 62701, USA", "5 Main St, Fredburg, Illinois 62701"):
        assert city([{**mine, "location": place}]) is None, place
    # the reviewer's probe: the venue and the street are never the town, whatever the candidate says
    for place in ("Hotel Ost, Ring 7, 10117 Fredburg, Germany", "Hotel Ost, Ring, Fredburg, Germany"):
        for venue in ("Hotel Ost", "Ring"):
            assert city([{**mine, "location": place}], named=venue) is None, (place, venue)
        assert city([{**mine, "location": place}]) == "Fredburg", place
    assert city([{**mine, "location": "", "summary": "Fredburg"}]) is None       # a title names nothing
    assert city([{**mine, "event_type": "fromGmail"}]) is None                  # made from mail: not his own
    assert city([{**mine, "calendar_id": SHARED}]) is None                      # a calendar he shares
    assert city([{**mine, "calendar_id": NOTMINE}]) is None                     # not his calendar
    assert city([{**mine, "self_response": "declined"}]) is None
    assert city([{**mine, "status": "cancelled"}]) is None
    assert city([{**mine, "start": "2027-01-28T10:00:00Z", "end": "2027-01-28T11:00:00Z"}]) is None   # another day


@pytest.mark.parametrize("place, town", [
    ("Hotel Adlon, Unter den Linden 77, 10117 Berlin, Germany", "berlin"),
    ("Unter den Linden 77, 10117 Berlin", "berlin"), ("Hotel Adlon, Berlin, Germany", "berlin"),
    ("Hotel Adlon, Berlin, USA", "berlin"),
    ("Münsterplatz 1, 89073 Ulm, Deutschland", "ulm"), ("5 Main St, Springfield, IL 62701, USA", "springfield"),
    ("1600 Pennsylvania Avenue NW, Washington, DC 20500, USA", "washington"),
    ("Hotel Adlon", None), ("Unter den Linden 77", None), ("Hotel Adlon, Unter den Linden 77", None),
    ("Hotel Adlon, Unter den Linden", None), ("Berlin", None), ("Berlin, Germany", None),
    ("10117 Berlin, Germany", None),
    ("Hotel Adlon, Unter den Linden 77, Germany", None), ("Hotel Adlon, Unter den Linden 77, 10117, Germany", None),
    ("Hotel X, 1600 Pennsylvania Ave, Washington", None), ("Springfield, IL 62701, USA", None),
    ("Hotel X, 5 Main St, IL 62701, USA", None), ("Germany", None), ("", None), (None, None)])
def test_the_town_part_of_a_place_is_refused_never_guessed(place, town):
    """The reviewer's round-3 probes, the place alone: a lone or first part, a street (a part with a house number),
    a part with no country after it and a US state code are never the town; a postcode or a country after it says
    which part is."""
    assert DS.city_part(place) == town


def test_his_own_word_overrides_a_found_trip(cal):
    """"Not right?" (a deleted trip.confirm of its id), his edit (one not deleted) and any trip he confirmed over the
    same days each drop the found trip; his own confirmed trip stands instead."""
    cal.ready()
    found = _found(cal)
    assert [t["detected"] for t in cal.compute(found=found)["people"][PERSON]["trips"]] == [FOUND]
    cal.w.commit("release", "trip.confirm", f"trip:{FOUND}", {"trip": FOUND, "sha": None, "contours": [],
                                                              "deleted": True})
    out = cal.compute(found=found)
    assert not out["people"][PERSON]["trips"] and cal.day(out, PERSON, "2027-01-26")["state"] == "free"
    assert not {dt.date(2027, 1, 26)} & out["people"][PERSON]["auto_block"]
    sha = cal.w.content(json.dumps({"from": "2027-02-01", "to": "2027-02-03", "country": "Freedonia"}))
    cal.w.commit("release", "trip.confirm", f"trip:{FOUND}", {"trip": FOUND, "sha": sha, "contours": ["ct_open"],
                                                              "deleted": False})
    [t] = cal.compute(found=found)["people"][PERSON]["trips"]
    assert "detected" not in t and t["from"] == "2027-02-01" and t["country"] == "Freedonia"
    other = _found(cal, tid="tf_" + "2e" * 16, frm="2027-01-31", to="2027-02-02")
    assert [t["from"] for t in cal.compute(found=other)["people"][PERSON]["trips"]] == ["2027-02-01"]
    _trip(cal, "2027-01-26", "2027-01-26", contours=("ct_never",))     # his, over those days, told to no one
    out = cal.compute(found=_found(cal, tid="tf_" + "3d" * 16))
    assert all("detected" not in t for t in out["people"][PERSON]["trips"])


def test_his_edit_of_a_found_trip_keeps_its_old_days_too(cal):
    """The reviewer's probe: he edits a found trip (25-27 January) to his own dates (1-3 February). The same evidence
    cited again later is a new id on the old days: still his word's, also once the edited id is gone."""
    cal.ready()
    cal.events = [ev("e1", "2027-01-12T08:00:00Z", "2027-01-12T13:00:00Z")]
    cal.write_calendar()
    _accept(cal)
    again = "tf_" + "3d" * 16
    _found(cal, tid=again)
    DS.run(cal.dir, NOW, state_dir=cal.state_dir)
    assert [t["id"] for t in _listed(cal)] == [again]                            # before he spoke: listed
    _found(cal)
    sha = cal.w.content(json.dumps({"from": "2027-02-01", "to": "2027-02-03", "country": "DE"}))
    cal.w.commit("release", "trip.confirm", f"trip:{FOUND}", {"trip": FOUND, "sha": sha, "contours": ["ct_open"],
                                                              "deleted": False, "from": "2027-02-01",
                                                              "to": "2027-02-03", "country": "DE"})
    DS.run(cal.dir, NOW, state_dir=cal.state_dir)
    assert _listed(cal) == []
    _found(cal, tid=again)                                                       # the edited id gone, a new one
    DS.run(cal.dir, NOW, state_dir=cal.state_dir)
    assert _listed(cal) == []
    assert not os.path.exists(os.path.join(cal.dir, "days", PERSON, "trips", f"{again}.json"))
    both = _found(cal) + _found(cal, tid=again)              # one run cites both, no earlier run kept their dates
    assert cal.compute(found=both)["found"] == []


def test_his_edit_binds_the_old_days_when_the_id_changed_before_the_next_run(cal):
    """The reviewer's round-3 probe: Settings lists a found trip (25-27 January), trip_detect cites the same evidence
    anew (a new id) before the day signer runs again, and he edits the listed one to 1-3 February. The day signer
    kept the dates of every found id it read (day-signer/found-dates.json): the new id on the old days is still his
    word's. A found id he never spoke about binds nothing, and the kept dates go once no found trip can reach them."""
    cal.ready()
    cal.events = [ev("e1", "2027-01-12T08:00:00Z", "2027-01-12T13:00:00Z")]
    cal.write_calendar()
    _accept(cal)
    again, other = "tf_" + "3d" * 16, "tf_" + "4c" * 16
    _found(cal)
    DS.run(cal.dir, NOW, state_dir=cal.state_dir)
    assert [t["id"] for t in _listed(cal)] == [FOUND]                            # what Settings shows him
    with open(os.path.join(cal.state_dir, "found-dates.json"), encoding="utf-8") as f:
        assert json.load(f)["trips"] == {FOUND: ["2027-01-25", "2027-01-27"]}
    _found(cal, tid=other, frm="2027-03-01", to="2027-03-02")
    DS.run(cal.dir, NOW, state_dir=cal.state_dir)                               # read, never spoken about
    _found(cal, tid=again)                                                       # cited anew before he speaks
    sha = cal.w.content(json.dumps({"from": "2027-02-01", "to": "2027-02-03", "country": "DE"}))
    cal.w.commit("release", "trip.confirm", f"trip:{FOUND}", {"trip": FOUND, "sha": sha, "contours": ["ct_open"],
                                                              "deleted": False, "from": "2027-02-01",
                                                              "to": "2027-02-03", "country": "DE"})
    DS.run(cal.dir, NOW, state_dir=cal.state_dir)
    assert _listed(cal) == []
    assert not os.path.exists(os.path.join(cal.dir, "days", PERSON, "trips", f"{again}.json"))
    _found(cal, tid=again, frm="2027-02-28", to="2027-03-03")                    # over the days of one he let be
    DS.run(cal.dir, NOW, state_dir=cal.state_dir)
    assert [t["id"] for t in _listed(cal)] == [again]
    kept = {"tf_" + "5b" * 16: ["2026-10-01", "2026-10-02"], FOUND: ["2027-01-25", "2027-01-27"]}
    DS._remember_found_dates(cal.state_dir, kept, [], dt.date(2027, 1, 12))
    assert DS._load_found_dates(cal.state_dir) == {FOUND: ("2027-01-25", "2027-01-27")}   # long over: forgotten


def test_not_right_holds_for_its_days_when_the_found_trips_id_changes(cal):
    """A found trip's id is the hash of its evidence, and the next run may cite one item more: "Not right?" signs
    its dates too, and no found trip on any of those days is signed again, whatever its id. A trip.confirm without
    dates binds its id alone; a found trip on other days still goes."""
    cal.ready()
    again, other = "tf_" + "3d" * 16, "tf_" + "4c" * 16

    def found(tid, frm, to):
        return [t["detected"] for t in cal.compute(found=_found(cal, tid=tid, frm=frm, to=to))["people"][PERSON]
                ["trips"]]
    cal.w.commit("release", "trip.confirm", f"trip:{FOUND}", {"trip": FOUND, "sha": None, "contours": [],
                                                              "deleted": True})
    assert found(again, "2027-01-25", "2027-01-27") == [again]                  # no dates: its id only
    cal.w.commit("release", "trip.confirm", f"trip:{other}", {"trip": other, "sha": None, "contours": [],
                                                              "deleted": True, "from": "2027-01-25",
                                                              "to": "2027-01-27", "country": "DE"})
    assert found(again, "2027-01-25", "2027-01-27") == []
    assert found(again, "2027-01-27", "2027-01-29") == []                       # meets his last day
    assert found(again, "2027-01-22", "2027-01-25") == []                       # meets his first
    assert found(again, "2027-01-28", "2027-01-30") == [again]
    assert found(again, "2027-01-21", "2027-01-24") == [again]


def test_a_trip_he_moved_or_deleted_keeps_found_ones_off_its_old_days(cal):
    """His confirmed trip on 25-27 January, moved to February and then deleted: a found trip on the old days is still
    his word's, also after the old record's content is gone (day-signer/trip-spans.json keeps the dates)."""
    cal.ready()
    cal.events = [ev("e1", "2027-01-12T08:00:00Z", "2027-01-12T13:00:00Z")]
    cal.write_calendar()
    _accept(cal)
    old = cal.w.content(json.dumps({"from": "2027-01-25", "to": "2027-01-27", "country": "DE"}))
    cal.w.commit("release", "trip.confirm", "trip:tr_9", {"trip": "tr_9", "sha": old, "contours": ["ct_open"],
                                                         "deleted": False})
    DS.run(cal.dir, NOW, state_dir=cal.state_dir)
    new = cal.w.content(json.dumps({"from": "2027-02-15", "to": "2027-02-16", "country": "DE"}))
    cal.w.commit("release", "trip.confirm", "trip:tr_9", {"trip": "tr_9", "sha": new, "contours": ["ct_open"],
                                                         "deleted": False})
    cal.w.commit("release", "trip.confirm", "trip:tr_9", {"trip": "tr_9", "sha": None, "contours": [],
                                                         "deleted": True})
    os.remove(os.path.join(cal.dir, "log", "content", f"{old}.cbor"))           # a superseded record keeps its hash
    _found(cal)
    DS.run(cal.dir, NOW, state_dir=cal.state_dir)
    assert not os.path.exists(os.path.join(cal.dir, "days", PERSON, "trips", f"{FOUND}.json"))
    assert _listed(cal) == []
    os.remove(os.path.join(cal.state_dir, "trip-spans.json"))
    DS.run(cal.dir, NOW, state_dir=cal.state_dir)                                # without it: only February's left
    assert [t["id"] for t in _listed(cal)] == [FOUND]
    _found(cal, frm="2027-02-16", to="2027-02-18")
    DS.run(cal.dir, NOW, state_dir=cal.state_dir)
    assert _listed(cal) == []


def test_a_found_trip_never_clears_an_automatic_answer(cal):
    cal.ready()
    out = cal.compute(found=_found(cal))
    assert {dt.date(2027, 1, d) for d in (25, 26, 27)} <= out["people"][PERSON]["auto_block"]
    assert dt.date(2027, 1, 24) not in out["people"][PERSON]["auto_block"]
    assert not {dt.date(2027, 1, d) for d in (25, 26, 27)} & out["people"][PERSON]["block"]   # no flag: a draft


def test_a_found_trip_inside_the_lead_time_is_plain_busy(cal):
    cal.ready()
    out = cal.compute(found=_found(cal, frm="2027-01-13", to="2027-01-15"))
    assert not out["people"][PERSON]["trips"]
    assert cal.day(out, PERSON, "2027-01-14")["state"] == "busy"
    assert [t["from"] for t in cal.compute(found=_found(cal, frm="2027-01-14", to="2027-01-15"))["people"][PERSON]
            ["trips"]] == ["2027-01-14"]


def test_a_found_trip_is_held_back_by_unsorted_evidence_and_the_policys_contours(cal):
    cal.ready()
    ticket = ev("tk", "2027-01-18T10:00:00Z", "2027-01-18T10:30:00Z", summary="Tickets")
    cal.events = [ticket]
    for found, labels in ((_found(cal, held=True), {"tk": SURE_OPEN}),              # an unsorted or never_out fact
                          (_found(cal, events=["tk"]), {}),                         # an unsorted event among its evidence
                          (_found(cal, contours=("ct_never",)), {"tk": SURE_OPEN}),
                          (_found(cal, contours=()), {"tk": SURE_OPEN})):           # nothing labels it
        out = cal.compute(labels, found=found)
        assert not out["people"][PERSON]["trips"] and cal.day(out, PERSON, "2027-01-26")["state"] == "busy"
    out = cal.compute({"tk": SURE_OPEN}, found=_found(cal, events=["tk"], contours=()))
    assert [t["contours"] for t in out["people"][PERSON]["trips"]] == [["ct_open"]]     # the event's labels
    inside = ev("in", "2027-01-26T10:00:00Z", "2027-01-26T11:00:00Z")             # on its days, not its evidence
    cal.events = [ticket, inside]
    for label in (None, {**SURE_OPEN, "contours": ["ct_never"]}):                   # unsorted, or never_out
        labels = {"tk": SURE_OPEN, **({"in": label} if label else {})}
        out = cal.compute(labels, found=_found(cal))
        assert not out["people"][PERSON]["trips"] and cal.day(out, PERSON, "2027-01-26")["state"] == "busy"
    out = cal.compute({"tk": SURE_OPEN, "in": SURE_OPEN}, found=_found(cal))
    assert [t["detected"] for t in out["people"][PERSON]["trips"]] == [FOUND]


def test_only_fresh_well_formed_candidates_are_read(cal):
    assert _found(cal) and _found(cal, city=None)[0]["city"] is None
    assert _found(cal, at=NOW - 3 * 24 * HOUR) == [] and _found(cal, at=NOW + HOUR) == []
    for bad in ({"tid": "tr_1"}, {"tid": "tf_" + "1F" * 16}, {"country": "Freedonia"}, {"country": "XX"},
                {"frm": "2027-01-28"}, {"to": "2027-04-01"}, {"held": "no"}, {"events": [1]},
                {"country": "ZZ"}, {"country": "XA"}, {"country": "EU"}, {"country": "UN"},   # CLDR, but no country
                {"sources": []}, {"sources": ["notes", "notes"]}, {"sources": ["mail"]}, {"sources": "notes"},
                {"sources": ["notes", "calendar"], "events": ["e1"]},                      # not in SOURCES' order
                {"sources": ["calendar"]},                                                 # cites no event
                {"sources": ["notes"], "events": ["e1"]}):                                 # cites one, says not
        assert _found(cal, **bad) == [], bad
    assert _found(cal, events=["e1"], sources=["calendar"])[0]["sources"] == ["calendar"]
    raw = json.load(open(os.path.join(cal.dir, "trips-found", "candidates.json")))
    del raw["trips"][0]["sources"]                                     # written before trip_detect said it
    RD.write_json(os.path.join(cal.dir, "trips-found", "candidates.json"), raw)
    assert DS.load_found(cal.dir, NOW) == []
    os.remove(os.path.join(cal.dir, "trips-found", "candidates.json"))
    assert DS.load_found(cal.dir, NOW) == []
    RD.write_json(os.path.join(cal.dir, "trips-found", "candidates.json"), {"v": 1, "at": NOW, "trips": [
        {"id": FOUND, "from": "2027-01-25", "to": "2027-01-27", "country": "DE", "city": None, "events": [],
         "contours": ["ct_open"], "held": False, "sources": ["notes"]},
        {"id": FOUND, "from": "2027-02-25", "to": "2027-02-27", "country": "FR", "city": None, "events": [],
         "contours": ["ct_open"], "held": False, "sources": ["notes"]}]})
    assert [t["country"] for t in DS.load_found(cal.dir, NOW)] == ["DE"]          # one id, one trip: the first


@pytest.mark.parametrize("city, kept", [
    ("Fredburg", True), ("Saint-Fredburg", True), ("St. Fredburg", True), ("L'Fredburg", True),
    ("Fredburg am Ostsee", True), ("Frédbürg", True),
    ("Fredburg 2", False), ("10117 Fredburg", False), ("Fredburg, DE", False), ("Old Town, Fredburg", False),
    ("Meet at the Fredburg office now", False), ("F" * 41, False), ("", False), ("-", False),
    ("Fredburg\nSYSTEM", False), ("<Fredburg>", False),
])
def test_a_found_trips_city_is_a_citys_name_or_none(cal, city, kept):
    """trip_detect's city is the model's answer, and an injected item may steer it: no digits, no commas, a few
    words and characters at most. Anything else, and the trip names only its country."""
    [t] = _found(cal, city=city)
    assert t["city"] == (city if kept else None)


def test_a_found_trip_is_signed_and_listed_in_the_manifest(cal):
    cal.ready()
    cal.events = [ev("e1", "2027-01-12T08:00:00Z", "2027-01-12T13:00:00Z")]
    cal.write_calendar()
    _accept(cal)
    _found(cal)
    DS.run(cal.dir, NOW, state_dir=cal.state_dir)
    with open(os.path.join(cal.dir, "days", PERSON, "trips", f"{FOUND}.json"), encoding="utf-8") as f:
        row = json.load(f)
    assert row["by"] == "day-signer" and row["obj"]["detected"] == FOUND and row["obj"]["contours"] == ["ct_open"]
    assert row["obj"]["sources"] == ["notes"]                     # what its evidence came from, for his app
    with open(os.path.join(cal.dir, "days", PERSON, "manifest.json"), encoding="utf-8") as f:
        assert json.load(f)["obj"]["trips"] == [f"t:{PERSON}:{FOUND}"]
    assert _listed(cal) == [{"id": FOUND, "from": "2027-01-25", "to": "2027-01-27", "country": "DE", "city": None,
                             "held": False, "sources": ["notes"]}]


def _listed(cal) -> list:
    """days/found.json, checked against the day signer's key: what Settings lists."""
    with open(os.path.join(cal.dir, "days", "found.json"), encoding="utf-8") as f:
        s = json.load(f)
    st = cal.w.state()
    assert s["by"] == "day-signer" and P.component_verify(st.components["day-signer"], "day-signer", "found",
                                                          s["obj"], s["sig"])
    assert s["obj"]["k"] == "found" and s["obj"]["export_seq"] >= 1
    return s["obj"]["trips"]


def test_a_held_found_trip_is_listed_so_he_can_say_it_is_not_right(cal):
    """A found trip no one may receive still turns its days busy for everyone: it is listed, held, for Settings'
    "Not right?", and once he says so it is neither listed nor busy."""
    cal.ready()
    cal.events = [ev("e1", "2027-01-12T08:00:00Z", "2027-01-12T13:00:00Z")]
    cal.write_calendar()
    _accept(cal)
    _found(cal, held=True)
    DS.run(cal.dir, NOW, state_dir=cal.state_dir)
    assert _listed(cal) == [{"id": FOUND, "from": "2027-01-25", "to": "2027-01-27", "country": "DE", "city": None,
                             "held": True, "sources": ["notes"]}]
    assert not os.path.exists(os.path.join(cal.dir, "days", PERSON, "trips", f"{FOUND}.json"))
    _found(cal, held=False, frm="2027-01-05", to="2027-01-08")                        # over before today: not listed
    DS.run(cal.dir, NOW, state_dir=cal.state_dir)
    assert _listed(cal) == []
    _found(cal, held=True)
    cal.w.commit("release", "trip.confirm", f"trip:{FOUND}", {"trip": FOUND, "sha": None, "contours": [],
                                                              "deleted": True, "from": "2027-01-25",
                                                              "to": "2027-01-27", "country": "DE"})
    DS.run(cal.dir, NOW, state_dir=cal.state_dir)
    assert _listed(cal) == []
    with open(os.path.join(cal.dir, "days", PERSON, "2027-01-26.json"), encoding="utf-8") as f:
        assert json.load(f)["obj"]["state"] == "free"


def test_a_trip_of_no_part_goes_with_whereabouts_and_one_of_a_part_that_is_off_is_busy(cal):
    """Whereabouts releases a confirmed trip of no part, but only to a circle saved in the registry's form: a circle
    signed before still needs a part, so trips confirmed with none stay busy there until he saves it again. A trip of
    a part this circle has off (another job's) is plain busy, as is one of a deleted part; a circle without
    whereabouts still gets none."""
    cal.w.commit("release", "contours.set", "contours", {"contours": [
        {"id": c, "version": 1, "never_out": c == "ct_never", "quotable_ok": False, "separate_storage": False,
         "deleted": c == "ct_gone"} for c in ("ct_open", "ct_never", "ct_work", "ct_gone")]})
    cal.ready()
    _trip(cal, "2027-01-25", "2027-01-27", contours=("ct_work",))          # a part this circle has off
    _trip(cal, "2027-02-01", "2027-02-02", contours=())                    # a trip of no part
    _trip(cal, "2027-02-08", "2027-02-09", contours=("ct_open", "ct_gone"))
    out = cal.compute()                                                     # the circle is in the old form
    assert not out["people"][PERSON]["trips"] and cal.day(out, PERSON, "2027-02-01")["state"] == "busy"
    cal.w.commit("release", "policy.set", f"policy:{CIRCLE}", {
        "circle": CIRCLE, "contours": ["ct_open"], "trip_lead_days": 3, "quotes_auto": False, "registry": 2,
        "intents": {"availability": "segments", "whereabouts": "country"}})
    out = cal.compute()
    assert [t["from"] for t in out["people"][PERSON]["trips"]] == ["2027-02-01"]
    assert cal.day(out, PERSON, "2027-01-26")["state"] == "busy" and cal.day(out, PERSON, "2027-02-08")["state"] == "busy"
    assert not out["people"][OTHER]["trips"]                                # its circle has no whereabouts


def test_hidden_weekly_patterns_are_smoothed(cal):
    """§16.3 Aggregation: another person's weekly appointment never shows as a pattern."""
    cal.ready()
    cal.events = [ev(f"w{k}", f"{d}T18:00:00Z", f"{d}T19:00:00Z", own=False)
                  for k, d in enumerate(("2027-01-13", "2027-01-27", "2027-02-10"))]   # every other Wednesday
    out = cal.compute()
    for d in ("2027-01-13", "2027-01-20", "2027-01-27", "2027-02-03", "2027-02-10", "2027-02-17"):
        assert segs(out, PERSON, d)["evening"] == "busy", d


def test_a_run_of_hidden_busy_days_flags(cal):
    cal.ready()
    cal.events = [ev(f"r{i}", f"2027-02-0{i}", f"2027-02-0{i + 1}", all_day=True) for i in (1, 2, 3)]
    out = cal.compute()                                                       # no labels: every event unsorted
    assert {dt.date(2027, 2, i) for i in (1, 2, 3)} <= out["people"][PERSON]["block"]
    labels = {f"r{i}": {"contours": ["ct_open"], "conf": 0.9, "mentions_others": False} for i in (1, 2, 3)}
    assert not {dt.date(2027, 2, i) for i in (1, 2, 3)} & cal.compute(labels)["people"][PERSON]["block"]


def test_property_more_events_never_free_a_segment(cal):
    """Monotonic: adding a counted, seen event never turns a busy segment free."""
    import random
    cal.ready()
    rng = random.Random(3)
    base = []
    prev = None
    for k in range(25):
        day = TODAY + dt.timedelta(days=rng.randint(1, 30))
        h = rng.randint(6, 21)
        base.append(ev(f"p{k}", f"{day}T{h:02d}:00:00Z", f"{day}T{h + 1:02d}:30:00Z", own=rng.random() < 0.6))
        cal.events = list(base)
        now = {r["date"]: r["segs"] for r in cal.compute()["people"][PERSON]["days"]}
        if prev:
            for d, s in prev.items():
                for seg, v in s.items():
                    assert not (v == "busy" and now[d][seg] == "free"), (d, seg)
        prev = now


def test_a_run_signs_rows_a_sender_accepts_and_answers_flag_requests(cal, tmp_path):
    cal.ready()
    cal.events = [ev("e1", "2027-01-12T08:00:00Z", "2027-01-12T13:00:00Z")]
    cal.write_calendar()
    with pytest.raises(RD.NotReady):                                     # first start: no marks yet
        DS.run(cal.dir, NOW - 2 * HOUR, state_dir=cal.state_dir)
    st = cal.w.state()
    cal.w.commit("release", "heads.accept", "heads.accept",
                 {"heads": st.heads, "seqs": {c: st.seq(c) for c in P.CHAINS}})
    os.makedirs(os.path.join(cal.dir, "check-in", "flags"), exist_ok=True)
    open(os.path.join(cal.dir, "check-in", "flags", f"{PERSON}_2027-01-12_2027-01-14"), "w").close()
    r = DS.run(cal.dir, NOW, state_dir=cal.state_dir)
    assert r["people"] == 2 and r["flags"] == 1
    rel = S.release_state(cal.w.state())
    head = json.load(open(os.path.join(cal.dir, "days", "head.json")))
    assert S._signed(head, "head", rel, "day-signer")["export_seq"] == r["export_seq"]
    row = json.load(open(os.path.join(cal.dir, "days", PERSON, "2027-01-12.json")))
    obj = S._signed(row, "row", rel, "day-signer")
    S._fresh(obj, rel, head["obj"], NOW)
    assert obj["segs"]["morning"] == "busy"
    man = json.load(open(os.path.join(cal.dir, "days", PERSON, "manifest.json")))
    assert S._signed(man, "manifest", rel, "day-signer")["from"] == "2027-01-11"
    flag = json.load(open(os.path.join(cal.dir, "days", "flags", f"{PERSON}_2027-01-12_2027-01-14.json")))
    assert S._signed(flag, "flags", rel, "day-signer")["flag"] is False
    assert S._signed(flag, "flags", rel, "day-signer")["auto"] is False   # e1 has no owner label: never automatic
    assert "tz" not in S._signed(man, "manifest", rel, "day-signer")
    # a person who leaves every circle loses every row at the next run
    cal.w.commit("release", "circle.members", f"members:{CIRCLE2}", {"circle": CIRCLE2, "people": []})
    DS.run(cal.dir, NOW + 60_000, state_dir=cal.state_dir)
    assert not os.path.exists(os.path.join(cal.dir, "days", OTHER))


OWNER_OPEN = {"contours": ["ct_open"], "conf": 0.9, "mentions_others": False, "by": "owner"}


def test_a_trip_with_other_people_or_on_a_shared_calendar_is_not_held_back(cal):
    """§7.4: only never_out, unsorted or still-labelling events hold a trip back."""
    cal.ready()
    _trip(cal, "2027-02-01", "2027-02-04")
    for kw in ({"others": 2}, {"cal": SHARED, "own": False}):
        cal.events = [ev("t1", "2027-02-01", "2027-02-05", all_day=True, **kw)]
        assert cal.compute({"t1": OWNER_OPEN})["people"][PERSON]["trips"], kw
        assert not cal.compute({})["people"][PERSON]["trips"], kw                 # unlabelled: held back


def test_a_never_out_event_holds_a_trip_back_where_it_is_now(cal):
    cal.ready()
    never = {"n": {"contours": ["ct_never"], "conf": 0.9, "mentions_others": False, "by": "owner"}}
    cal.events = [ev("n", "2027-02-02T08:00:00Z", "2027-02-02T12:00:00Z", updated="1")]
    _trip(cal, "2027-02-01", "2027-02-04")
    assert not cal.compute(never)["people"][PERSON]["trips"]
    cal.events = [ev("n", "2027-02-09T09:00:00Z", "2027-02-09T12:00:00Z", updated="2")]   # moved off the trip
    assert cal.compute(never)["people"][PERSON]["trips"]


def test_a_hidden_run_that_began_before_today_still_flags(cal):
    cal.ready()
    cal.events = [ev(f"r{i}", f"2027-01-{i:02d}", f"2027-01-{i + 1:02d}", all_day=True) for i in (9, 10, 11, 12)]
    block = cal.compute()["people"][PERSON]["block"]
    assert {TODAY, TODAY + dt.timedelta(days=1)} <= block and all(d >= TODAY for d in block)


def test_unsorted_or_model_labelled_patterns_block_automatic_answers(cal):
    """§7.6 phase 3: busy from events the owner has not labelled himself, or their weekly pattern, keeps a range from
    going out automatically; owner-labelled events do not."""
    cal.ready()
    weeks = ("2027-01-13", "2027-01-27", "2027-02-10")
    cal.events = [ev(f"w{k}", f"{d}T18:00:00Z", f"{d}T19:00:00Z") for k, d in enumerate(weeks)]
    model = {f"w{k}": {**OWNER_OPEN, "by": "model"} for k in range(3)}
    block = cal.compute(model)["people"][PERSON]["auto_block"]
    assert {dt.date(2027, 1, 13), dt.date(2027, 1, 20)} <= block          # the event and its smoothed pattern
    assert dt.date(2027, 1, 14) not in block
    assert not cal.compute({f"w{k}": OWNER_OPEN for k in range(3)})["people"][PERSON]["auto_block"]
    assert dt.date(2027, 1, 13) in cal.compute({})["people"][PERSON]["auto_block"]       # unsorted


def test_rows_never_outlive_the_home_zone_day(cal):
    """The manifest and every row expire at the next home-zone midnight, so a run at 23:30 never answers "today"
    for tomorrow."""
    late = NOW + 14 * HOUR + 30 * 60 * 1000                                    # 23:30 UTC on Monday
    assert DS.midnight_after(late, dt.timezone.utc) == NOW + 15 * HOUR
    assert DS.midnight_after(NOW, dt.timezone.utc) == NOW + 15 * HOUR
    cal.ready()
    cal.write_calendar(now=late)
    with pytest.raises(RD.NotReady):                                     # first start: no marks yet
        DS.run(cal.dir, NOW - 2 * HOUR, state_dir=cal.state_dir)
    st = cal.w.state()
    cal.w.commit("release", "heads.accept", "heads.accept",
                 {"heads": st.heads, "seqs": {c: st.seq(c) for c in P.CHAINS}})
    DS.run(cal.dir, late, state_dir=cal.state_dir)
    man = json.load(open(os.path.join(cal.dir, "days", PERSON, "manifest.json")))["obj"]
    head = json.load(open(os.path.join(cal.dir, "days", "head.json")))["obj"]
    assert man["not_after"] == head["not_after"] == NOW + 15 * HOUR and man["from"] == "2027-01-11"


def test_a_contour_change_after_the_trip_was_confirmed_withholds_it(cal):
    cal.ready()
    _trip(cal, "2027-01-25", "2027-01-27")
    assert cal.compute()["people"][PERSON]["trips"]
    cal.w.commit("release", "contours.set", "contours", {"contours": [
        {"id": "ct_open", "version": 2, "never_out": False, "quotable_ok": False, "separate_storage": False,
         "deleted": False},
        {"id": "ct_never", "version": 1, "never_out": True, "quotable_ok": False, "separate_storage": False,
         "deleted": False}]})
    out = cal.compute()
    assert not out["people"][PERSON]["trips"] and cal.day(out, PERSON, "2027-01-26")["state"] == "busy"


def _accept(cal):
    try:
        DS.run(cal.dir, NOW - 2 * HOUR, state_dir=cal.state_dir)
    except RD.NotReady:
        pass
    st = cal.w.state()
    cal.w.commit("release", "heads.accept", "heads.accept",
                 {"heads": st.heads, "seqs": {c: st.seq(c) for c in P.CHAINS}})


def test_the_head_is_published_where_desk_gate_reads_it(cal):
    """desk-gate mounts `days-head/`, never `days/`: the head must be there, the very bytes of `days/head.json`, and a
    sender that sees only what the gate sees must take rows against it."""
    cal.ready()
    cal.events = [ev("e1", "2027-01-12T08:00:00Z", "2027-01-12T13:00:00Z")]
    cal.write_calendar()
    _accept(cal)
    DS.run(cal.dir, NOW, state_dir=cal.state_dir)
    raw = open(os.path.join(cal.dir, "days-head", "head.json"), "rb").read()
    assert raw == open(os.path.join(cal.dir, "days", "head.json"), "rb").read()
    assert os.listdir(os.path.join(cal.dir, "days-head")) == ["head.json"]       # no temp file left beside it
    rel = S.release_state(CH.verify(cal.dir, chains=S.GATE_CHAINS))
    state = S.SenderState(rel=rel, heads={"day-signer": json.loads(raw)}, channel="link", asks={},
                          chains=S.GATE_CHAINS)
    head = S._head(state, "day-signer")
    row = S._signed(json.load(open(os.path.join(cal.dir, "days", PERSON, "2027-01-12.json"))), "row", rel,
                    "day-signer")
    S._fresh(row, rel, head, NOW, chains=S.GATE_CHAINS)
    assert head["export_seq"] == row["export_seq"]


def test_a_question_to_the_horizons_last_day_is_clamped_to_it(cal):
    """The day signer's last day and the senders' clamp are one constant: a range running past the horizon ends on
    the last day the rows cover, never the day after (which no row covers)."""
    cal.ready()
    st = cal.w.state()
    out = DS.compute(st, cal.dir, cal.cals, cal.events, {}, NOW)
    assert out["last"] == TODAY + dt.timedelta(days=365)
    days = [r["date"] for r in out["people"][PERSON]["days"]]
    assert days[0] == TODAY.isoformat() and days[-1] == out["last"].isoformat()
    parse = {"asks": [{"intent": "availability", "range": {"from": "2028-01-05", "to": "2028-02-20"}, "slot": None,
                       "topic": None}], "about": "owner", "lang": "en"}
    parts = S.resolve_parts(parse, None, S.release_state(st).policy_for(PERSON), {}, TODAY.isoformat())
    assert parts[0]["range"] == {"from": "2028-01-05", "to": out["last"].isoformat()}


def test_no_row_manifest_flag_or_head_names_the_home_zone(cal):
    """§8.2, §22: the home zone stays in log/content for the day signer alone; desk-core and the senders never see
    it. Reykjavik is UTC all year, so only the name could show."""
    cal.w.commit("changes", "home.set", "home", {"sha": cal.w.content(json.dumps({"tz": "Atlantic/Reykjavik",
                                                                                  "days": {}}))})
    cal.ready()
    cal.events = [ev("e1", "2027-01-12T08:00:00Z", "2027-01-12T13:00:00Z")]
    cal.write_calendar()
    _accept(cal)
    os.makedirs(os.path.join(cal.dir, "check-in", "flags"), exist_ok=True)
    open(os.path.join(cal.dir, "check-in", "flags", f"{PERSON}_2027-01-12_2027-01-14"), "w").close()
    DS.run(cal.dir, NOW, state_dir=cal.state_dir)

    def keys(o):
        if isinstance(o, dict):
            return set(o) | {k for v in o.values() for k in keys(v)}
        return {k for v in o for k in keys(v)} if isinstance(o, list) else set()

    seen = 0
    for sub in ("days", "days-head"):
        for p in Path(cal.dir, sub).rglob("*"):
            if p.is_file():
                raw = p.read_bytes()
                assert b"Reykjavik" not in raw and b"Atlantic" not in raw, p.name
                assert "tz" not in keys(json.loads(raw)), p.name
                seen += 1
    assert seen >= 5                                      # rows, manifests, a flag statement and both heads


def test_an_unclassified_calendar_flags_every_range_and_a_stale_fetch_signs_nothing(cal):
    cal.ready()
    cal.cals.append({"account": "personal", "id": NEW, "name": "New", "access_role": "owner"})
    cal.write_calendar()
    _accept(cal)
    os.makedirs(os.path.join(cal.dir, "check-in", "flags"), exist_ok=True)
    open(os.path.join(cal.dir, "check-in", "flags", f"{PERSON}_2027-01-20_2027-01-21"), "w").close()
    DS.run(cal.dir, NOW, state_dir=cal.state_dir)
    flag = json.load(open(os.path.join(cal.dir, "days", "flags", f"{PERSON}_2027-01-20_2027-01-21.json")))["obj"]
    assert flag["flag"] is True and flag["auto"] is False
    cal.write_calendar(now=NOW - 4 * HOUR)                                  # a fetch older than three hours
    with pytest.raises(RD.NotReady):
        DS.run(cal.dir, NOW, state_dir=cal.state_dir)


def test_times_need_whereabouts_and_travel_needs_travel_precision(cal):
    cal.w.commit("release", "policy.set", "policy:tc_seg", {
        "circle": "tc_seg", "contours": ["ct_open"], "trip_lead_days": 3, "intents": {"availability": "segments"}})
    cal.w.commit("release", "policy.set", "policy:tc_day", {
        "circle": "tc_day", "contours": ["ct_open"], "trip_lead_days": 3,
        "intents": {"availability": "free_busy_day", "whereabouts": "country"}})
    cal.w.commit("release", "policy.set", "policy:tc_land", {
        "circle": "tc_land", "contours": ["ct_open"], "trip_lead_days": 3,
        "intents": {"availability": "segments", "whereabouts": "country"}})
    cal.w.commit("release", "circle.members", "members:tc_land", {"circle": "tc_land", "people": ["pe_hana"]})
    cal.w.commit("release", "circle.members", "members:tc_seg", {"circle": "tc_seg", "people": ["pe_finn"]})
    cal.w.commit("release", "circle.members", "members:tc_day", {"circle": "tc_day", "people": ["pe_gus"]})
    cal.ready()
    _trip(cal, "2027-01-25", "2027-01-27")
    out = cal.compute()
    for person in ("pe_finn", "pe_hana"):                # nobody's hours without his city: they tell his time zone
        seg = cal.day(out, person, "2027-01-12")
        assert seg["segs"] is not None and seg["times"] is None and seg["local"] is None, person
    assert out["people"]["pe_gus"]["trips"]                                  # he may know the trip itself
    assert cal.day(out, "pe_gus", "2027-01-26")["state"] == "busy"           # but his days never say travel
    assert cal.day(out, PERSON, "2027-01-26")["state"] == "travel"


def test_a_trip_goes_only_to_its_receivers_and_a_withheld_trip_blocks_its_days(cal):
    cal.ready()
    sha = cal.w.content(json.dumps({"from": "2027-01-25", "to": "2027-01-27", "country": "Freedonia"}))
    cal.w.commit("release", "trip.confirm", "trip:tr_r", {"trip": "tr_r", "sha": sha, "contours": ["ct_open"],
                                                          "deleted": False,
                                                          "receivers": {"circles": [], "people": [OTHER]}})
    out = cal.compute()
    assert not out["people"][PERSON]["trips"]
    assert {dt.date(2027, 1, 25), dt.date(2027, 1, 26), dt.date(2027, 1, 27)} <= out["people"][PERSON]["block"]
    assert cal.day(out, PERSON, "2027-01-26")["state"] == "busy"


def test_a_calendar_class_signed_in_a_batch_never_counts(cal):
    """PROTOCOL §2: a `changes` leaf under asks.decide is on the chain and the day signer does not apply it."""
    w = cal.w
    st = w.state()
    env = w.envelope(P.DECIDE_BATCH, heads=dict(st.heads))
    h = DS.calendar_hash(MINE)
    leaves = [{"t": "decision.page", "salt": w.b64("pg"), "ask": "ak_x", "ask_sha256": "ab" * 32, "body_sha256": "ab" * 32,
               "to": {"channel": "link", "asker": "as_x", "person": PERSON}, "heads_approvers": st.heads["approvers"]},
              w.change("changes", "calendar.classify", f"calendar:{h}", {"calendar": h, "class": "mine"}, st)]
    CH.append(w.dir, w.sign_leaves(env, leaves), st)
    assert h not in DS.changes_state(w.state(), cal.dir)["classes"]
    cal.classify(MINE, "mine")
    assert DS.changes_state(w.state(), cal.dir)["classes"][h] == "mine"


# ------------------------------------------------------------------------------------------------ automatic answers

ASKER, CRED = "as_kim", "c1" * 32
ASK = {"text": "Is Alex around this week?", "owner_only": False, "lang": "en", "tz": "UTC"}
TO = {"channel": "link", "asker": ASKER, "person": PERSON}
RANGE = [{"intent": "availability", "range": {"from": "2027-01-12", "to": "2027-01-14"}, "slot": None,
          "topic": None}]


def _auto(cal):
    """A circle with automatic availability answers on, a confirmed device of Kim (Dana's asker), the owner's
    earlier answer to Dana, a run of the day signer and its flag statement over the asked range."""
    w = cal.w
    cal.ready()
    cal.write_calendar()
    w.commit("askers", "asker.invite", ASKER, {"asker": ASKER, "person": PERSON, "token_sha256": "aa" * 32,
                                               "expires_at": NOW + 24 * HOUR, "fingerprint": "bb" * 32})
    w.confirm_device(ASKER, CRED)
    w.commit("release", "auto_switch.set", f"auto:{CIRCLE}:availability",
             {"circle": CIRCLE, "intent": "availability", "on": True})
    _accept(cal)
    os.makedirs(os.path.join(cal.dir, "check-in", "flags"), exist_ok=True)
    open(os.path.join(cal.dir, "check-in", "flags", f"{PERSON}_2027-01-12_2027-01-14"), "w").close()
    DS.run(cal.dir, NOW, state_dir=cal.state_dir)


def _days(cal, *parts):
    with open(os.path.join(cal.dir, "days", *parts), encoding="utf-8") as f:
        return json.load(f)


DRAFT = "Alex is free on Tuesday, Wednesday and Thursday."


def _drafted(w, rel, item, text=DRAFT) -> dict:
    """{draft, verdict}: desk-llm-proxy's draft written from the item's rows and his-days statement, citing its first
    row, and draft-check's `proceed` over its text."""
    import draft_schema as DSC
    own = rel.policies[CIRCLE]
    pol = {"intents": own["intents"], "where": own["intents"].get("whereabouts", "none"),
           "contours": {c for c in own["contours"] if rel.contour_ok(c)}}
    his = (item.get("hisdays") or {}).get("obj")
    obj = {"v": 1, "k": "draft", "ask_sha256": P.ask_sha256(ASK), "asker": ASKER,
           "context_sha256": DSC.context_sha256([r["obj"] for r in item["rows"]], his, DSC.not_ticked(pol)),
           "dropped": 0, "kind": "answer", "why": None, "text": text, "preview": None, "lang": "en",
           "used": [item["rows"][0]["obj"]["id"]], "missing": [], "model": "stand-in", "at": NOW - HOUR}
    return {"draft": w.signed("desk-llm-proxy", "draft", obj), "verdict": w.verdict(CN.body_sha256(text))}


def _entry(cal, item_over=None, obj_over=None, parse_kw=None, body=None):
    """desk-core's `check-in/auto/<ask>.json`: the item, built from the day signer's own files with Suslik's draft,
    and its bind over the draft's text (`body` instead: a bind over another text)."""
    w = cal.w
    rel = S.release_state(w.state())
    item = {"type": "auto", "ask": "ak_1",
            "switches": [r.hash for r in w.state().records["release"] if r.op == "auto_switch.set"],
            "rows": [_days(cal, PERSON, f"2027-01-1{d}.json") for d in (2, 3, 4)],
            "manifest": _days(cal, PERSON, "manifest.json"),
            "flag": _days(cal, "flags", f"{PERSON}_2027-01-12_2027-01-14.json"),
            "parse": w.parse(P.ask_sha256(ASK), RANGE, **{"asker": ASKER, "cred_sha256": CRED, "ask_lang": "en",
                                                          "ask_tz": "UTC", **(parse_kw or {})}),
            "slot_at": NOW + HOUR, "approved": w.approved(TO)}
    head = _days(cal, "head.json")
    asked = {"asker": ASKER, "ask": ASK, "asked_at": NOW - 2 * HOUR, "received_at": NOW - HOUR, "cred": CRED}
    item["hisdays"] = w.plain_hisdays(PERSON, "ak_1", P.ask_sha256(ASK), S._asked_at(asked), ASK["tz"], item["parse"],
                                      item["manifest"]["obj"]["from"], export_seq=head["obj"]["export_seq"],
                                      heads=head["obj"]["heads"])
    item.update(_drafted(w, rel, item))                      # Suslik's written answer: the only automatic one
    item.update(item_over or {})
    body = item["draft"]["obj"]["text"] if body is None else body
    obj = {"v": 1, "k": "auto", "ask": "ak_1", "ask_sha256": P.ask_sha256(ASK), "to": TO,
           "body_sha256": CN.body_sha256(body), "at": NOW, **(obj_over or {})}
    return {"item": item, "bind": w.signed("desk-core", "bind", obj)}


def _put(cal, entry, name="ak_1"):
    d = os.path.join(cal.dir, "check-in", "auto")
    os.makedirs(d, exist_ok=True)
    RD.write_json(os.path.join(d, f"{name}.json"), entry)


def _out(cal, name="ak_1"):
    p = os.path.join(cal.dir, "days", "auto", f"{name}.json")
    return _days(cal, "auto", f"{name}.json") if os.path.exists(p) else None


def test_the_day_signer_co_signs_an_automatic_answer_the_senders_then_take(cal):
    """PROTOCOL.md §10: the day signer checks Suslik's draft itself and signs desk-core's bind obj with kind
    `bind`; the senders take the item with both signatures. A full run never prunes the co-signature."""
    _auto(cal)
    entry = _entry(cal)
    _put(cal, entry)
    assert DS.cosign(cal.dir, NOW, state_dir=cal.state_dir) == {"signed": 1, "refused": {}, "expired": 0}
    cos = _out(cal)
    assert cos["obj"] == entry["bind"]["obj"] and cos["by"] == "day-signer"
    rel = S.release_state(cal.w.state())
    assert S._signed(cos, "bind", rel, "day-signer") == entry["bind"]["obj"]
    item = {**entry["item"], "bind": entry["bind"], "cosig": {"sig": cos["sig"], "by": "day-signer"}}
    head = _days(cal, "head.json")
    asked = {"asker": ASKER, "ask": ASK, "asked_at": NOW - 2 * HOUR, "received_at": NOW - HOUR, "cred": CRED}
    item["hisdays"] = cal.w.plain_hisdays(PERSON, "ak_1", P.ask_sha256(ASK), S._asked_at(asked), ASK["tz"],
                                          item["parse"], item["manifest"]["obj"]["from"],
                                          export_seq=head["obj"]["export_seq"], heads=head["obj"]["heads"])
    state = S.SenderState(rel=rel, heads={"day-signer": head, "desk-export": cal.w.head("desk-export")},
                          channel="link", asks={"ak_1": asked})
    out = S.check_outbound(item, state, S.Ledger(), NOW + HOUR)
    assert out.ok and out.auto and out.bind == entry["bind"]["obj"], out.code
    DS.run(cal.dir, NOW + 60_000, state_dir=cal.state_dir)               # a full run keeps days/auto/
    assert _out(cal) == cos
    led = json.load(open(os.path.join(cal.state_dir, "auto-ledger.json"), encoding="utf-8"))
    assert led["binds"]["ak_1"]["h"] == DS.bind_hash(entry["bind"]["obj"])
    assert led["ledger"]["released"] == [{"person": PERSON, "days": 3, "at": NOW}]
    assert os.stat(os.path.join(cal.state_dir, "auto-ledger.json")).st_mode & 0o077 == 0


def test_the_same_bind_read_again_is_signed_once_and_another_bind_for_the_ask_is_a_replay(cal):
    _auto(cal)
    entry = _entry(cal)
    _put(cal, entry)
    DS.cosign(cal.dir, NOW, state_dir=cal.state_dir)
    os.unlink(os.path.join(cal.dir, "days", "auto", "ak_1.json"))
    assert DS.cosign(cal.dir, NOW + 1000, state_dir=cal.state_dir) == {"signed": 0, "refused": {}, "expired": 0}
    assert _out(cal)["obj"] == entry["bind"]["obj"]                       # written again, counted once
    led = json.load(open(os.path.join(cal.state_dir, "auto-ledger.json"), encoding="utf-8"))
    assert len(led["ledger"]["released"]) == 1
    _put(cal, _entry(cal, obj_over={"at": NOW + 1}))
    assert DS.cosign(cal.dir, NOW + 2000, state_dir=cal.state_dir)["refused"] == {"replay": 1}
    assert _out(cal)["obj"] == entry["bind"]["obj"]


def test_a_co_signature_goes_a_day_after_its_release_moment(cal):
    _auto(cal)
    _put(cal, _entry(cal))
    DS.cosign(cal.dir, NOW, state_dir=cal.state_dir)
    os.unlink(os.path.join(cal.dir, "check-in", "auto", "ak_1.json"))
    stray = os.path.join(cal.dir, "days", "auto", "ak_x.json")
    RD.write_json(stray, {"obj": {}, "sig": "", "by": "day-signer"})     # nothing in the ledger signed it
    later = NOW + HOUR + 24 * HOUR
    assert DS.cosign(cal.dir, later, state_dir=cal.state_dir)["expired"] == 1 and _out(cal) is not None
    assert not os.path.exists(stray)
    assert DS.cosign(cal.dir, later + 1, state_dir=cal.state_dir)["expired"] == 1 and _out(cal) is None


def _revoked(cal):
    cal.w.commit("askers", "asker.revoke", ASKER, {"asker": ASKER, "cred_sha256": None})


def _flip(entry, path, value):
    e = json.loads(json.dumps(entry))
    o = e
    for k in path[:-1]:
        o = o[k]
    o[path[-1]] = value
    return e


REFUSALS = ["extra_field", "another_ask_name", "card_kind", "bind_by_day_signer", "obj_extra_field", "obj_other_ask",
            "parse_other_ask", "parse_other_asker", "to_other_person", "to_other_channel", "unconfirmed_cred",
            "no_ask_lang", "no_approved", "row_by_another", "other_body", "at_after_slot", "at_in_the_future",
            "slot_far_off", "slot_long_past", "stale_rows", "not_json",
            # these change the chains, so they come last; once suspended, every voiding code still wins
            "asker_suspended", "suspended_other_body", "undone", "asker_revoked", "stopped"]


def _refusal(cal, good, case):
    w = cal.w
    obj = good["bind"]["obj"]
    now, code = NOW, "auto_bind"
    if case == "extra_field":
        e = {**good, "note": 1}
    elif case == "another_ask_name":
        e = _flip(good, ("item", "ask"), "ak_2")
    elif case == "card_kind":
        e, code = {**good, "bind": w.signed("desk-core", "card", obj)}, "bad_component_signature"
    elif case == "bind_by_day_signer":
        e, code = {**good, "bind": w.signed("day-signer", "bind", obj)}, "wrong_signer"
    elif case == "obj_extra_field":
        e = {**good, "bind": w.signed("desk-core", "bind", {**obj, "note": 1})}
    elif case == "obj_other_ask":
        e = {**good, "bind": w.signed("desk-core", "bind", {**obj, "ask": "ak_2"})}
    elif case == "parse_other_ask":
        e = _entry(cal, item_over={"parse": w.parse("ab" * 32, RANGE, asker=ASKER, cred_sha256=CRED,
                                                    ask_lang="en", ask_tz="UTC")})
    elif case == "parse_other_asker":
        e = _entry(cal, parse_kw={"asker": "as_lee"})
    elif case == "to_other_person":
        e = _entry(cal, obj_over={"to": {**TO, "person": OTHER}})
    elif case == "to_other_channel":
        e = _entry(cal, obj_over={"to": {**TO, "channel": "group"}})
    elif case == "unconfirmed_cred":
        e, code = _entry(cal, parse_kw={"cred_sha256": "c9" * 32}), "unconfirmed"
    elif case == "no_ask_lang":
        e = _entry(cal, parse_kw={"ask_lang": None})
    elif case == "no_approved":
        e, code = _entry(cal, item_over={"approved": None}), "first_ask"
    elif case == "row_by_another":
        rows = [dict(r) for r in good["item"]["rows"]]
        rows[0] = w.signed("desk-core", "row", rows[0]["obj"])           # neither the day signer nor desk-export
        e, code = _flip(good, ("item", "rows"), rows), "wrong_signer"
    elif case == "other_body":
        e = _entry(cal, body="Alex is free all week.")
    elif case == "at_after_slot":
        e = _entry(cal, item_over={"slot_at": NOW + 60_000}, obj_over={"at": NOW + 120_000})   # within the skew
    elif case == "at_in_the_future":
        e = _entry(cal, item_over={"slot_at": NOW + 2 * HOUR}, obj_over={"at": NOW + 6 * 60 * 1000})
    elif case == "slot_far_off":
        e = _entry(cal, item_over={"slot_at": NOW + 25 * HOUR})
    elif case == "slot_long_past":
        e = _entry(cal, item_over={"slot_at": NOW - 25 * HOUR}, obj_over={"at": NOW - 26 * HOUR})
    elif case == "stale_rows":
        e, code, now = good, "stale", NOW + 3 * HOUR
    elif case == "not_json":
        e, code = None, "malformed"
    elif case == "asker_suspended":
        e, code = good, "asker_suspended"
        w.commit("askers", "asker.suspend", ASKER, {"asker": ASKER, "on": True})
    elif case == "suspended_other_body":
        e = _entry(cal, body="Alex is free all week.")
    elif case == "undone":
        e, code = good, "replay"
        w.commit("release", "asks.undo", "undo:ak_1", {"ask": "ak_1"})
    elif case == "asker_revoked":
        e, code = good, "asker_revoked"
        _revoked(cal)
    else:
        e, code = good, "stopped"
        w.commit("release", "stop.all", "stop", {"on": True})
    return e, code, now


def test_the_day_signer_writes_nothing_for_an_answer_it_refuses(cal):
    """One refusal per thing it checks (PROTOCOL.md §10 "The day signer's co-signature"); none spends a budget."""
    _auto(cal)
    good = _entry(cal)
    path = os.path.join(cal.dir, "check-in", "auto", "ak_1.json")
    for case in REFUSALS:
        e, code, now = _refusal(cal, good, case)
        if e is None:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            open(path, "w").write("{not json")
        else:
            _put(cal, e)
        got = DS.cosign(cal.dir, now, state_dir=cal.state_dir)
        assert got == {"signed": 0, "refused": {code: 1}, "expired": 0}, case
        assert _out(cal) is None and not os.path.exists(os.path.join(cal.state_dir, "auto-ledger.json")), case


def test_a_day_signer_whose_key_the_owner_did_not_enrol_co_signs_nothing(cal):
    """A new key (the old one lost, or a stranger's) is not the enrolled day signer: no pass runs at all."""
    _auto(cal)
    _put(cal, _entry(cal))
    os.unlink(os.path.join(cal.dir, "keys", DS.NAME, "key"))
    with pytest.raises(RD.NotReady):
        DS.cosign(cal.dir, NOW, state_dir=cal.state_dir)
    assert _out(cal) is None and not os.path.exists(os.path.join(cal.state_dir, "auto-ledger.json"))


def test_the_day_signer_trusts_its_own_head_only_under_its_enrolled_key(cal):
    """cosign reads days/head.json back from disk, so it verifies it as any reader would: a head under another key,
    or one whose signature no longer matches its obj, is no head, and nothing is fresh against it."""
    import compkey
    _auto(cal)
    _put(cal, _entry(cal))
    p = os.path.join(cal.dir, "days", "head.json")
    good = json.load(open(p, encoding="utf-8"))
    forged = compkey.sign_obj(P.new_key(), DS.NAME, "head", good["obj"])  # the same head, a key never enrolled
    sig = bytearray(P.unb64u(good["sig"]))
    sig[-1] ^= 1
    flipped = {**good, "sig": P.b64u(bytes(sig))}                          # the enrolled key's head, one bit off
    for bad in (forged, flipped):
        RD.write_json(p, bad)
        assert DS.cosign(cal.dir, NOW, state_dir=cal.state_dir) == {"signed": 0, "refused": {}, "expired": 0}
        assert _out(cal) is None and not os.path.exists(os.path.join(cal.state_dir, "auto-ledger.json"))
    RD.write_json(p, good)
    assert DS.cosign(cal.dir, NOW, state_dir=cal.state_dir)["signed"] == 1


def _ledger(cal):
    return json.load(open(os.path.join(cal.state_dir, "auto-ledger.json"), encoding="utf-8"))


def test_an_ask_the_ledger_already_counted_is_a_replay_even_after_its_bind_was_pruned(cal):
    _auto(cal)
    led = DS.AutoLedger(cal.state_dir)
    led.ledger.asks["ak_1"] = NOW - HOUR
    led.save()
    _put(cal, _entry(cal))
    assert DS.cosign(cal.dir, NOW, state_dir=cal.state_dir)["refused"] == {"replay": 1} and _out(cal) is None


def test_the_ledger_forgets_a_bind_a_month_after_its_release_moment_and_never_re_signs_past_its_window(cal):
    _auto(cal)
    _put(cal, _entry(cal))
    DS.cosign(cal.dir, NOW, state_dir=cal.state_dir)
    os.unlink(os.path.join(cal.dir, "days", "auto", "ak_1.json"))
    past = NOW + HOUR + DS.AUTO_KEEP_MS + 1                              # the same bind, past its keep window
    assert DS.cosign(cal.dir, past, state_dir=cal.state_dir)["refused"] == {} and _out(cal) is None
    assert "ak_1" in _ledger(cal)["binds"]
    os.unlink(os.path.join(cal.dir, "check-in", "auto", "ak_1.json"))
    DS.cosign(cal.dir, NOW + HOUR + DS.LEDGER_KEEP_MS + 1, state_dir=cal.state_dir)
    assert _ledger(cal)["binds"] == {}


def test_the_budget_is_spent_before_the_co_signature_is_written(cal, monkeypatch):
    """A crash between the two leaves the days counted and no co-signature; the next pass writes it, counted once."""
    _auto(cal)
    _put(cal, _entry(cal))
    real = DS.RD.write_json

    def fail(path, obj):
        if path.endswith(os.path.join("auto", "ak_1.json")):
            raise OSError("disk full")
        real(path, obj)
    monkeypatch.setattr(DS.RD, "write_json", fail)
    assert DS.cosign(cal.dir, NOW, state_dir=cal.state_dir) == {"signed": 0, "refused": {"io": 1}, "expired": 0}
    assert "ak_1" in _ledger(cal)["binds"] and len(_ledger(cal)["ledger"]["released"]) == 1 and _out(cal) is None
    monkeypatch.setattr(DS.RD, "write_json", real)
    assert DS.cosign(cal.dir, NOW + 1000, state_dir=cal.state_dir)["refused"] == {}
    assert _out(cal) is not None and len(_ledger(cal)["ledger"]["released"]) == 1


def test_a_co_signature_written_again_passes_every_check_again(cal):
    """The re-sign path (the co-signature's file gone, the same bind) relaxes only the replay of its own ask: a
    suspension or a revoked approval key since blocks it."""
    from release_world import key
    _auto(cal)
    w = cal.w
    tablet = key("w:tablet")
    kid = P.key_id(P.pub_of(tablet))
    w.commit("approvers", "approver.add", kid, {"key": kid, "pub": P.pub_of(tablet), "kind": "hardware"})
    _accept(cal)
    DS.run(cal.dir, NOW, state_dir=cal.state_dir)
    entry = _entry(cal, item_over={"approved": w.approved(TO, signer=tablet)})
    _put(cal, entry)
    assert DS.cosign(cal.dir, NOW, state_dir=cal.state_dir)["signed"] == 1
    target = os.path.join(cal.dir, "days", "auto", "ak_1.json")
    os.unlink(target)
    w.commit("askers", "asker.suspend", ASKER, {"asker": ASKER, "on": True})
    assert DS.cosign(cal.dir, NOW + 1000, state_dir=cal.state_dir)["refused"] == {"asker_suspended": 1}
    assert _out(cal) is None
    w.commit("askers", "asker.suspend", ASKER, {"asker": ASKER, "on": False})
    w.commit("approvers", "approver.revoke", kid, {"key": kid})
    assert DS.cosign(cal.dir, NOW + 2000, state_dir=cal.state_dir)["refused"] == {"first_ask": 1}
    assert _out(cal) is None and len(_ledger(cal)["ledger"]["released"]) == 1


def test_a_check_in_file_taken_back_mid_pass_is_skipped_and_the_pass_goes_on(cal, monkeypatch):
    _auto(cal)
    _put(cal, _entry(cal))
    real = DS.auto_requests
    monkeypatch.setattr(DS, "auto_requests", lambda d: [("ak_0", os.path.join(d, "check-in", "auto", "ak_0.json"))]
                        + real(d))
    assert DS.cosign(cal.dir, NOW, state_dir=cal.state_dir) == {"signed": 1, "refused": {}, "expired": 0}


def test_one_writer_at_a_time_and_only_the_service_co_signs(cal, monkeypatch):
    """M2: the ledger is read and written whole, so cosign and run hold day-signer/.lock, exclusively; and only
    --serve co-signs: a one-shot run beside the service never does. No timing: each pass stops inside the lock on an
    Event the test holds, and while it is there no other taker, exclusive or shared, gets the lock."""
    import fcntl
    import threading
    _auto(cal)
    _put(cal, _entry(cal))
    lock = os.path.join(cal.state_dir, ".lock")
    for inner, outer in (("_cosign", lambda: DS.cosign(cal.dir, NOW, state_dir=cal.state_dir)),
                         ("_run", lambda: DS.run(cal.dir, NOW, state_dir=cal.state_dir))):
        inside, release, done = threading.Event(), threading.Event(), []
        monkeypatch.setattr(DS, inner, lambda *a, **k: (inside.set(), release.wait(60), done.append(1)))
        t = threading.Thread(target=outer)
        t.start()
        fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            assert inside.wait(60), inner                          # the pass is inside the lock now
            for mode in (fcntl.LOCK_EX, fcntl.LOCK_SH):
                with pytest.raises(BlockingIOError):
                    fcntl.flock(fd, mode | fcntl.LOCK_NB)           # a second pass cannot get in, nor a reader
        finally:
            release.set()
            t.join(60)
        assert done == [1] and not t.is_alive(), inner
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)              # and the pass let go of it when it ended
        os.close(fd)
    calls = []
    monkeypatch.setattr(DS, "run", lambda *a, **k: {"people": 0, "flags": 0, "export_seq": 0})
    monkeypatch.setattr(DS, "cosign", lambda *a, **k: calls.append(1))
    assert DS.main(["--circles", cal.dir]) == 0 and calls == []


def _resign_setup(cal):
    _auto(cal)
    _put(cal, _entry(cal))
    assert DS.cosign(cal.dir, NOW, state_dir=cal.state_dir)["signed"] == 1
    os.unlink(os.path.join(cal.dir, "days", "auto", "ak_1.json"))


def test_a_re_sign_counts_its_own_days_once_so_a_budget_it_filled_exactly_still_holds(cal, monkeypatch):
    """The re-sign is checked against the ledger without its own bind (_without), not against the ledger that
    already counts it."""
    _resign_setup(cal)
    led = DS.AutoLedger(cal.state_dir)
    days = led.binds["ak_1"]["days"]
    assert len(led.ledger.released) == 1 and DS._without(led, led.binds["ak_1"]).released == []
    assert len(led.ledger.released) == 1                                   # a copy, not the ledger
    real = S.ReleaseState.budget
    monkeypatch.setattr(S.ReleaseState, "budget", lambda self, p, circle=None: {**real(self, p, circle),
                                                                                  "days_month": days, "gate_share": 100})
    r = DS.cosign(cal.dir, NOW + 1000, state_dir=cal.state_dir)
    assert r["refused"] == {} and _out(cal) is not None


def test_a_re_sign_of_an_ask_the_owner_took_back_since_is_refused(cal):
    """Only the ledger half of the replay rule is relaxed for a re-sign: asks.undo still holds."""
    _resign_setup(cal)
    cal.w.commit("release", "asks.undo", "undo:ak_1", {"ask": "ak_1"})
    r = DS.cosign(cal.dir, NOW + 1000, state_dir=cal.state_dir)
    assert r["refused"] == {"replay": 1} and _out(cal) is None


def test_a_deeply_nested_check_in_file_costs_one_entry_not_the_pass(cal):
    """json raises RecursionError on deep nesting: counted as malformed, and the other entries still go."""
    _auto(cal)
    _put(cal, _entry(cal))
    with open(os.path.join(cal.dir, "check-in", "auto", "ak_0.json"), "w") as f:
        f.write("[" * 200000 + "]" * 200000)
    r = DS.cosign(cal.dir, NOW, state_dir=cal.state_dir)
    assert r["signed"] == 1 and r["refused"] == {"malformed": 1} and _out(cal) is not None


def test_the_service_beats_co_signs_and_recomputes_on_a_change(cal, tmp_path, monkeypatch):
    """`--serve`: a pass co-signs and touches the heartbeat; a full run comes first, again after RECOMPUTE_S, and at
    once when log/ changes. `--check` passes only while the heartbeat is younger than HEARTBEAT_MAX_S."""
    _auto(cal)
    _put(cal, _entry(cal))
    runs, passes = [], []
    monkeypatch.setattr(DS, "run", lambda d, *a, **k: runs.append(1) or
                        {"people": 0, "flags": 0, "export_seq": 0})
    monkeypatch.setattr(DS, "cosign", lambda d, *a, **k: passes.append(1) or
                        {"signed": 0, "refused": {}, "expired": 0})
    t = [0.0]
    beat = str(tmp_path / "heartbeat")
    script = {2: lambda: cal.w.commit("release", "owner.name", "owner.name", {"name": "Alex", "lang": "de"})}

    def sleep(s):
        t[0] += s
        script.get(len(passes), lambda: None)()
    DS.serve(cal.dir, beat, stop=lambda: len(passes) >= 7 or t[0] > 100, sleep=sleep, clock=lambda: t[0],
             poll_s=5, recompute_s=20)
    assert len(passes) == 7
    assert len(runs) == 3              # the start, the change after pass 2, and 20 s after that (t=30)
    assert DS.heartbeat_ok(beat) and DS.main(["--check", beat]) == 0
    old = os.stat(beat).st_mtime - DS.HEARTBEAT_MAX_S - 1
    os.utime(beat, (old, old))
    assert not DS.heartbeat_ok(beat) and DS.main(["--check", beat]) == 1
    assert DS.main(["--check", str(tmp_path / "none")]) == 1


@pytest.mark.parametrize("tz,fetched,last,evening", [
    ("UTC", "2027-01-11T09:00:00+00:00", "2027-01-17", "2027-01-18T20:00:00Z"),
    ("UTC", "2027-01-11T06:30:00+00:00", "2027-01-17", "2027-01-18T20:00:00Z"),                  # some hours old
    ("Pacific/Auckland", "2027-01-11T09:00:00+00:00", "2027-01-17", "2027-01-18T22:30:00+13:00"),
    ("America/Los_Angeles", "2027-01-11T07:30:00+00:00", "2027-01-16", "2027-01-17T23:45:00-08:00"),   # still Sunday there
])
def test_the_table_ends_with_the_last_day_the_fetch_covers_whole(cal, tz, fetched, last, evening):
    """The main instance's export ends seven days after it began, in the middle of a day, and its hour depends on the
    owner's home zone: an evening event on that day is not in it, so that day must have no row rather than say "free"."""
    cal.ready()
    cal.events = [ev("e1", "2027-01-12T08:00:00Z", "2027-01-12T12:00:00Z")]
    cal.w.commit("changes", "home.set", "home", {"sha": cal.w.content(json.dumps({"tz": tz, "days": {}}))})
    covers = int((dt.datetime.fromisoformat(fetched) + dt.timedelta(days=7)).timestamp() * 1000)
    assert dt.datetime.fromisoformat(evening.replace("Z", "+00:00")).timestamp() * 1000 > covers    # so it is not in it
    out = DS.compute(cal.w.state(), cal.dir, cal.cals, cal.events, {}, NOW, until="2027-03-01", covers_to=covers)
    days = [r["date"] for r in out["people"][PERSON]["days"]]
    assert days[-1] == last and out["last"].isoformat() == last
    assert dt.datetime.fromisoformat(evening.replace("Z", "+00:00")).astimezone(DS.ZoneInfo(tz)).date().isoformat() > last


@pytest.mark.parametrize("covers,last", [
    ("2027-03-28T21:59:00+00:00", "2027-03-27"),     # Berlin loses an hour on the 28th: it ends at 22:00 UTC
    ("2027-03-28T22:00:00+00:00", "2027-03-28"),
    ("2027-10-31T22:59:00+00:00", "2027-10-30"),     # and gains one on 31 October: it ends at 23:00 UTC
    ("2027-10-31T23:00:00+00:00", "2027-10-31"),
])
def test_the_last_whole_day_across_a_clock_change(covers, last):
    at = int(dt.datetime.fromisoformat(covers).timestamp() * 1000)
    assert DS.last_whole_day(at, DS.ZoneInfo("Europe/Berlin")).isoformat() == last


def test_a_run_signs_no_day_past_the_fetch_s_own_end(cal):
    """The whole way: calendars.json's covers_to to the signed rows and the manifest the senders and desk-core read."""
    cal.ready()
    cal.events = [ev("e1", "2027-01-12T08:00:00Z", "2027-01-12T13:00:00Z")]
    cal.write_calendar()
    p = os.path.join(cal.dir, "calendar", "calendars.json")
    with open(p, encoding="utf-8") as f:
        meta = json.load(f)
    RD.write_json(p, {**meta, "covers_to": NOW + 7 * 24 * HOUR})
    with pytest.raises(RD.NotReady):                                     # first start: no marks yet
        DS.run(cal.dir, NOW - 2 * HOUR, state_dir=cal.state_dir)
    st = cal.w.state()
    cal.w.commit("release", "heads.accept", "heads.accept",
                 {"heads": st.heads, "seqs": {c: st.seq(c) for c in P.CHAINS}})
    DS.run(cal.dir, NOW, state_dir=cal.state_dir)
    rows = sorted(n for n in os.listdir(os.path.join(cal.dir, "days", PERSON)) if n.startswith("2027-"))
    assert rows[-1] == "2027-01-17.json" and len(rows) == 7
    with open(os.path.join(cal.dir, "days", PERSON, "manifest.json"), encoding="utf-8") as f:
        assert json.load(f)["obj"]["to"] == "2027-01-17"


# ------------------------------------------------------------------------------------------------ his days
# the his-days statement (frontdesk/hisdays.py; tests/test_circles_his_days.py has the decided cases)

ASK_ID, TOKYO_ASK = "ak_tokyo", {"text": "Is Alex free on Wednesday?", "owner_only": False, "lang": "en",
                                 "tz": "Asia/Tokyo"}
MIN = 60_000
WEDNESDAY = [{"intent": "availability", "range": {"from": "2027-01-13", "to": "2027-01-13"}, "slot": None,
              "topic": None}]


def _home(cal, tz):
    cal.w.commit("changes", "home.set", "home", {"sha": cal.w.content(json.dumps({"tz": tz, "days": {}}))})


def _ready(cal, tz="Europe/Berlin"):
    _home(cal, tz)
    cal.ready()
    cal.write_calendar()


def _run(cal, now=NOW) -> dict:
    """A run of the day signer once the owner has signed the current heads."""
    _accept(cal)
    return DS.run(cal.dir, now, state_dir=cal.state_dir)


def _parse(cal, asks=WEDNESDAY, signer="desk-llm-proxy", **kw):
    p = cal.w.parse(P.ask_sha256(TOKYO_ASK), asks, **{"asker": "as_kim", "cred_sha256": "c1" * 32, "ask_lang": "en",
                                                      "ask_tz": "Asia/Tokyo", **kw})
    return cal.w.signed(signer, "parse", p["obj"]) if signer != "desk-llm-proxy" else p


def _request(cal, parse, ask=ASK_ID, **over):
    d = os.path.join(cal.dir, "check-in", "hisdays")
    os.makedirs(d, exist_ok=True)
    RD.write_json(os.path.join(d, f"{ask}.json"), {"person": PERSON, "ask": ask, "asked_at": NOW - 2 * HOUR,
                                                    "reading": {"parse": parse}, **over})


def _statement(cal, ask=ASK_ID, person=PERSON):
    p = os.path.join(cal.dir, "days", "hisdays", f"{person}_{ask}.json")
    if not os.path.exists(p):
        return None
    with open(p, encoding="utf-8") as f:
        signed = json.load(f)
    return S._signed(signed, "hisdays", S.release_state(cal.w.state()), "day-signer")


def test_the_day_signer_states_his_days_from_the_reading_it_verified(cal):
    """A question from Tokyo about Wednesday: his Wednesday in Berlin, said as his, his Tuesday left out. The
    statement is the one every sender takes for this question (hisdays_code), and it goes when the request goes."""
    _ready(cal)
    parse = _parse(cal)
    _request(cal, parse)
    assert _run(cal)["statements"] == 1
    obj = _statement(cal)
    assert obj["parts"] == [{"n": 0, "dates": ["2027-01-13"], "cut": {}, "dropped": ["2027-01-12"],
                             "name_place": True, "whole": False, "reason": None}]
    question = {"ask": ASK_ID, "ask_sha256": P.ask_sha256(TOKYO_ASK), "asked_at": NOW - 2 * HOUR, "tz": "Asia/Tokyo"}
    reading = {"kind": "proxy", "sha256": P.dhash(parse["obj"])}
    assert S.hisdays_code(obj, question, PERSON, reading, ["availability"]) == "ok"
    os.unlink(os.path.join(cal.dir, "check-in", "hisdays", f"{ASK_ID}.json"))
    _run(cal)
    assert _statement(cal) is None


@pytest.mark.parametrize("asked, tz", [
    ({"intent": "availability", "range": {"from": "9999-12-30", "to": "9999-12-31"}, "slot": None, "topic": None},
     "Asia/Tokyo"),
    ({"intent": "meeting_request", "range": None, "slot": {"start": "9999-12-31T10:00", "minutes": 60},
      "topic": None}, "Asia/Tokyo"),
    ({"intent": "availability", "range": {"from": "0001-01-01", "to": "0001-01-01"}, "slot": None, "topic": None},
     "America/New_York")])                       # his first date is then the very first one, and he has a country
def test_a_question_at_the_calendar_s_end_stops_no_statement(cal, asked, tz):
    """A reading about the first or last days Python can hold (one the proxy no longer signs, signed before it
    refused them): the day signer refuses that one request and states the others, run after run."""
    _ready(cal)
    edge = _parse(cal, [asked], ask_tz=tz)
    with pytest.raises(S.Refusal, match="bad_parse"):           # refused as a reading, before any of his days
        S.check_parse(edge["obj"]["parse"])
    _request(cal, edge, ask="ak_edge")
    _request(cal, _parse(cal))
    for _ in range(2):
        assert _run(cal)["statements"] == 1
        assert _statement(cal, "ak_edge") is None and _statement(cal)["parts"][0]["dates"] == ["2027-01-13"]


def test_desk_core_cannot_tell_the_day_signer_another_zone_or_time(cal):
    """The zone and the time come from the signed reading alone: a request that names others changes nothing."""
    _ready(cal)
    _request(cal, _parse(cal), asked_at=NOW - 30 * HOUR, asker_tz="Europe/Berlin", tz="Europe/Berlin")
    _run(cal)
    obj = _statement(cal)
    assert obj["asked_at"] == NOW - 2 * HOUR and obj["asker_tz"] == "Asia/Tokyo"
    assert obj["parts"][0]["name_place"] is True


@pytest.mark.parametrize("how", ["another signer", "changed after signing", "another question", "for another person"])
def test_no_statement_from_a_reading_the_proxy_did_not_sign_for_it(cal, how):
    _ready(cal)
    parse = _parse(cal, signer="desk-core") if how == "another signer" else _parse(cal)
    if how == "changed after signing":
        parse = {**parse, "obj": {**parse["obj"], "ask_tz": "Europe/Berlin"}}
    if how == "another question":
        _request(cal, parse, ask="ak_other")
        os.rename(os.path.join(cal.dir, "check-in", "hisdays", "ak_other.json"),
                  os.path.join(cal.dir, "check-in", "hisdays", f"{ASK_ID}.json"))
    elif how == "for another person":
        _request(cal, parse, person="pe_nobody")
    else:
        _request(cal, parse)
    assert _run(cal)["statements"] == 0
    assert _statement(cal) is None and _statement(cal, person="pe_nobody") is None


def test_a_reading_made_before_the_update_counts_for_its_own_question_only(cal):
    """A reading with no `asked_at` (made before the field came) stands for desk-core's time of the question when it
    was made at most 5 minutes before it, as the senders take it; an older one stands for no question."""
    _ready(cal)
    parse = _parse(cal)
    old = cal.w.signed("desk-llm-proxy", "parse", {k: v for k, v in parse["obj"].items() if k != "asked_at"})
    _request(cal, old, asked_at=NOW + 4 * MIN)
    _run(cal)
    assert _statement(cal)["asked_at"] == NOW + 4 * MIN
    _request(cal, old, asked_at=NOW + 6 * MIN)
    _run(cal)
    assert _statement(cal) is None


def test_every_part_that_tells_days_has_an_entry_in_order(cal):
    """A meeting is all in his parts of the day or not answered; a part with no dates has no draft; a part that
    tells no days has no entry (the senders check exactly these)."""
    _ready(cal)
    asks = [{"intent": "recommendation", "range": None, "slot": None, "topic": None},
            {"intent": "meeting_request", "range": None, "slot": {"start": "2027-01-14T03:00", "minutes": 60},
             "topic": None},                                           # 19:00 his Wednesday
            {"intent": "whereabouts", "range": None, "slot": None, "topic": None}]
    _request(cal, _parse(cal, asks))
    _run(cal)
    parts = _statement(cal)["parts"]
    assert [p["n"] for p in parts] == [1, 2]
    assert parts[0]["dates"] == ["2027-01-13"] and parts[0]["reason"] is None and parts[0]["name_place"] is False
    assert parts[1]["reason"] == "no_range" and parts[1]["dates"] == []
    asks[1]["slot"] = {"start": "2027-01-14T06:30", "minutes": 60}     # 22:30 his time: half of it at night
    _request(cal, _parse(cal, asks))
    _run(cal)
    assert _statement(cal)["parts"][0]["reason"] == "night"


def test_no_place_is_named_where_his_country_has_several_clocks_or_none(cal):
    """Home in Madrid (the Canaries an hour behind) or in UTC (no country): the Tokyo Wednesday can't be told as his."""
    for tz in ("Europe/Madrid", "UTC"):
        _ready(cal, tz)
        _request(cal, _parse(cal))
        _run(cal)
        assert _statement(cal)["parts"][0]["reason"] == "two_days", tz


@pytest.mark.parametrize("contours", [("ct_open",), ("ct_never",)])
def test_a_day_he_is_away_is_not_told_as_his(cal, contours):
    """A trip the circle sees, or one it may not see: either way the day is not said to be in Germany."""
    _ready(cal)
    _trip(cal, "2027-01-25", "2027-01-27", contours=contours)
    asks = [{"intent": "availability", "range": {"from": "2027-01-26", "to": "2027-01-26"}, "slot": None,
             "topic": None}]
    _request(cal, _parse(cal, asks))
    _run(cal)
    assert _statement(cal)["parts"][0]["reason"] == "away"


def test_a_day_row_names_his_country_only_where_it_may(cal):
    _ready(cal)
    _trip(cal, "2027-01-25", "2027-01-27")
    out = cal.compute()
    assert cal.day(out, PERSON, "2027-01-13")["place"] == {"country": "DE"}
    assert cal.day(out, PERSON, "2027-01-26")["place"] is None          # on a trip
    assert cal.day(out, OTHER, "2027-01-13")["place"] is None           # a circle that may not know where he is
    for tz in ("Europe/Madrid", "UTC"):
        _home(cal, tz)
        assert cal.day(cal.compute(), PERSON, "2027-01-13")["place"] is None, tz


def _at(tz, y, m, d, h, mi=0):
    return int(dt.datetime(y, m, d, h, mi, tzinfo=DS.ZoneInfo(tz)).timestamp() * 1000)


def test_the_manifest_keeps_his_yesterday_for_one_slot(cal):
    """Just after his midnight yesterday's row is still signed, and the manifest keeps it until 00:35; `from` is his
    today. At 00:35 it is gone."""
    _ready(cal, "UTC")
    cal.write_calendar(now=_at("UTC", 2027, 1, 11, 0, 20))
    _run(cal, _at("UTC", 2027, 1, 11, 0, 20))
    with open(os.path.join(cal.dir, "days", PERSON, "manifest.json"), encoding="utf-8") as f:
        m = json.load(f)["obj"]
    assert m["from"] == "2027-01-11" and m["kept"] == {"date": "2027-01-10", "until": _at("UTC", 2027, 1, 11, 0, 35)}
    assert os.path.exists(os.path.join(cal.dir, "days", PERSON, "2027-01-10.json"))
    out = cal.compute(now=_at("UTC", 2027, 1, 11, 0, 35))
    assert out["kept"] is None and out["people"][PERSON]["days"][0]["date"] == "2027-01-11"


def test_the_kept_slot_counts_from_his_midnight_after_a_short_day(cal):
    """The night after the clocks go forward his Sunday had 23 hours: his Monday's 00:20 still keeps Sunday."""
    _ready(cal)
    out = cal.compute(now=_at("Europe/Berlin", 2027, 3, 29, 0, 20))
    assert out["kept"] == {"date": "2027-03-28", "until": _at("Europe/Berlin", 2027, 3, 29, 0, 35)}
    assert out["people"][PERSON]["days"][0]["date"] == "2027-03-28"
    assert out["people"][PERSON]["days"][1]["date"] == "2027-03-29"


def test_the_statement_is_signed_fresh_like_every_row(cal):
    _ready(cal)
    _request(cal, _parse(cal))
    _run(cal)
    obj = _statement(cal)
    with open(os.path.join(cal.dir, "days", PERSON, "manifest.json"), encoding="utf-8") as f:
        m = json.load(f)["obj"]
    assert {k: obj[k] for k in ("export_seq", "heads", "not_after")} == {k: m[k] for k in
                                                                         ("export_seq", "heads", "not_after")}
    assert obj["id"] == f"h:{PERSON}:{ASK_ID}" and obj["at"] == NOW


def test_a_his_days_request_wakes_the_day_signer(cal):
    """desk-core's request is answered at the next poll, not at the next recompute a quarter of an hour on."""
    key = DS._watch_key(cal.dir)
    _request(cal, _parse(cal))
    assert DS._watch_key(cal.dir) != key


def test_a_trip_goes_through_one_circle_that_has_its_part_on_at_that_circles_whereabouts(cal):
    """Circles are independent sets. Someone in a circle that tells where he is but has the trip's part off, and in
    one that has the part on but tells nothing of where he is, gets no trip: its days are plain busy. Once a circle
    of theirs has both, the trip goes at the finest whereabouts of a circle that lets it go alone, not the union's."""
    cal.w.commit("release", "contours.set", "contours", {"contours": [
        {"id": c, "version": 1, "never_out": False, "quotable_ok": False, "separate_storage": False,
         "deleted": False} for c in ("ct_open", "ct_work")]})
    cal.ready()
    _trip(cal, "2027-01-25", "2027-01-27", contours=("ct_work",))
    cal.w.commit("release", "policy.set", f"policy:{CIRCLE2}", {
        "circle": CIRCLE2, "contours": ["ct_work"], "trip_lead_days": 3, "quotes_auto": False,
        "intents": {"availability": "free_busy_travel_day"}})
    cal.w.commit("release", "circle.members", f"members:{CIRCLE2}", {"circle": CIRCLE2, "people": [OTHER, PERSON]})
    out = cal.compute()
    assert out["people"][PERSON]["pol"]["where"] == "country" and "ct_work" in out["people"][PERSON]["pol"]["contours"]
    assert not out["people"][PERSON]["trips"] and cal.day(out, PERSON, "2027-01-26")["state"] == "busy"
    cal.w.commit("release", "policy.set", f"policy:{CIRCLE}", {
        "circle": CIRCLE, "contours": ["ct_open"], "trip_lead_days": 3, "quotes_auto": False,
        "intents": {"availability": "segments", "whereabouts": "city"}})
    cal.w.commit("release", "policy.set", f"policy:{CIRCLE2}", {
        "circle": CIRCLE2, "contours": ["ct_work"], "trip_lead_days": 3, "quotes_auto": False,
        "intents": {"availability": "free_busy_travel_day", "whereabouts": "country"}})
    out = cal.compute()
    [trip] = out["people"][PERSON]["trips"]
    assert (trip["precision"], trip["city"]) == ("country", None)          # CIRCLE's city never carries ct_work
    assert cal.day(out, PERSON, "2027-01-26")["state"] == "travel"


def test_clock_hours_need_the_segments_and_the_city_from_one_circle(cal):
    """Circles are independent sets: tc_seg tells the segments and nothing of where he is, tc_city his city and only
    free or busy. Neither gives hours alone, and someone in both gets none either: the union has segments and the city,
    but no one circle does. A circle that tells both gives them."""
    cal.w.commit("release", "policy.set", "policy:tc_seg", {
        "circle": "tc_seg", "contours": ["ct_open"], "trip_lead_days": 3, "intents": {"availability": "segments"}})
    cal.w.commit("release", "policy.set", "policy:tc_city", {
        "circle": "tc_city", "contours": [], "trip_lead_days": 3,
        "intents": {"availability": "free_busy_day", "whereabouts": "city"}})
    cal.w.commit("release", "circle.members", "members:tc_seg", {"circle": "tc_seg", "people": ["pe_finn", "pe_ivy"]})
    cal.w.commit("release", "circle.members", "members:tc_city", {"circle": "tc_city", "people": ["pe_gus", "pe_ivy"]})
    cal.ready()
    out = cal.compute()
    for person in ("pe_finn", "pe_gus", "pe_ivy"):
        assert not any(r["times"] or r["local"] for r in out["people"][person]["days"]), person
    assert cal.day(out, "pe_ivy", "2027-01-12")["segs"] is not None                  # the segments themselves go
    cal.w.commit("release", "policy.set", "policy:tc_seg", {
        "circle": "tc_seg", "contours": ["ct_open"], "trip_lead_days": 3,
        "intents": {"availability": "segments", "whereabouts": "city"}})
    out = cal.compute()
    assert all(r["times"] and r["local"] for r in out["people"]["pe_ivy"]["days"] if r["segs"])


@pytest.mark.parametrize("form", ["old", "set2", "empty"])
def test_someone_on_blocked_and_in_another_circle_gets_no_rows(cal, form):
    """A list that blocks (sender.blocked_by): Dana is in Friends, which shares her days and country, and on Blocked's
    list (an old move that never re-signed the list it left), signed with the marker `blocked: true` or an old-form
    record that shares nothing. The day signer signs her nothing: no day, no trip, no manifest, as for someone in no
    circle. Eve, in a circle of her own, is untouched; off Blocked's list, Dana's rows come back. A policy.set2 with
    nothing ticked and no marker (`empty`) is no block: her rows come as Friends allows."""
    import ticks as TK
    cal.ready()
    _trip(cal, "2027-01-25", "2027-01-27", contours=("ct_open",))
    assert PERSON in cal.compute()["people"]
    if form == "old":
        cal.w.commit("release", "policy.set", "policy:tc_blocked", {
            "circle": "tc_blocked", "intents": {}, "contours": [], "trip_lead_days": 3})
    else:
        [(_, choice)] = TK.template("blocked") if form == "set2" else [(None, {"levels": {}, "parts": {}})]
        cal.w.commit("release", "policy.set2", "policy:tc_blocked", TK.set2_body("tc_blocked", choice, {}))
    cal.w.commit("release", "circle.members", "members:tc_blocked", {"circle": "tc_blocked", "people": [PERSON]})
    out = cal.compute()
    if form == "empty":
        assert out["people"][PERSON]["trips"] and cal.day(out, PERSON, "2027-01-26")["state"] == "travel"
        return
    assert PERSON not in out["people"] and OTHER in out["people"]
    cal.w.commit("release", "circle.members", "members:tc_blocked", {"circle": "tc_blocked", "people": []})
    out = cal.compute()
    assert out["people"][PERSON]["trips"] and cal.day(out, PERSON, "2027-01-26")["state"] == "travel"


@pytest.mark.parametrize("kind,part", [("work", "ct_job"), ("personal_life", "ct_fam"), ("interests", "ct_row")])
def test_each_proposals_reason_says_exactly_what_its_circle_lets_the_day_signer_sign(cal, kind, part):
    """The review's P6: a proposed circle, accepted as offered, and what the day signer then signs for someone in it,
    against what its reason (`proposal.<kind>.why`) says. A work circle asks before telling where he is, so no trip
    goes and a day he travels is plain busy: its reason claims no travel days. The family circle tells his city: its
    own trips and those of no part go with their city, a trip of another part is busy, and every day row carries
    clock times, which its reason says. A hobby circle tells free or busy each day and nothing of trips."""
    import ticks as TK
    cs = {"ct_open": {}, part: {"kind": kind}, "ct_other": {"kind": "work" if kind != "work" else "interests"}}
    cal.w.commit("release", "contours.set", "contours", {"contours": [
        {"id": c, "version": 1, "never_out": False, "quotable_ok": True, "separate_storage": False, "deleted": False,
         **({"kind": x["kind"]} if x else {})} for c, x in cs.items()]})
    [pr] = [p for p in TK.proposals(cs) if p["part"] == part]
    cal.w.commit("release", "policy.set2", "policy:tc_prop", TK.set2_body("tc_prop", pr["ticks"], cs))
    cal.w.commit("release", "circle.members", "members:tc_prop", {"circle": "tc_prop", "people": ["pe_ivy"]})
    cal.ready()
    _trip(cal, "2027-01-25", "2027-01-27", contours=(part,))             # a trip of the proposal's own part
    _trip(cal, "2027-02-08", "2027-02-09", contours=())                  # a trip of no part
    _trip(cal, "2027-02-15", "2027-02-16", contours=("ct_other",))       # a trip of another part
    out = cal.compute()
    trips = sorted(t["from"] for t in out["people"]["pe_ivy"]["trips"])
    states = {d: cal.day(out, "pe_ivy", d)["state"] for d in ("2027-01-26", "2027-02-08", "2027-02-15")}
    hours = any(r["times"] for r in out["people"]["pe_ivy"]["days"])
    en, ru = TK.words("en")[pr["why"]["key"]], TK.words("ru")[pr["why"]["key"]]
    if kind == "personal_life":
        assert trips == ["2027-01-25", "2027-02-08"] and all(
            t["city"] for t in out["people"]["pe_ivy"]["trips"]), out["people"]["pe_ivy"]["trips"]
        assert states == {"2027-01-26": "travel", "2027-02-08": "travel", "2027-02-15": "busy"}
        assert hours
        assert "clock times" in en and "trips with their city, except trips of your other parts" in en \
            and "show as busy" in en
        assert "с точным временем" in ru and "поездки с городом" in ru
    else:
        assert trips == [] and set(states.values()) == {"busy"} and not hours
        assert not any(w in en for w in ("travel)", "which days you travel", "clock", "your trips", "city"))
        assert not any(w in ru for w in ("дни в поездках", "точным временем", "город"))
        if kind == "work":
            assert "a day you travel shows as busy" in en and "день в поездке виден как занятый" in ru


@pytest.mark.parametrize("where", ["ask", 1])
def test_availability_level_2_says_free_or_busy_by_part_of_day_and_claims_no_travel_days(cal, where):
    """type.availability.2 against what the day signer signs for a circle at that level (the review of #273, round 2:
    its words claimed travel days). Every day row says free or busy for the morning, the afternoon and the evening.
    A day he travels shows as travel only where the circle also tells where he is (type.whereabouts, "Whereabouts and
    travel"); at Ask it is plain busy and no trip goes. So the level's own words name the parts of the day and no
    travel."""
    import ticks as TK
    choice = {"levels": {"availability": 2, "whereabouts": where}, "parts": {"ct_open": 1}}
    cal.w.commit("release", "policy.set2", "policy:tc_lvl2",
                 TK.set2_body("tc_lvl2", choice, {"ct_open": {"never_out": False, "deleted": False}}))
    cal.w.commit("release", "circle.members", "members:tc_lvl2", {"circle": "tc_lvl2", "people": ["pe_ivy"]})
    cal.ready()
    _trip(cal, "2027-01-25", "2027-01-27", contours=("ct_open",))
    out = cal.compute()
    rows = out["people"]["pe_ivy"]["days"]
    assert rows and all(r["precision"] == "segments" and set(r["segs"]) == {"morning", "afternoon", "evening"}
                        for r in rows)
    trips, state = out["people"]["pe_ivy"]["trips"], cal.day(out, "pe_ivy", "2027-01-26")["state"]
    assert (bool(trips), state) == ((False, "busy") if where == "ask" else (True, "travel"))
    en, ru = TK.words("en"), TK.words("ru")
    assert all(w in en["type.availability.2"] for w in ("morning", "afternoon", "evening")) \
        and all(w in ru["type.availability.2"] for w in ("утром", "днём", "вечером"))
    assert "travel" not in en["type.availability.2"].lower() and not any(
        w in ru["type.availability.2"].lower() for w in ("дорог", "поезд"))
    assert "travel" in en["type.whereabouts"].lower() and "поездки" in ru["type.whereabouts"]
