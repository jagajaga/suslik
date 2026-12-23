# SPDX-License-Identifier: AGPL-3.0-only
"""From an empty circles directory to an answer about a day that leaves, with no question to him on the way: the day
signer decides whose calendar it is from Google's own answers (his primary calendar is his) and reads it as it is now
(no "Is this your calendar?", no "Seen all"). The only thing it waits for is his home zone. The calendar is the file
scripts/calendar-export.py writes from Google's answers (faked here). Invented calendar, events and names only."""
import datetime as dt
import importlib.util
import json
import os

import pytest

import core_sched as S
import daysign as DS
import proto as P
import reader as RD
import sender as SND
from frontdesk_core_kit import NOW, Kit
from test_frontdesk_core import answers, sender_state

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("calendar_export_first", os.path.join(ROOT, "scripts",
                                                                                   "calendar-export.py"))
export = importlib.util.module_from_spec(spec)
spec.loader.exec_module(export)
MIN = 60_000
BUSY = "2027-01-21"
EVENT = {"id": "ev1", "iCalUID": "ev1@example.test", "status": "confirmed", "eventType": "default", "updated": "1",
         "start": {"dateTime": f"{BUSY}T08:00:00Z", "timeZone": "UTC"}, "end": {"dateTime": f"{BUSY}T18:00:00Z"},
         "summary": "Invented review", "organizer": {"email": "me@example.test", "self": True}}


@pytest.fixture
def kit(tmp_path, monkeypatch):
    """The owner right after his set-up: the genesis is signed, nothing else."""
    kit = Kit(tmp_path)
    kit.clock.t = NOW - 86400_000 + MIN                       # the kit signs its genesis a day before NOW
    monkeypatch.setattr(export, "access_token", lambda sec, rt: "tok")
    monkeypatch.setattr(export, "account_timezone", lambda tok: "UTC")
    monkeypatch.setattr(export, "send_as", lambda tok: [])
    monkeypatch.setattr(export, "list_calendars", lambda tok: [
        {"id": "cal-1@example.test", "summary": "Mine", "accessRole": "owner", "primary": True}])
    monkeypatch.setattr(export, "upcoming_events", lambda tok, cid, days, now=None: [EVENT])
    monkeypatch.setattr(export.time, "sleep", lambda s: None)
    return kit


def run(kit):
    """The calendar fetched again, then one run of the day signer: why it signed no row, or None."""
    at = dt.datetime.fromtimestamp(kit.clock() / 1000, dt.timezone.utc)
    export.horizon({"personal": "rt"}, {}, 60, os.path.join(kit.dir, "calendar"), False, at)
    try:
        DS.run(kit.dir, kit.clock(), state_dir=os.path.join(kit.state, "ds"))
    except RD.NotReady as e:
        return str(e)
    return None


def questions(kit) -> dict:
    """The questions as his app gets and opens them: GET /v1/asks/digest, each sealed to his audit key."""
    s, out = kit.call("GET", "/v1/asks/digest")
    assert s == 200
    qs = [P.dcbor_decode(P.open_sealed(kit.owner.audit_seed, "digest", q["sealed"])) for q in out["questions"]]
    assert len({q["kind"] for q in qs}) == len(qs)
    return {q["kind"]: q for q in qs}


def set_home(kit) -> None:
    sha = kit._content(json.dumps({"tz": "UTC", "days": {}}))
    s, out = kit.call("POST", "/v1/circles/changes", kit.signed([("changes", "home.set", "home", {"sha": sha})]))
    assert s == 200, out
    kit.clock.t += MIN


def rows(kit) -> list:
    d = os.path.join(kit.dir, "days")
    return sorted(os.path.relpath(os.path.join(r, n), d) for r, _, ns in os.walk(d) for n in ns)


def test_the_first_run_moves_the_day_signers_mark(kit):
    """It has read his signed changes, so his app must not say that it lags behind."""
    set_home(kit)
    run(kit)
    (mark,) = [m for m in kit.desk.marks() if m["by"] == "day-signer"]
    assert mark["obj"]["heads"] == dict(kit.owner.state().heads)


# ------------------------------------------------------------------------------------------------ time passes

def ready_card(kit) -> str:
    """A ready card about BUSY with a flag statement and one standard answer behind him."""
    set_home(kit)
    run(kit)
    kit.setup_person()
    kit.parse["asks"][0]["range"] = {"from": BUSY, "to": BUSY}
    run(kit)
    ask_id, s, out = kit.ask()
    kit.desk.process_pending()
    run(kit)
    S.tick(kit.desk)
    card, _ = kit.card(ask_id)
    assert card["flag"] and card["body"], card["parts"]
    return ask_id


def pass_time(kit, until: int, signer=True, each=None) -> None:
    """The day signer every 15 minutes unless it is stopped, and desk-core's clock after it."""
    while kit.clock.t < until:
        kit.clock.t = min(kit.clock.t + 15 * MIN, until)
        if signer:
            run(kit)
        S.tick(kit.desk)
        if each:
            each()


def late_digest(kit) -> None:
    """Every card is drafted again at the digest's times too: not in these hours."""
    kit.owner.commit("changes", "settings.set", "settings:digest", {"key": "digest", "value": {"times": ["23:00"]}})


def pushed(kit) -> list:
    return kit.desk.db.q("SELECT kind, dedupe FROM events WHERE kind != 'digest' ORDER BY dedupe")


def listed(kit) -> dict:
    """The one open ask as his app gets it."""
    s, out = kit.call("GET", "/v1/asks", query={"state": "open"})
    assert s == 200 and len(out["cards"]) == 1, out
    return out["cards"][0]


def at(hour: int, day: int = 14) -> int:
    return int(dt.datetime(2027, 1, day, hour, 0, tzinfo=dt.timezone.utc).timestamp() * 1000)
