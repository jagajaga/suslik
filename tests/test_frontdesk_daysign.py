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
       event_type="default", updated="1", assistant=False, others=0, summary="Invented event"):
    return {"account": "personal", "calendar_id": cal, "id": eid, "uid": eid, "start": start, "end": end,
            "all_day": all_day, "status": "confirmed", "organizer_self": own, "event_type": event_type,
            "transparency": transparency, "self_response": resp, "updated": updated, "assistant": assistant,
            "others": others, "summary": summary, "location": "", "time_zone": "UTC"}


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
        self.versions = {}

    def classify(self, cal, cls):
        h = DS.calendar_hash(cal)
        self.w.commit("changes", "calendar.classify", f"calendar:{h}", {"calendar": h, "class": cls})

    def seen_all(self, events=None):
        items = [[e["id"], e["updated"], DS.event_sha(e)] for e in (events if events is not None else self.events)]
        self.w.commit("changes", "calendar.seen", "seen", {"items": items})

    def ready(self):
        for c, cls in ((MINE, "mine"), (SHARED, "shared"), (NOTMINE, "not_mine")):
            self.classify(c, cls)

    def compute(self, labels=None, now=NOW, found=None):
        st = self.w.state()
        versions = self.versions
        DS._remember_versions(self.state_dir, versions, self.cals, self.events, DS.changes_state(st, self.dir))
        return DS.compute(st, self.dir, self.cals, self.events, labels or {}, now, versions,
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


def test_no_rows_before_the_owner_classified_and_looked(cal):
    with pytest.raises(RD.NotReady):
        cal.compute()
    cal.classify(MINE, "mine")
    with pytest.raises(RD.NotReady):
        cal.compute()
    cal.seen_all()
    assert cal.compute()["people"]


def _asked(cal, now=NOW) -> tuple[str, list]:
    """One run before his first answers: why it signed no row, and the kinds of the questions it left him."""
    with pytest.raises(RD.NotReady) as why:
        DS.run(cal.dir, now, state_dir=cal.state_dir)
    d = os.path.join(cal.dir, "digest", "horizon")
    return str(why.value), sorted(P.dcbor_decode(open(os.path.join(d, n), "rb").read())["obj"]["kind"]
                                  for n in (os.listdir(d) if os.path.isdir(d) else []) if n != "head.cbor")


@pytest.mark.parametrize("seen_first", [False, True])
def test_the_first_questions_are_asked_before_any_row(cal, seen_first):
    """Both at once, neither waiting for the other's answer, and no file a sender reads until both are answered. The
    run still moves the signed mark: his app must not say that the day signer lags behind."""
    cal.events = [ev("e1", "2027-01-12T08:00:00Z", "2027-01-12T13:00:00Z")]
    cal.write_calendar()
    _accept(cal)
    assert _asked(cal)[1] == ["calendar", "calendar", "calendar", "seen"]
    mark = P.dcbor_decode(open(os.path.join(cal.dir, "marks", "day-signer", "mark.cbor"), "rb").read())
    assert mark["obj"]["heads"] == dict(cal.w.state().heads)
    if seen_first:
        cal.seen_all()
        assert _asked(cal)[1] == ["calendar"] * 3
    else:
        cal.ready()
        assert _asked(cal)[1] == ["seen"]
    assert not os.path.exists(os.path.join(cal.dir, "days")) and not os.path.exists(os.path.join(cal.dir, "days-head"))
    cal.ready() if seen_first else cal.seen_all()
    assert DS.run(cal.dir, NOW, state_dir=cal.state_dir)["people"]


def test_without_a_home_zone_the_reason_is_the_zone_and_nothing_is_asked(cal):
    cal.w.commit("changes", "home.set", "home", {"sha": cal.w.content(json.dumps({"tz": "", "days": {}}))})
    cal.write_calendar()
    _accept(cal)
    why, asked = _asked(cal)
    assert "home time zone" in why and asked == []


def test_the_segment_rule(cal):
    cal.ready()
    cal.events = [ev("e1", "2027-01-12T08:00:00Z", "2027-01-12T10:30:00Z"),          # own, half of the morning
                  ev("e2", "2027-01-12T13:00:00Z", "2027-01-12T15:00:00Z"),          # own, under half
                  ev("e3", "2027-01-12T22:50:00Z", "2027-01-12T23:00:00Z", own=False)]  # someone else's, 10 minutes
    cal.seen_all()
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
    cal.seen_all()
    out = cal.compute()
    assert cal.day(out, PERSON, "2027-01-13")["state"] == "busy"
    assert cal.day(out, PERSON, "2027-01-14")["state"] == "free"
    assert segs(out, PERSON, "2027-01-15")["morning"] == "busy"
    assert cal.day(out, PERSON, "2027-01-16")["state"] == "free"


def test_past_days_are_never_released(cal):
    cal.ready()
    cal.seen_all()
    out = cal.compute()
    dates = [r["date"] for r in out["people"][PERSON]["days"]]
    assert dates[0] == TODAY.isoformat() and min(dates) == TODAY.isoformat()


def test_unseen_events_count_only_once_seen_and_an_unseen_change_keeps_the_seen_state(cal):
    """§7.4: nothing that reached the calendar behind the owner's back sets a day state on its own."""
    cal.ready()
    meeting = ev("m", "2027-01-18T08:00:00Z", "2027-01-18T13:00:00Z")
    cal.events = [meeting]
    cal.seen_all([])
    out = cal.compute()
    assert segs(out, PERSON, "2027-01-18")["morning"] == "free"           # added, not seen: does not count
    assert TODAY + dt.timedelta(days=7) in out["people"][PERSON]["block"]  # but the unseen change flags the day
    cal.seen_all()
    out = cal.compute()
    assert segs(out, PERSON, "2027-01-18")["morning"] == "busy"
    moved = {**meeting, "start": "2027-01-19T08:00:00Z", "end": "2027-01-19T13:00:00Z", "updated": "2"}
    cal.events = [moved]
    out = cal.compute()
    assert segs(out, PERSON, "2027-01-18")["morning"] == "busy"           # the state he saw
    assert segs(out, PERSON, "2027-01-19")["morning"] == "free"
    assert {dt.date(2027, 1, 18), dt.date(2027, 1, 19)} <= out["people"][PERSON]["block"]
    cal.events = []                                                       # deleted, not seen
    assert segs(cal.compute(), PERSON, "2027-01-18")["morning"] == "busy"


@pytest.mark.parametrize("kw", [dict(own=False, resp="needsAction"), dict(event_type="fromGmail"),
                                dict(assistant=True), dict(own=False, resp="")],
                         ids=["a stranger's invitation", "made from mail", "made by the assistant", "unanswered"])
def test_events_others_made_count_only_after_the_owner_saw_them(cal, kw):
    """§16.3 Calendar: each creates no counted day before the owner has seen it."""
    cal.ready()
    e = ev("x", "2027-01-20T08:00:00Z", "2027-01-20T23:00:00Z", **kw)
    cal.events = [e]
    cal.seen_all([])
    assert cal.day(cal.compute(), PERSON, "2027-01-20")["state"] == "free"
    cal.seen_all()
    assert cal.day(cal.compute(), PERSON, "2027-01-20")["state"] == "busy"


def test_calendar_classes(cal):
    cal.classify(MINE, "mine")
    cal.classify(SHARED, "shared")
    cal.classify(NOTMINE, "not_mine")
    cal.events = [ev("club", "2027-01-21T08:00:00Z", "2027-01-21T23:00:00Z", cal=NOTMINE),
                  ev("kid", "2027-01-22T08:00:00Z", "2027-01-22T23:00:00Z", cal=SHARED, own=False,
                     resp="needsAction"),
                  ev("dinner", "2027-01-23T18:00:00Z", "2027-01-23T19:00:00Z", cal=SHARED, own=True)]
    cal.seen_all()
    out = cal.compute()
    assert cal.day(out, PERSON, "2027-01-21")["state"] == "free"          # not mine: ignored
    assert cal.day(out, PERSON, "2027-01-22")["state"] == "free"          # someone else's appointment
    assert segs(out, PERSON, "2027-01-23")["evening"] == "busy"           # the owner's, on a shared calendar
    assert not out["unclassified"]
    cal.cals.append({"account": "personal", "id": NEW, "name": "New", "access_role": "reader"})
    cal.events.append(ev("n", "2027-01-24T08:00:00Z", "2027-01-24T09:00:00Z", cal=NEW))
    cal.seen_all()
    out = cal.compute()
    assert out["unclassified"] and segs(out, PERSON, "2027-01-24")["morning"] == "busy"


def test_titles_places_and_attendees_never_reach_a_row(cal):
    cal.ready()
    cal.events = [ev("t", "2027-01-12T08:00:00Z", "2027-01-12T12:00:00Z", summary="Canary-7731 at the clinic",
                     others=3)]
    cal.seen_all()
    rows = json.dumps(cal.compute()["people"], default=str)
    assert "Canary-7731" not in rows and "clinic" not in rows


def test_hours_only_with_the_city_and_precision_per_person(cal):
    cal.w.commit("release", "policy.set", f"policy:{CIRCLE}", {
        "circle": CIRCLE, "contours": ["ct_open"], "trip_lead_days": 3, "quotes_auto": False,
        "intents": {"availability": "segments", "whereabouts": "city"}})
    cal.ready()
    cal.seen_all()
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
    cal.seen_all()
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
    cal.seen_all()
    _trip(cal, "2027-01-25", "2027-01-27")
    labels = {"h": {"contours": ["ct_never"], "conf": 0.9, "mentions_others": False}}
    out = cal.compute(labels)
    assert not out["people"][PERSON]["trips"]
    assert cal.day(out, PERSON, "2027-01-26")["state"] == "busy"
    labels = {"h": {"contours": ["ct_open"], "conf": 0.9, "mentions_others": False}}
    assert cal.compute(labels)["people"][PERSON]["trips"]


def test_a_trip_of_a_contour_the_policy_lacks_is_withheld(cal):
    cal.ready()
    cal.seen_all()
    _trip(cal, "2027-01-25", "2027-01-27", contours=("ct_never",))
    out = cal.compute()
    assert not out["people"][PERSON]["trips"] and cal.day(out, PERSON, "2027-01-26")["state"] == "busy"


# ------------------------------------------------------------------------------------------------ found trips
# graph-tools/trip_detect.py's candidates: he is never asked "Is this a trip?" (the owner's decisions, 2026-12-19)

FOUND = "tf_" + "1f" * 16
SURE_OPEN = {"contours": ["ct_open"], "conf": 0.9, "mentions_others": False, "by": "owner"}


def _found(cal, frm="2027-01-25", to="2027-01-27", tid=FOUND, country="DE", city="Fredburg", events=(),
           contours=("ct_open",), held=False, at=NOW) -> list:
    """trips-found/candidates.json with one trip, as trip_detect writes it, read back as the day signer reads it."""
    RD.write_json(os.path.join(cal.dir, "trips-found", "candidates.json"), {"v": 1, "at": at, "trips": [
        {"id": tid, "from": frm, "to": to, "country": country, "city": city, "events": list(events),
         "contours": list(contours), "held": held}]})
    return DS.load_found(cal.dir, NOW)


def _city_circle(cal):
    """This circle may hear his city from now on."""
    cal.w.commit("release", "policy.set", f"policy:{CIRCLE}", {
        "circle": CIRCLE, "contours": ["ct_open"], "trip_lead_days": 3, "quotes_auto": False,
        "intents": {"availability": "segments", "whereabouts": "city"}})


def test_a_found_trip_is_signed_with_its_id_and_from_his_notes_names_only_the_country(cal):
    cal.ready()
    cal.seen_all()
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
    from someone else, his event on another day, one he has not seen, one on a calendar that is not his, one he
    declined or cancelled, a title, a longer name or an event the trip does not cite names nothing."""
    cal.ready()
    _city_circle(cal)
    invite = ev("inv", "2027-01-26T10:00:00Z", "2027-01-26T11:00:00Z", own=False)
    invite["location"] = "Hotel Ost, Fredburg, Germany"
    before = ev("pre", "2027-01-20T10:00:00Z", "2027-01-20T11:00:00Z")
    before["location"] = "Hotel Ost, Fredburg, Germany"
    mine = ev("own", "2027-01-26T10:00:00Z", "2027-01-26T11:00:00Z", summary="Talk")
    mine["location"] = "Old Town, FREDBURG, Germany"

    def city(events, seen=None, cited=("inv", "pre", "own"), named="Fredburg"):
        cal.events = events
        cal.seen_all(seen if seen is not None else events)
        labels = {e: SURE_OPEN for e in ("inv", "pre", "own")}       # every one he saw, gone since too
        found = _found(cal, events=[c for c in cited if c in {e["id"] for e in events}], city=named)
        [t] = cal.compute(labels, found=found)["people"][PERSON]["trips"]
        return t["city"]

    assert city([invite, before]) is None
    assert city([invite, before, mine], seen=[invite, before]) is None          # not seen by him yet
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
    cal.seen_all()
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
    cal.seen_all()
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
    cal.seen_all()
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
    cal.seen_all()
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
    cal.seen_all()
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
    cal.seen_all()
    out = cal.compute(found=_found(cal))
    assert {dt.date(2027, 1, d) for d in (25, 26, 27)} <= out["people"][PERSON]["auto_block"]
    assert dt.date(2027, 1, 24) not in out["people"][PERSON]["auto_block"]
    assert not {dt.date(2027, 1, d) for d in (25, 26, 27)} & out["people"][PERSON]["block"]   # no flag: a draft


def test_a_found_trip_inside_the_lead_time_is_plain_busy(cal):
    cal.ready()
    cal.seen_all()
    out = cal.compute(found=_found(cal, frm="2027-01-13", to="2027-01-15"))
    assert not out["people"][PERSON]["trips"]
    assert cal.day(out, PERSON, "2027-01-14")["state"] == "busy"
    assert [t["from"] for t in cal.compute(found=_found(cal, frm="2027-01-14", to="2027-01-15"))["people"][PERSON]
            ["trips"]] == ["2027-01-14"]


def test_a_found_trip_is_held_back_by_unsorted_evidence_and_the_policys_contours(cal):
    cal.ready()
    ticket = ev("tk", "2027-01-18T10:00:00Z", "2027-01-18T10:30:00Z", summary="Tickets")
    cal.events = [ticket]
    cal.seen_all()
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
    cal.seen_all()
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
                {"country": "ZZ"}, {"country": "XA"}, {"country": "EU"}, {"country": "UN"}):   # CLDR, but no country
        assert _found(cal, **bad) == [], bad
    os.remove(os.path.join(cal.dir, "trips-found", "candidates.json"))
    assert DS.load_found(cal.dir, NOW) == []
    RD.write_json(os.path.join(cal.dir, "trips-found", "candidates.json"), {"v": 1, "at": NOW, "trips": [
        {"id": FOUND, "from": "2027-01-25", "to": "2027-01-27", "country": "DE", "city": None, "events": [],
         "contours": ["ct_open"], "held": False},
        {"id": FOUND, "from": "2027-02-25", "to": "2027-02-27", "country": "FR", "city": None, "events": [],
         "contours": ["ct_open"], "held": False}]})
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
    cal.seen_all()
    _found(cal)
    DS.run(cal.dir, NOW, state_dir=cal.state_dir)
    with open(os.path.join(cal.dir, "days", PERSON, "trips", f"{FOUND}.json"), encoding="utf-8") as f:
        row = json.load(f)
    assert row["by"] == "day-signer" and row["obj"]["detected"] == FOUND and row["obj"]["contours"] == ["ct_open"]
    with open(os.path.join(cal.dir, "days", PERSON, "manifest.json"), encoding="utf-8") as f:
        assert json.load(f)["obj"]["trips"] == [f"t:{PERSON}:{FOUND}"]
    assert _listed(cal) == [{"id": FOUND, "from": "2027-01-25", "to": "2027-01-27", "country": "DE", "city": None,
                             "held": False}]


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
    cal.seen_all()
    _found(cal, held=True)
    DS.run(cal.dir, NOW, state_dir=cal.state_dir)
    assert _listed(cal) == [{"id": FOUND, "from": "2027-01-25", "to": "2027-01-27", "country": "DE", "city": None,
                             "held": True}]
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
    cal.seen_all()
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
    cal.seen_all()
    out = cal.compute()
    for d in ("2027-01-13", "2027-01-20", "2027-01-27", "2027-02-03", "2027-02-10", "2027-02-17"):
        assert segs(out, PERSON, d)["evening"] == "busy", d


def test_a_run_of_hidden_busy_days_flags(cal):
    cal.ready()
    cal.events = [ev(f"r{i}", f"2027-02-0{i}", f"2027-02-0{i + 1}", all_day=True) for i in (1, 2, 3)]
    cal.seen_all()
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
        cal.seen_all()
        now = {r["date"]: r["segs"] for r in cal.compute()["people"][PERSON]["days"]}
        if prev:
            for d, s in prev.items():
                for seg, v in s.items():
                    assert not (v == "busy" and now[d][seg] == "free"), (d, seg)
        prev = now


def test_a_run_signs_rows_a_sender_accepts_and_answers_flag_requests(cal, tmp_path):
    cal.ready()
    cal.events = [ev("e1", "2027-01-12T08:00:00Z", "2027-01-12T13:00:00Z")]
    cal.seen_all()
    cal.write_calendar()
    with pytest.raises(RD.NotReady):                                     # first start: no marks yet
        DS.run(cal.dir, NOW - 2 * HOUR, state_dir=cal.state_dir)
    st = cal.w.state()
    cal.w.commit("release", "heads.accept", "heads.accept",
                 {"heads": st.heads, "seqs": {c: st.seq(c) for c in P.CHAINS}})
    os.makedirs(os.path.join(cal.dir, "check-in", "flags"), exist_ok=True)
    open(os.path.join(cal.dir, "check-in", "flags", f"{PERSON}_2027-01-12_2027-01-14"), "w").close()
    r = DS.run(cal.dir, NOW, state_dir=cal.state_dir)
    assert r["people"] == 2 and r["flags"] == 1 and r["questions"] == 0      # nothing unseen, all classified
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


def test_the_digest_question_is_signed_and_sealed_to_the_audit_key(cal):
    cal.classify(MINE, "mine")
    cal.events = [ev("q", "2027-01-12T08:00:00Z", "2027-01-12T09:00:00Z", summary="Invented dentist")]
    cal.seen_all([])
    ch = DS.changes_state(cal.w.state(), cal.dir)
    n = DG.horizon_questions(cal.w.state(), cal.dir, cal.cals, cal.events, ch, cal.w.comp["day-signer"],
                             cal.state_dir, NOW)
    assert n == 3                                     # two unclassified calendars, and the unseen event
    d = os.path.join(cal.dir, "digest", "horizon")
    rel = S.release_state(cal.w.state())
    kinds = []
    for name in sorted(os.listdir(d)):
        if name == "head.cbor":
            continue
        f = P.dcbor_decode(open(os.path.join(d, name), "rb").read())
        obj = S._signed({k: f[k] for k in ("obj", "sig", "by")}, "digest", rel, "day-signer")
        assert obj["sealed_sha256"] == P.hx(f["sealed"].encode()) and "dentist" not in json.dumps(f)
        q = P.dcbor_decode(P.open_sealed(det("w:audit"), "digest", f["sealed"]))
        kinds.append(q["kind"])
        assert ("name" in q) == (q["kind"] == "calendar") and ("entries" in q) == (q["kind"] == "seen")
        if q["kind"] == "seen":
            assert "Invented dentist" in q["detail"]
            change = q["answers"][0]["change"]
            assert change["op"] == "calendar.seen" and change["body"]["items"][0][2] == DS.event_sha(cal.events[0])
    assert sorted(kinds) == ["calendar", "calendar", "seen"]


def _seen_question(cal):
    """The "Seen all" question the day signer asks now: its text, its shown entries and its signed items."""
    st = cal.w.state()
    ch = DS.changes_state(st, cal.dir)
    DS._remember_versions(cal.state_dir, cal.versions, cal.cals, cal.events, ch)
    ch["versions"] = cal.versions
    DG.horizon_questions(st, cal.dir, cal.cals, cal.events, ch, cal.w.comp["day-signer"], cal.state_dir, NOW)
    d = os.path.join(cal.dir, "digest", "horizon")
    for name in os.listdir(d):
        if name != "head.cbor":
            f = P.dcbor_decode(open(os.path.join(d, name), "rb").read())
            q = P.dcbor_decode(P.open_sealed(det("w:audit"), "digest", f["sealed"]))
            if q["kind"] == "seen":
                items = q["answers"][0]["change"]["body"]["items"]
                assert [x["item"] for x in q["entries"]] == items            # by id and order, what PROTOCOL.md has an app check
                assert len(q["detail"].splitlines()) == len(items)
                for x in q["entries"]:
                    assert set(x) == {"item", "kind", "label", "date", "time", "title"} and x["kind"] in (
                        "new", "changed", "removed")
                    assert (x["kind"] == "removed") == (x["item"][1:] == ["", ""]) == (x["title"] is None), x
                    for k in ("label", "date", "time", "title"):
                        assert x[k] is None or (x[k] and x[k].isprintable()), (k, x)
                return q["text"], q["entries"], items
    return None


def _hour_ev(eid, day, hour, **kw):
    d = f"2027-01-{day:02d}"
    return ev(eid, f"{d}T{hour:02d}:00:00Z", f"{d}T{hour:02d}:30:00Z", **{"summary": f"Invented {eid}", **kw})


def _seen_cases():
    """name -> (the events he saw, the events now)"""
    was = [_hour_ev("a", 12, 8), _hour_ev("b", 13, 9), ev("c", "2027-01-14", "2027-01-15", all_day=True)]
    many = [_hour_ev(f"m{i:03d}", 12 + i % 15, 8 + i % 9) for i in range(150)]
    return {
        "new": ([], was),
        "moved": (was, [_hour_ev("a", 20, 15, updated="2"), *was[1:]]),
        "removed": (was, []),
        "mixed": (was, [_hour_ev("a", 20, 15, updated="2"), _hour_ev("n", 21, 10), was[1]]),
        "at the cap": (many, [_hour_ev(f"n{i:03d}", 12 + i % 15, 8 + i % 9) for i in range(150)]),
        "all removed past the cap": ([*many, *[_hour_ev(f"x{i:03d}", 13, 10) for i in range(100)]], []),
        "a title with line breaks hiding a removal": ([was[1]], [_hour_ev(
            "a", 12, 8, summary="One\nTue 12 Jan 09:00 · Two\r\nThree\u2028Four")]),
    }


@pytest.mark.parametrize("case", list(_seen_cases()))
def test_seen_all_signs_exactly_the_entries_it_shows(cal, case):
    """§7.4, §8.2: "Seen all" signs the exact list shown. Each signed item has its own entry, in the same order, with
    the event's kind, date, time and title (a removed one's date and time as he last saw it), at most MAX_SEEN at a
    time; what did not fit is asked next, until nothing is left."""
    was, now = _seen_cases()[case]
    cal.ready()
    cal.events = was
    _seen_question(cal)                                  # shown, so the day signer holds their times
    cal.seen_all()
    cal.events = now
    then = {e["id"]: e for e in was}
    cur = {e["id"]: e for e in now}
    left = {e["id"] for e in now if e not in was} | (set(then) - set(cur))
    rounds = 0
    while left:
        rounds += 1
        text, entries, items = _seen_question(cal)
        assert text.endswith(f": {len(left)}"), text
        assert len(entries) == len(items) == min(len(left), DG.MAX_SEEN), (len(entries), len(items))
        for x, (eid, updated, sha) in zip(entries, items):
            e = cur.get(eid) or then[eid]
            when = "all day" if e["all_day"] else e["start"][11:16]
            assert (x["date"].split(" ", 1)[1], x["time"]) == (f"{int(e['start'][8:10])} Jan", when), (x, e)
            if eid in cur:
                assert (updated, sha) == (e["updated"], DS.event_sha(e))
                assert (x["kind"], x["title"]) == ("changed" if eid in then else "new",
                                                   " ".join(e["summary"].split())), x
            else:
                assert (updated, sha) == ("", "") and (x["kind"], x["label"]) == (
                    "removed", "removed from the calendar"), x
        assert len({i[0] for i in items}) == len(items) and {i[0] for i in items} <= left
        left -= {i[0] for i in items}
        cal.w.commit("changes", "calendar.seen", "seen", {"items": items})
    assert rounds == (2 if "cap" in case else 1) and _seen_question(cal) is None


def test_a_removed_event_reads_removed_in_russian_too(cal):
    cal.w.commit("release", "owner.name", "owner.name", {"name": "Alex", "lang": "ru"})
    cal.ready()
    cal.events = [_hour_ev("a", 12, 8)]
    _seen_question(cal)
    cal.seen_all()
    cal.events = []
    _text, (x,), _items = _seen_question(cal)
    assert (x["label"], x["date"], x["time"], x["title"]) == ("удалено из календаря", "вт, 12 янв", "08:00", None)


@pytest.mark.parametrize("title, shown", [
    ("a\u202eb\u2066c\u200bd\x00e\u00adf\U000e0041g", "abcdefg"), ("\u2060\u3164 \u2800\n", "(no title)"),
    ("", "(no title)"), ("Обед с\u00a0Аней 🎂", "Обед с Аней 🎂"), ("x" * 900, "x" * 199 + "…")])
def test_a_title_from_outside_shows_on_one_line_and_hides_nothing(cal, title, shown):
    """Anyone can send the owner an invitation, so its title is cleaned: no hidden or direction-changing characters,
    no endless line, and a title of only those reads as untitled."""
    cal.ready()
    cal.events = [_hour_ev("a", 12, 8, summary=title)]
    _text, (x,), _items = _seen_question(cal)
    assert x["title"] == shown


def test_a_calendar_question_names_the_calendar_on_one_line(cal):
    """"Is this your calendar?" carries the name by itself, cleaned: anyone who shares a calendar picks its name."""
    cal.cals = [{"account": "personal", "id": MINE, "name": "Fam\u202eily\nMine?", "access_role": "reader"}]
    st = cal.w.state()
    DG.horizon_questions(st, cal.dir, cal.cals, [], DS.changes_state(st, cal.dir), cal.w.comp["day-signer"],
                         cal.state_dir, NOW)
    d = os.path.join(cal.dir, "digest", "horizon")
    qs = [P.dcbor_decode(P.open_sealed(det("w:audit"), "digest", P.dcbor_decode(
        open(os.path.join(d, n), "rb").read())["sealed"])) for n in os.listdir(d) if n != "head.cbor"]
    (q,) = [q for q in qs if q["kind"] == "calendar"]
    assert q["name"] == "Family Mine?" and q["text"] == "Is this your calendar? Family Mine?"


@pytest.mark.parametrize("name", ["", None, " \n\u200b\u202e"])
def test_a_calendar_with_no_visible_name_can_still_be_classified(cal, name):
    """The app refuses a calendar question with no name, so a blank one carries the pack's word for it."""
    cal.cals = [{"account": "personal", "id": MINE, "name": name, "access_role": "reader"}]
    st = cal.w.state()
    DG.horizon_questions(st, cal.dir, cal.cals, [], DS.changes_state(st, cal.dir), cal.w.comp["day-signer"],
                         cal.state_dir, NOW)
    d = os.path.join(cal.dir, "digest", "horizon")
    qs = [P.dcbor_decode(P.open_sealed(det("w:audit"), "digest", P.dcbor_decode(
        open(os.path.join(d, n), "rb").read())["sealed"])) for n in os.listdir(d) if n != "head.cbor"]
    (q,) = [q for q in qs if q["kind"] == "calendar"]
    assert q["name"] == "(no title)" and q["text"] == "Is this your calendar? (no title)"


def test_an_event_with_no_readable_date_is_neither_shown_nor_signed(cal):
    cal.ready()
    cal.events = [_hour_ev("a", 12, 8), {**_hour_ev("b", 12, 8), "start": "soon"}]
    text, entries, items = _seen_question(cal)
    assert [x[0] for x in items] == ["a"] and text.endswith(": 1")


def test_the_owners_wording_never_blanks_or_splits_a_row_he_signs(cal):
    """An edited wording may drop a placeholder or add a line break; the rows under "Seen all" keep the pack's text."""
    cal.ready()
    cal.events = [_hour_ev("a", 12, 8)]
    _seen_question(cal)
    cal.seen_all()
    cal.w.commit("release", "wording.set", "wording", {"lang": "en", "templates": {
        "digest.seen_line": "", "digest.removed": "x\ny", "date": "", "digest.new": ""}})
    assert S.release_state(cal.w.state()).wording["en"]["digest.seen_line"] == ""
    cal.events = [_hour_ev("b", 13, 9)]
    _text, entries, _items = _seen_question(cal)
    assert [(x["label"], x["date"], x["time"], x["title"]) for x in entries] == [
        ("removed from the calendar", "Tue 12 Jan", "08:00", None), ("new", "Wed 13 Jan", "09:00", "Invented b")]


def test_the_first_seen_all_of_an_empty_calendar_signs_nothing_unseen(cal):
    cal.ready()
    assert _seen_question(cal) == ("Calendar changes since you last looked: 0", [], [])


# ------------------------------------------------------------------------------------------------ review #130

OWNER_OPEN = {"contours": ["ct_open"], "conf": 0.9, "mentions_others": False, "by": "owner"}


def test_a_trip_with_other_people_or_on_a_shared_calendar_is_not_held_back(cal):
    """§7.4: only never_out, unsorted or still-labelling events hold a trip back."""
    cal.ready()
    _trip(cal, "2027-02-01", "2027-02-04")
    for kw in ({"others": 2}, {"cal": SHARED, "own": False}):
        cal.events = [ev("t1", "2027-02-01", "2027-02-05", all_day=True, **kw)]
        cal.seen_all()
        assert cal.compute({"t1": OWNER_OPEN})["people"][PERSON]["trips"], kw
        assert not cal.compute({})["people"][PERSON]["trips"], kw                 # unlabelled: held back


def test_a_never_out_event_keeps_holding_a_trip_back_after_it_moves_unseen(cal):
    cal.ready()
    never = {"n": {"contours": ["ct_never"], "conf": 0.9, "mentions_others": False, "by": "owner"}}
    cal.events = [ev("n", "2027-02-02T08:00:00Z", "2027-02-02T12:00:00Z", updated="1")]
    cal.seen_all()
    _trip(cal, "2027-02-01", "2027-02-04")
    assert not cal.compute(never)["people"][PERSON]["trips"]
    cal.events = [ev("n", "2027-02-02T09:00:00Z", "2027-02-02T12:00:00Z", updated="2")]   # moved, not seen
    assert not cal.compute(never)["people"][PERSON]["trips"]
    cal.events = [ev("n", "2027-02-09T09:00:00Z", "2027-02-09T12:00:00Z", updated="3")]   # moved off the trip
    assert not cal.compute(never)["people"][PERSON]["trips"]                  # where he saw it still counts


def test_a_seen_never_out_pattern_that_moved_unseen_still_hides(cal):
    """The version the owner saw keeps its labels: a weekly never_out evening he saw, moved since without him
    looking, is still hidden busy where he saw it, so the pattern is still smoothed over every week around it."""
    cal.ready()
    weds = ("2027-01-13", "2027-01-27", "2027-02-10")
    never = {f"w{k}": {"contours": ["ct_never"], "conf": 0.9, "mentions_others": False, "by": "owner"}
             for k in range(3)}
    cal.events = [ev(f"w{k}", f"{d}T18:00:00Z", f"{d}T23:00:00Z") for k, d in enumerate(weds)]
    cal.seen_all()
    quiet = ("2027-01-20", "2027-02-03", "2027-02-17")                # weeks with no event: smoothed
    assert all(segs(cal.compute(never), PERSON, d)["evening"] == "busy" for d in quiet)
    cal.events = [ev(f"w{k}", f"2027-03-0{k + 1}T08:00:00Z", f"2027-03-0{k + 1}T09:00:00Z", updated="2")
                  for k in range(3)]                                  # moved, not seen
    assert all(segs(cal.compute(never), PERSON, d)["evening"] == "busy" for d in quiet)
    plain = {k: {**v, "contours": ["ct_open"]} for k, v in never.items()}
    assert segs(cal.compute(plain), PERSON, "2027-01-20")["evening"] == "free"   # his own plain evenings: no smoothing


def test_only_the_newest_seen_version_counts_and_not_mine_drops_old_versions(cal, tmp_path):
    cal.ready()
    for i, day in enumerate(("12", "13"), start=1):
        cal.events = [ev("m", f"2027-01-{day}T08:00:00Z", f"2027-01-{day}T13:00:00Z", updated=str(i))]
        cal.seen_all()
        cal.compute()
    cal.events = [ev("m", "2027-01-14T08:00:00Z", "2027-01-14T13:00:00Z", updated="3")]     # unseen
    out = cal.compute()
    assert [segs(out, PERSON, f"2027-01-{d}")["morning"] for d in ("12", "13", "14")] == ["free", "busy", "free"]
    c2 = Cal(tmp_path / "second")
    c2.classify(MINE, "mine")
    c2.classify(SHARED, "shared")
    c2.events = [ev("x", "2027-01-12T08:00:00Z", "2027-01-12T13:00:00Z", cal=NOTMINE, updated="1")]
    c2.seen_all()
    assert segs(c2.compute(), PERSON, "2027-01-12")["morning"] == "busy"          # unclassified: plain busy
    c2.classify(NOTMINE, "not_mine")
    c2.events = [ev("x", "2027-01-12T14:00:00Z", "2027-01-12T15:00:00Z", cal=NOTMINE, updated="2")]
    assert segs(c2.compute(), PERSON, "2027-01-12")["morning"] == "free"


def test_a_hidden_run_that_began_before_today_still_flags(cal):
    cal.ready()
    cal.events = [ev(f"r{i}", f"2027-01-{i:02d}", f"2027-01-{i + 1:02d}", all_day=True) for i in (9, 10, 11, 12)]
    cal.seen_all()
    block = cal.compute()["people"][PERSON]["block"]
    assert {TODAY, TODAY + dt.timedelta(days=1)} <= block and all(d >= TODAY for d in block)


def test_unsorted_or_model_labelled_patterns_block_automatic_answers(cal):
    """§7.6 phase 3: busy from events the owner has not labelled himself, or their weekly pattern, keeps a range from
    going out automatically; owner-labelled events do not."""
    cal.ready()
    weeks = ("2027-01-13", "2027-01-27", "2027-02-10")
    cal.events = [ev(f"w{k}", f"{d}T18:00:00Z", f"{d}T19:00:00Z") for k, d in enumerate(weeks)]
    cal.seen_all()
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
    cal.seen_all()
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
    cal.seen_all()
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
    cal.seen_all()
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
    cal.seen_all()
    st = cal.w.state()
    DS._remember_versions(cal.state_dir, cal.versions, cal.cals, cal.events, DS.changes_state(st, cal.dir))
    out = DS.compute(st, cal.dir, cal.cals, cal.events, {}, NOW, cal.versions)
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
    cal.seen_all()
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
    cal.seen_all()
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
    cal.seen_all()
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
    cal.seen_all()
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
    cal.seen_all()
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


def _entry(cal, item_over=None, obj_over=None, parse_kw=None, body=None):
    """desk-core's `check-in/auto/<ask>.json`: the item, built from the day signer's own files, and its bind."""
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
    item.update(item_over or {})
    if body is None:
        head = S._signed(_days(cal, "head.json"), "head", rel, "day-signer")
        body = S.auto_body(item, rel, PERSON, item["parse"]["obj"], "en", "UTC", head, None, S.Ledger(), NOW)[0]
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
    """PROTOCOL.md §10: the day signer renders the answer itself and signs desk-core's bind obj with kind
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
        rows[0] = w.signed("desk-export", "row", rows[0]["obj"])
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
    monkeypatch.setattr(DS, "run", lambda *a, **k: {"people": 0, "flags": 0, "questions": 0, "export_seq": 0})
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
    monkeypatch.setattr(S.ReleaseState, "budget", lambda self, p: {**real(self, p), "days_month": days,
                                                                     "gate_share": 100})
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
                        {"people": 0, "flags": 0, "questions": 0, "export_seq": 0})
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
    cal.seen_all()
    cal.w.commit("changes", "home.set", "home", {"sha": cal.w.content(json.dumps({"tz": tz, "days": {}}))})
    covers = int((dt.datetime.fromisoformat(fetched) + dt.timedelta(days=7)).timestamp() * 1000)
    assert dt.datetime.fromisoformat(evening.replace("Z", "+00:00")).timestamp() * 1000 > covers    # so it is not in it
    out = DS.compute(cal.w.state(), cal.dir, cal.cals, cal.events, {}, NOW, {}, until="2027-03-01", covers_to=covers)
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
    cal.seen_all()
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
    cal.seen_all()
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
