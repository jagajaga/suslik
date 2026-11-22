# SPDX-License-Identifier: AGPL-3.0-only
"""A failed summary: titled from what else is known of the meeting, and summarized again later (or by hand)."""
import hashlib
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import pipeline
from app.jobs import JobStore
from app.main import create_app
from app.pipeline import fallback_title, retry_summaries, retry_summary, run_once, summary_retry_due, with_title

from helpers import SUMMARY, TOKEN, Counter, FakeTelegram, deps, settings

FF_TITLE = "Обсуждение айдентики"
LIMIT = "Error code: 400 - You have reached your specified API usage limits."


class Summarizer:
    """Fails with the usage-limit error while `down`, else answers SUMMARY."""

    def __init__(self, down=True):
        self.down, self.n, self.answer = down, 0, SUMMARY

    def __call__(self, *a, **kw):
        self.n += 1
        if self.down:
            raise RuntimeError(LIMIT)
        return dict(self.answer)


class Calendar:
    owner_emails: set = set()

    def __init__(self, title):
        self.title = title

    def event_for(self, start, end):
        return {"title": self.title, "start": None, "end": None, "location": "", "account": "", "id": "e1",
                "attendees": []}


def meeting(tmp_path, extra=None, telegram_max_age_days=0, calendar=None):
    s = settings(tmp_path, telegram_max_age_days=telegram_max_age_days)
    store = JobStore(s.data_dir)
    staged = tmp_path / "staged.part"
    staged.write_bytes(b"\x00" * 4096)
    meta, _ = store.create(sha256=hashlib.sha256(b"x").hexdigest(), staged_audio=staged,
                           filename="Voice_261005_152926.m4a", size=4096, recorded_at=None, extra=extra)
    tg = FakeTelegram()
    summ = Summarizer()
    d = deps(telegram=tg, summarize=summ)
    d.calendar = calendar
    run_once(store, s, d)
    return s, store, meta["id"], d, tg, summ


def summary_of(store, job):
    return json.loads((store.dir(job) / "summary.json").read_text())


def files(s):
    return sorted(p.name for p in (s.meetings_dir / "2026-10-05").iterdir())


@pytest.mark.parametrize("meta, title", [
    ({"fireflies": {"title": "FF"}, "live": {"title": "Live"}, "calendar": {"title": "Cal"}}, "FF"),
    ({"fireflies": {"title": " "}, "live": {"title": "Live"}, "calendar": {"title": "Cal"}}, "Live"),
    ({"fireflies": {}, "live": None, "calendar": {"title": "Cal"}}, "Cal"),
    ({"calendar": None}, ""),
])
def test_fallback_title_order(meta, title):
    assert fallback_title(meta) == title
    assert with_title({"title": ""}, meta)["title"] == (title or "Meeting")
    assert with_title({"title": "From Claude"}, meta)["title"] == "From Claude"


def test_failed_summary_takes_the_fireflies_title_and_keeps_the_error(tmp_path):
    s, store, job, d, tg, summ = meeting(tmp_path, extra={"fireflies": {"title": FF_TITLE}})
    meta = store.read(job)
    assert meta["status"] == "done" and meta["result"]["title"] == FF_TITLE
    summary = summary_of(store, job)
    assert summary["title"] == FF_TITLE and LIMIT in summary["_error"]
    assert f"15-29 {FF_TITLE}.md" in files(s)
    assert tg.calls[1][0] == "pdf" and tg.calls[1][2].startswith(FF_TITLE)


def test_failed_summary_takes_the_calendar_title(tmp_path):
    s, store, job, *_ = meeting(tmp_path, calendar=Calendar("Budget review"))
    assert summary_of(store, job)["title"] == "Budget review"
    assert "15-29 Budget review.md" in files(s)


def test_failed_summary_with_nothing_known_is_meeting(tmp_path):
    s, store, job, *_ = meeting(tmp_path)
    assert summary_of(store, job)["title"] == "Meeting"


def test_retry_waits_then_redoes_note_pdf_title_and_telegram_pdf_once(tmp_path):
    s, store, job, d, tg, summ = meeting(tmp_path, extra={"fireflies": {"title": FF_TITLE}})
    t0 = (store.dir(job) / "summary.json").stat().st_mtime
    assert not summary_retry_due(store, job, t0 + 60)  # the first retry waits
    assert summary_retry_due(store, job, t0 + pipeline.SUMMARY_RETRY_S[0] + 1)
    assert [c[0] for c in tg.calls] == ["audio", "pdf"]

    summ.down = False
    done = retry_summaries(store, s, d, {}, t0 + pipeline.SUMMARY_RETRY_S[0] + 1)
    assert done == [job]
    summary = summary_of(store, job)
    assert summary["title"] == SUMMARY["title"] and "_error" not in summary
    base = f"15-29 {SUMMARY['title']}"
    assert files(s) == sorted([f"{base}.m4a", f"{base}.md", f"{base}.pdf"])
    note = (s.meetings_dir / "2026-10-05" / f"{base}.md").read_text()
    assert "Подготовить таблицу" in note and "Automatic summary unavailable" not in note
    assert f"![[{base}.m4a]]" in note
    assert (s.meetings_dir / "2026-10-05" / f"{base}.pdf").read_bytes().endswith(SUMMARY["title"].encode())
    meta = store.read(job)
    assert meta["result"]["title"] == SUMMARY["title"] and meta["result"]["note"].endswith(f"{base}.md")
    assert meta["summary_retry"]["stage"] == "done" and LIMIT in meta["summary_retry"]["previous_error"]
    # Telegram: the new PDF with the new caption, the audio not again
    assert [c[0] for c in tg.calls] == ["audio", "pdf", "pdf"]
    assert tg.calls[2][1] == f"{base}.pdf" and "Обсудили бюджет." in tg.calls[2][2]
    # nothing left to do: no more summaries, no more Telegram
    assert retry_summaries(store, s, d, {}, t0 + 10**6) == []
    assert summ.n == 3 + 1 and len(tg.calls) == 3


def test_failed_retries_back_off_keep_the_error_and_give_up(tmp_path):
    s, store, job, d, tg, summ = meeting(tmp_path)
    now = (store.dir(job) / "summary.json").stat().st_mtime + pipeline.SUMMARY_RETRY_S[0]
    for i, wait in enumerate(pipeline.SUMMARY_RETRY_S):
        assert summary_retry_due(store, job, now)
        r = retry_summary(job, store, s, d, now)
        assert r["attempts"] == i + 1 and LIMIT in r["error"]
        assert LIMIT in summary_of(store, job)["_error"]
        if i + 1 < len(pipeline.SUMMARY_RETRY_S):
            assert r["next_at"] == now + pipeline.SUMMARY_RETRY_S[i + 1]
            assert not summary_retry_due(store, job, now + pipeline.SUMMARY_RETRY_S[i + 1] - 1)
            now += pipeline.SUMMARY_RETRY_S[i + 1]
    assert r["gave_up"] and not summary_retry_due(store, job, now + 10**7)
    assert summ.n == 3 + len(pipeline.SUMMARY_RETRY_S)
    assert [c[0] for c in tg.calls] == ["audio", "pdf"]


def test_telegram_failure_resumes_at_telegram_without_a_new_summary(tmp_path):
    s, store, job, d, tg, summ = meeting(tmp_path)
    summ.down = False
    tg.fail_pdf_times = 1
    r = retry_summary(job, store, s, d, by_hand=True)
    assert r["stage"] == "send" and "telegram down" in r["error"]
    assert not summary_retry_due(store, job, r["next_at"] - 1) and summary_retry_due(store, job, r["next_at"])
    r = retry_summary(job, store, s, d, now=r["next_at"])
    assert r["stage"] == "done"
    assert summ.n == 4 and [c[0] for c in tg.calls] == ["audio", "pdf", "pdf"]


def test_backlog_meeting_is_redone_without_telegram(tmp_path):
    s, store, job, d, tg, summ = meeting(tmp_path, telegram_max_age_days=3)  # the fixture's meeting is in 2026-10
    assert tg.calls == []
    summ.down = False
    assert retry_summary(job, store, s, d, by_hand=True)["stage"] == "done"
    assert summary_of(store, job)["title"] == SUMMARY["title"] and tg.calls == []


def test_rerun_of_a_meeting_starts_its_retries_afresh(tmp_path):
    s, store, job, d, tg, summ = meeting(tmp_path)
    retry_summary(job, store, s, d, by_hand=True)
    assert store.read(job)["summary_retry"]["attempts"] == 1
    (store.dir(job) / "summary.json").unlink()
    store.update(job, status="queued")
    run_once(store, s, d)
    assert store.read(job)["summary_retry"] is None


def test_retry_endpoint_runs_one_job_now(tmp_path):
    s, store, job, d, tg, summ = meeting(tmp_path, extra={"fireflies": {"title": FF_TITLE}})
    summ.down = False
    c = TestClient(create_app(s, d, start_worker=False))
    h = {"Authorization": f"Bearer {TOKEN}"}
    assert c.post(f"/v1/recordings/{job}/summary/retry").status_code == 401
    r = c.post(f"/v1/recordings/{job}/summary/retry", headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["title"] == SUMMARY["title"] and r.json()["error"] is None
    assert r.json()["summary_retry"]["stage"] == "done"
    assert c.post(f"/v1/recordings/{job}/summary/retry", headers=h).status_code == 409  # nothing failed now
    assert c.post("/v1/recordings/20990101-000000-deadbeef/summary/retry", headers=h).status_code == 404


def test_untitled_new_summary_takes_the_fallback_title(tmp_path):
    s, store, job, d, tg, summ = meeting(tmp_path, extra={"fireflies": {"title": FF_TITLE}})
    summ.down, summ.answer = False, {**SUMMARY, "title": ""}
    retry_summary(job, store, s, d, by_hand=True)
    assert summary_of(store, job)["title"] == FF_TITLE and "_error" not in summary_of(store, job)


def test_meeting_grown_too_old_gets_no_new_telegram_pdf(tmp_path):
    s, store, job, d, tg, summ = meeting(tmp_path)  # sent to Telegram (age gating off)
    summ.down = False
    old = settings(tmp_path, telegram_max_age_days=3)  # the fixture's meeting is from 2026-10
    assert retry_summary(job, store, old, d, by_hand=True)["stage"] == "done"
    assert [c[0] for c in tg.calls] == ["audio", "pdf"]


def test_the_worker_retries_due_summaries_when_idle(tmp_path):
    s, store, job, d, tg, summ = meeting(tmp_path)
    summ.down = False
    now = (store.dir(job) / "summary.json").stat().st_mtime + pipeline.SUMMARY_RETRY_S[0] + 1
    pipeline.housekeeping(store, s, d, {}, now)
    assert store.read(job)["summary_retry"]["stage"] == "done"
