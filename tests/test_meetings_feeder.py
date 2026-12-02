# SPDX-License-Identifier: AGPL-3.0-only
"""graphiti-feeder/meetings_feeder.py: when a recorded meeting is old enough to feed."""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "graphiti-feeder"))
import meetings_feeder as MF  # noqa: E402

NOW = 1_796_000_000.0
H = 3600


def test_a_meeting_is_fed_a_day_after_it_started_however_often_its_note_is_re_rendered():
    """2026-11-25 to 12-02: meeting-sync re-rendered the notes (restarts, named voices), the age was the file's, and
    85 meetings stayed "too recent" for eight days."""
    week_ago, rendered_an_hour_ago = NOW - 7 * 24 * H, NOW - H
    assert not MF.young_note(NOW, week_ago, rendered_an_hour_ago, 24)


def test_the_owner_still_gets_a_day_to_name_voices_and_a_note_being_written_waits():
    assert MF.young_note(NOW, NOW - 3 * H, NOW - 2 * H, 24)            # the meeting was this morning
    assert MF.young_note(NOW, NOW - 3 * 24 * H, NOW - 60, 24)          # its note is being written right now
    assert not MF.young_note(NOW, NOW - 25 * H, NOW - 25 * H, 24)
