# SPDX-License-Identifier: AGPL-3.0-only
import json
from datetime import datetime, timezone

import pytest

from app import context
from app.meetingdate import from_filename, parse_embedded, resolve


@pytest.mark.parametrize("name,expected", [
    ("Voice_261005_152926.m4a", datetime(2026, 10, 5, 15, 29, 26)),          # Samsung
    ("Recording_20261005_152926.m4a", datetime(2026, 10, 5, 15, 29, 26)),
    ("2026-10-05 15.29.26.m4a", datetime(2026, 10, 5, 15, 29, 26)),
    ("Record_2026-10-05-15-29.mp3", datetime(2026, 10, 5, 15, 29, 0)),
    ("20261005T1529.wav", datetime(2026, 10, 5, 15, 29, 0)),
])
def test_filename_patterns(name, expected):
    assert from_filename(name) == expected


@pytest.mark.parametrize("name", ["Voice 001.m4a", "meeting.m4a", "Voice_261345_152926.m4a", "IMG_20261399_999999.m4a"])
def test_no_or_invalid_date_in_name(name):
    assert from_filename(name) is None


def test_filename_beats_everything():
    w = resolve("Voice_261005_152926.m4a", "2026-10-05T15:38:19-07:00", "America/New_York",
                embedded_end=parse_embedded("2026-10-05T22:38:19.000000Z"), duration_s=532)
    assert (w.local, w.source) == (datetime(2026, 10, 5, 15, 29, 26), "filename")
    assert w.utc == datetime(2026, 10, 5, 22, 29, 26, tzinfo=timezone.utc)  # phone was on Pacific time


def test_embedded_end_beats_a_copy_date_years_off():
    """Voice 003: copied to a new phone on 2021-04-14, actually recorded 2019-04-11 in Athens."""
    w = resolve("Voice 003.m4a", "2021-04-14T05:27:00-07:00", "America/New_York",
                embedded_end=parse_embedded("2019-04-11T12:27:49.000000Z"), duration_s=58 * 60 + 28,
                tz_at=lambda utc: "Europe/Athens")
    assert w.source == "embedded" and w.tz == "Europe/Athens"
    assert w.local == datetime(2019, 4, 11, 14, 29, 21)
    assert w.utc == datetime(2019, 4, 11, 11, 29, 21, tzinfo=timezone.utc)


def test_embedded_uses_phone_offset_when_dates_agree_and_no_timeline():
    w = resolve("Voice 007.m4a", "2021-12-11T11:08:38-08:00", "America/New_York",
                embedded_end=parse_embedded("2021-12-11T19:08:38Z"), duration_s=60)
    assert w.local == datetime(2021, 12, 11, 11, 7, 38) and w.source == "embedded"


def test_embedded_far_from_phone_without_timeline_falls_back_to_default_zone():
    w = resolve("Voice 001.m4a", "2021-04-14T05:27:00-07:00", "America/New_York",
                embedded_end=parse_embedded("2016-06-07T18:37:19Z"), duration_s=0)
    assert w.local == datetime(2016, 6, 7, 14, 37, 19) and w.tz == "America/New_York"


@pytest.mark.parametrize("raw", [None, "", "1904-01-01T00:00:00.000000Z", "1970-01-01T00:00:00Z", "garbage"])
def test_unset_embedded_values_are_ignored(raw):
    assert parse_embedded(raw) is None


def test_phone_time_is_the_end_of_the_recording():
    w = resolve("Voice 001.m4a", "2026-10-05T23:30:00+03:00", "UTC", duration_s=600)
    assert (w.local, w.source) == (datetime(2026, 10, 5, 23, 20), "recorded_at")


def test_falls_back_to_received_time():
    now = datetime(2026, 10, 9, 12, 0, 5)
    w = resolve("Voice 001.m4a", "garbage", "UTC", now=now)
    assert (w.local, w.source) == (now, "received")


def timeline(tmp_path):
    days = {"2019-04-11": {
        "visits": [
            {"name": "Harbor Café", "address": "Example Street 1", "lat": 37.98, "lng": 23.73,
             "start": "2019-04-11T10:18:05.194Z", "end": "2019-04-11T11:07:57.563Z"},
            {"name": "Central Station", "address": None, "lat": 37.99, "lng": 23.72,
             "start": "2019-04-11T11:09:24.385Z", "end": "2019-04-11T12:30:29.037Z"},
        ],
        "paths": [{"path": [[40.0, 22.5, "2019-04-11T05:12:30.851Z"]]}],
        "photos": [{"lat": 38.0, "lng": 23.7, "t": "2019-04-11T16:50:00"}],
    }, "2026-07-14": {"visits": [{"name": None, "address": None, "lat": 43.1111105, "lng": 12.2222218,
                                  "start": "2026-07-14T02:19:19.000+02:00", "end": "2026-07-14T13:10:59.000+02:00"}]}}
    for y in (2019, 2026):
        (tmp_path / f"{y}.json").write_text(json.dumps({"days": {k: v for k, v in days.items() if k.startswith(str(y))}}))
    return context.Timeline(tmp_path)


def test_timeline_place_and_zone(tmp_path):
    t = timeline(tmp_path)
    p = t.place_at(datetime(2019, 4, 11, 11, 58, tzinfo=timezone.utc))
    assert p.name == "Central Station" and p.kind == "visit"
    assert context.tz_of(p) == "Europe/Athens"
    near = t.place_at(datetime(2019, 4, 11, 5, 40, tzinfo=timezone.utc))
    assert near.kind == "path" and round(near.lat) == 40
    assert t.place_at(datetime(2019, 4, 12, 20, 0, tzinfo=timezone.utc)) is None
    assert context.tz_of(t.place_at(datetime(2026, 7, 14, 10, 0, tzinfo=timezone.utc))) == "Europe/Rome"
    assert t.day_place(datetime(2019, 4, 11).date()).name == "Harbor Café"
    assert context.Timeline(tmp_path / "missing").place_at(datetime(2019, 4, 11, 11, 58, tzinfo=timezone.utc)) is None


def test_geocoder_names_unnamed_places_once(tmp_path):
    calls = []

    def fetch(url):
        calls.append(url)
        return {"name": "Casa Esempio", "address": {"road": "Via Esempio", "town": "Borgo Esempio", "country": "Italy"}}
    g = context.Geocoder(tmp_path / "places.json", fetch)
    p = g.name(context.Place(43.1111105, 12.2222218))
    assert p.label == "Casa Esempio, Via Esempio, Borgo Esempio, Italy"
    g2 = context.Geocoder(tmp_path / "places.json", fetch)
    assert g2.name(context.Place(43.11111, 12.22222)).name == "Casa Esempio" and len(calls) == 1
    named = context.Place(1, 2, "Already named")
    assert g.name(named) is named
