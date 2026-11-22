# SPDX-License-Identifier: AGPL-3.0-only
"""scripts/maps_upload.py: a Google Maps Timeline export the owner sends to the assistant reaches the graph's input.

What must hold for him: every visit of the new export is in merged-timeline.json once and only once, even
though the phone renders the same visits in another time zone on every export; a visit the older export
cut off is completed, not doubled; the export's own nested visits stay; a file still being uploaded is
not judged; the same export sent twice is merged once; and an upload that is not in the graph 6 h after
it arrived is reported."""
import gzip
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import maps_upload as MU  # noqa: E402

H = 3600


def visit(start, end, ll="48.8606111°, 2.337644°", off=None, place="p1"):
    s = {"startTime": start, "endTime": end,
         "visit": {"topCandidate": {"placeId": place, "placeLocation": {"latLng": ll}}}}
    if off is not None:
        s["startTimeTimezoneUtcOffsetMinutes"] = s["endTimeTimezoneUtcOffsetMinutes"] = off
    return s


def path(start, end, off=None):
    s = {"startTime": start, "endTime": end, "timelinePath": [{"point": "48.85°, 2.33°", "time": start}]}
    if off is not None:
        s["startTimeTimezoneUtcOffsetMinutes"] = off
    return s


OLD = [visit("2026-06-27T10:00:00.000+02:00", "2026-06-27T18:00:00.000+02:00"),
       visit("2026-06-28T23:42:32.000+02:00", "2026-06-29T00:16:18.000+02:00", place="home")]   # cut off


def keys(segs):
    return sorted((MU.kind(s), MU.utc(s["startTime"]), MU.utc(s["endTime"])) for s in segs)


def test_the_same_visits_in_another_zone_are_already_there_and_new_ones_are_added_in_local_time():
    new = [visit("2026-06-27T01:00:00.000-07:00", "2026-06-27T09:00:00.000-07:00", off=120),   # = OLD[0]
           visit("2026-07-03T00:30:00.000-07:00", "2026-07-03T02:00:00.000-07:00", off=120)]   # Paris 09:30
    segs, st = MU.merge(OLD, new)
    assert (st["added"], st["already"]) == (1, 1) and len(segs) == 3
    added = segs[-1]
    # rendered where it happened: the visit is on 3 July at 09:30 Paris time, not the phone's 00:30
    assert added["startTime"] == "2026-07-03T09:30:00.000+02:00"
    assert MU.utc(added["startTime"]) == MU.utc(new[1]["startTime"])
    assert segs[0] is OLD[0] or segs[0] == OLD[0]                       # old data untouched


def test_a_visit_the_older_export_cut_off_is_completed_not_doubled():
    new = [visit("2026-06-28T15:42:32.000-06:00", "2026-06-29T05:13:47.000-06:00", off=120, place="home")]
    segs, st = MU.merge(OLD, new)
    assert st["extended"] == 1 and st["added"] == 0 and len(segs) == 2
    home = [s for s in segs if s["visit"]["topCandidate"]["placeId"] == "home"]
    assert len(home) == 1 and MU.utc(home[0]["endTime"]).isoformat() == "2026-06-29T11:13:47+00:00"


def test_a_resegmented_visit_overlapping_one_already_there_is_not_added_twice():
    new = [visit("2026-06-27T10:05:00.000+02:00", "2026-06-27T17:50:00.000+02:00")]
    segs, st = MU.merge(OLD, new)
    assert st["overlapping"] == 1 and keys(segs) == keys(OLD)
    # a short visit next to it (overlapping by less than half) is a visit of its own
    short = [visit("2026-06-27T17:30:00.000+02:00", "2026-06-27T19:30:00.000+02:00", place="bar")]
    assert MU.merge(OLD, short)[1]["added"] == 1


def test_a_visit_and_one_nested_in_it_with_the_same_start_are_not_mistaken_for_a_cut_off_visit():
    mall = visit("2026-07-05T10:00:00.000+02:00", "2026-07-05T14:00:00.000+02:00", place="mall")
    shop = visit("2026-07-05T10:00:00.000+02:00", "2026-07-05T11:00:00.000+02:00", place="shop")
    old = OLD + [mall, shop]
    for new in ([mall, shop], [shop, mall]):
        segs, st = MU.merge(old, [dict(x) for x in new])
        assert (st["already"], st["extended"], st["added"]) == (2, 0, 0)
        assert sorted(x["visit"]["topCandidate"]["placeId"] for x in segs) == ["home", "mall", "p1", "shop"]


def test_nested_visits_of_one_export_all_stay():
    mall = visit("2026-07-05T10:00:00.000+02:00", "2026-07-05T14:00:00.000+02:00", place="mall")
    shop = visit("2026-07-05T11:00:00.000+02:00", "2026-07-05T12:00:00.000+02:00", place="shop")
    segs, st = MU.merge(OLD, [mall, shop, path("2026-07-05T10:00:00.000+02:00", "2026-07-05T12:00:00.000+02:00")])
    assert st["added"] == 3 and len(segs) == 5


def test_merging_the_result_again_adds_nothing_and_unknown_segments_are_left_out():
    new = [visit("2026-07-03T09:30:00.000+02:00", "2026-07-03T11:00:00.000+02:00"),
           {"startTime": "2026-07-01T00:00:00Z", "endTime": "2026-07-02T00:00:00Z", "timelineMemory": {}}]
    once, st = MU.merge(OLD, new)
    assert st["ignored"] == 1 and len(once) == 3
    twice, st2 = MU.merge(once, new)
    assert st2["added"] == 0 and keys(twice) == keys(once)


def test_path_points_take_the_segment_local_time():
    out = MU.localize([path("2026-11-16T08:00:00.000-08:00", "2026-11-16T10:00:00.000-08:00", off=-420),
                       visit("2026-11-16T19:30:00.000+02:00", "2026-11-16T20:00:00.000+02:00")])
    assert out[0]["startTime"] == "2026-11-16T09:00:00.000-07:00"
    assert out[0]["timelinePath"][0]["time"] == "2026-11-16T09:00:00.000-07:00"
    # no offset of its own: the previous segment's
    assert out[1]["startTime"] == "2026-11-16T10:30:00.000-07:00"


def _setup(tmp_path, now):
    inbound = tmp_path / "inbound"
    base = tmp_path / "maps-takeout"
    base.mkdir()
    (base / "merged-timeline.json").write_text(json.dumps({"semanticSegments": OLD}))
    day = inbound / "suslik" / "2026-11-16"
    day.mkdir(parents=True)
    up = day / "lo0Q-Timeline (2).json"
    up.write_text(json.dumps({"semanticSegments": [
        visit("2026-07-03T00:30:00.000-07:00", "2026-07-03T02:00:00.000-07:00", off=120)],
        "rawSignals": [], "userLocationProfile": {}}))
    os.utime(up, (now - 3 * H, now - 3 * H))
    return inbound, base, up


def _scan(tmp_path, inbound, base, now, **kw):
    log = []
    res = MU.scan([str(inbound)], str(base), str(base / "uploads.json"), str(tmp_path / "status.json"),
                  now=now, log=log.append, geocode=None, bot_cache_path=str(tmp_path / "none.json"), **kw)
    return res, log


def test_an_upload_is_merged_archived_and_reported_once(tmp_path):
    now = 1_795_000_000.0
    inbound, base, up = _setup(tmp_path, now)
    (pending, settling), log = _scan(tmp_path, inbound, base, now)
    assert (pending, settling) == (1, 0)
    merged = json.loads((base / "merged-timeline.json").read_text())["semanticSegments"]
    assert len(merged) == 3
    assert [p for p in os.listdir(base) if p.startswith("merged-timeline.json.bak-")]      # previous file kept
    arch = list((base / "device-exports").iterdir())
    assert len(arch) == 1 and json.loads(gzip.open(arch[0]).read())["semanticSegments"]
    st = json.loads((tmp_path / "status.json").read_text())
    assert st["newestData"] == "2026-07-03" and st["pending"][0]["name"] == up.name and st["lastIngest"] is None
    # the same export again, as a Telegram copy at the top of inbound: not merged a second time
    dup = inbound / "Timeline---x.json"
    dup.write_bytes(up.read_bytes())
    os.utime(dup, (now - 2 * H, now - 2 * H))
    (pending, _), log = _scan(tmp_path, inbound, base, now)
    assert pending == 1 and any("same export" in l for l in log)
    assert len(json.loads((base / "merged-timeline.json").read_text())["semanticSegments"]) == 3
    # the feeder caught up
    assert MU.mark_ingested(str(base / "uploads.json"), str(tmp_path / "status.json"),
                            str(base / "merged-timeline.json"), now=now) == 1
    st = json.loads((tmp_path / "status.json").read_text())
    assert st["pending"] == [] and st["lastIngest"] and st["lastUpload"]["last"] == "2026-07-03"


def test_a_file_still_being_written_is_left_for_later_and_a_broken_one_is_not_retried(tmp_path):
    now = 1_795_000_000.0
    inbound, base, up = _setup(tmp_path, now)
    os.utime(up, (now - 30, now - 30))
    (pending, settling), _ = _scan(tmp_path, inbound, base, now)
    assert (pending, settling) == (0, 1)
    assert not (base / "uploads.json").exists() or not json.loads((base / "uploads.json").read_text())["uploads"]
    bad = inbound / "my timeline notes.json"
    bad.write_text("{not json")
    os.utime(bad, (now - 3 * H, now - 3 * H))
    (pending, settling), log = _scan(tmp_path, inbound, base, now + 600)
    assert pending == 1 and any(l.startswith("REJECTED") for l in log)
    led = MU.load_ledger(str(base / "uploads.json"))
    assert MU.unprocessed(MU.find_uploads([str(inbound)]), led, now + 7 * H) == [
        dict(u, state="merged") for u in MU.find_uploads([str(inbound)]) if u["path"] == str(up)]


def test_an_upload_not_in_the_graph_after_six_hours_is_reported():
    led = {"files": {"/in/a.json": {"size": 5, "mtime": 100.0, "sha": "a"},
                     "/in/b.json": {"size": 5, "mtime": 100.0, "sha": "b"},
                     "/in/c.json": {"size": 5, "mtime": 100.0, "sha": "c"}},
           "uploads": {"a": {"state": "ingested"}, "b": {"state": "merged"}, "c": {"state": "rejected"}}}
    ups = [{"path": f"/in/{n}.json", "size": 5, "mtime": 100.0} for n in "abcd"]
    late = MU.unprocessed(ups, led, 100.0 + 6 * H + 1)
    assert [(u["path"], u["state"]) for u in late] == [("/in/b.json", "merged"), ("/in/d.json", "new")]
    assert MU.unprocessed(ups, led, 100.0 + 5 * H) == []
    # a file changed since it was seen (a new export under the same name) is new again
    assert [u["path"] for u in MU.unprocessed([dict(ups[0], size=6)], led, 100.0 + 7 * H)] == ["/in/a.json"]


def test_countries_come_from_the_bots_cache_then_nominatim_within_a_budget():
    cache = {"3:40.1,-105.1": {"address": {"country": "United States"}}}
    asked = []

    def geo(c):
        asked.append(c)
        if c == "43.8,11.3":
            raise OSError("offline")
        return "Italy"

    countries = {"48.9,2.3": "France"}
    st = MU.fill_countries({"48.9,2.3", "40.1,-105.1", "42.4,11.2", "43.8,11.3", "50.0,1.0"}, countries, cache,
                           geo, budget=2, pause=0)
    assert countries == {"48.9,2.3": "France", "40.1,-105.1": "United States", "42.4,11.2": "Italy"}
    assert st == {"cache": 1, "geocoded": 1, "missing": 2} and asked == ["42.4,11.2", "43.8,11.3"]
    assert MU.cell("40.1234567°, -105.0987654°") == "40.1,-105.1"
    assert MU.visit_cells([visit("2026-01-01T00:00:00Z", "2026-01-01T01:00:00Z", ll="40.1235°, -105.0988°")]) == {
        "40.1,-105.1"}


def test_uploads_are_found_by_name_in_every_channel(tmp_path):
    for rel in ("suslik/2026-11-16/x-Timeline (2).json", "Timeline---uuid.json", "suslik/2026-11-16/photo.png",
                "notes.json"):
        f = tmp_path / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("{}")
    names = sorted(os.path.basename(u["path"]) for u in MU.find_uploads([str(tmp_path), str(tmp_path / "missing")]))
    assert names == ["Timeline---uuid.json", "x-Timeline (2).json"]
